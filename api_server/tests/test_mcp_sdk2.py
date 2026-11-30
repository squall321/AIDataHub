# MCP SDK 2.x 전송 줄 시험 — 옛 세대(initialize)와 2026-07-28 세대가 한 자리에서 같은 계약을 받는다
"""HWAXPortal docs/mcp-modernize M1 2단계(공통 계약 P1 · P2 · P3, C6).

전송 줄(JSON-RPC)에서 본다 — 게이트웨이 · 포털 · 에이전트 서버가 받는 꼴 그대로이고, SDK 2.x 의
파이썬 칸 이름(스네이크)에 매이지 않는다. 앱은 main.py 가 /mcp 에 붙이는 mcp_runtime.app 그 자체다
(내부 경로 '/').
DB 는 열지 않는다 — DB 를 여는 도구는 SessionLocal 을 갈아 끼운다.
"""
from __future__ import annotations

import json
import threading
import time

import pytest

MODERN = "2026-07-28"
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def client():
    """lifespan(세션 관리자 run — 한 인스턴스에 한 번만 들어갈 수 있다)을 모듈에서 한 번 연다."""
    from starlette.testclient import TestClient

    from api import mcp_runtime

    with TestClient(mcp_runtime.app, base_url="http://testserver") as c:
        yield c


def _post(c, method: str, params: dict | None = None, *, modern: bool = False):
    """옛 세대(기본 — 게이트웨이 · 포털처럼 세션 머리 없이) 또는 2026-07-28 세대.

    새 세대는 요청마다 _meta 와 머리 셋(MCP-Protocol-Version · Mcp-Method · Mcp-Name)을 싣는다.
    """
    hdr, params = dict(HDR), dict(params or {})
    if modern:
        hdr |= {"MCP-Protocol-Version": MODERN, "Mcp-Method": method,
                **({"Mcp-Name": params["name"]} if "name" in params else {})}
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN,
                           "io.modelcontextprotocol/clientCapabilities": {}}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return c.post("/", headers=hdr, json=body)


def _rpc(c, method: str, params: dict | None = None, *, modern: bool = False) -> dict:
    r = _post(c, method, params, modern=modern)
    assert r.status_code == 200, r.text[:300]
    data = [ln[6:] for ln in r.text.splitlines() if ln.startswith("data: ")]
    env = json.loads(data[-1]) if data else r.json()
    assert "result" in env, env
    return env["result"]


def _tools(c, *, modern: bool = False) -> dict:
    return {t["name"]: t for t in _rpc(c, "tools/list", modern=modern)["tools"]}


def _call(c, name: str, args: dict, *, modern: bool = False) -> dict:
    return _rpc(c, "tools/call", {"name": name, "arguments": args}, modern=modern)


def _text(res: dict) -> str:
    blocks = res.get("content") or []
    return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")


class _Session:
    """DB 대신 — 도구가 여는 `async with SessionLocal() as session` 자리만 채운다."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# ---------------------------------------------------------------------------
# P1 · P2 — 두 세대 · 세션 없음
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("version", ["2024-11-05", "2025-06-18"])
def test_옛_세대는_initialize_뒤_세션_머리_없이_목록을_받는다(client, version):
    """포털 mcp_call 은 2024-11-05, 게이트웨이(1.x 때)는 2025-06-18 로 initialize 하고 세션 머리
    없이 부른다."""
    r = _post(client, "initialize", {"protocolVersion": version, "capabilities": {},
                                     "clientInfo": {"name": "portal", "version": "1"}})
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    env = json.loads([ln[6:] for ln in r.text.splitlines() if ln.startswith("data: ")][-1])
    assert env["result"]["protocolVersion"] == version
    assert env["result"]["serverInfo"]["name"] == "aidatahub"
    assert "agent_search" in env["result"]["instructions"]
    tools = _tools(client)
    assert {"discover", "agent_search", "get_record_sections", "import_record"} <= set(tools)


def test_새_세대_2026_07_28_목록은_옛_세대와_같다(client):
    """P2 — initialize 없이 요청마다 _meta. 이름 · 설명 · 인자 · 결과 꼴 · 표지가 옛 세대와 글자까지
    같다."""
    old, new = _tools(client), _tools(client, modern=True)
    assert set(new) == set(old) and len(old) >= 31
    for name, t in old.items():
        for key in ("title", "description", "inputSchema", "outputSchema", "annotations"):
            assert new[name].get(key) == t.get(key), (name, key)


def test_새_세대_호출도_같은_결과를_받는다(client):
    """스크립트 도구(echo_args — DB 없음)를 두 세대로 부른다.

    새 세대 결과에는 resultType 이 붙는다.
    """
    old = _call(client, "echo_args", {"message": "hi", "repeat": 2})
    new = _call(client, "echo_args", {"message": "hi", "repeat": 2}, modern=True)
    assert old.get("isError") is False and new.get("isError") is False
    assert json.loads(_text(old))["stdout"] == json.loads(_text(new))["stdout"] == "hi\nhi\n"
    assert new.get("resultType") == "complete"


# ---------------------------------------------------------------------------
# C6 — 전송 줄의 열쇠는 카멜
# ---------------------------------------------------------------------------
def test_전송_줄의_표지와_칸_이름은_카멜이다(client):
    """SDK 2.x 의 파이썬 칸은 스네이크다(read_only_hint · input_schema). 전송 줄에는 카멜로 나가야
    한다 — 덤프에 by_alias 가 빠지면 클라이언트는 표지를 못 받는다(예외도 경고도 없다)."""
    hints = {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    for modern in (False, True):
        for name, t in _tools(client, modern=modern).items():
            assert "inputSchema" in t, (name, sorted(t))
            assert not ({"input_schema", "output_schema"} & set(t)), (name, sorted(t))
            ann = t.get("annotations") or {}
            assert set(ann) >= hints and not any("_" in k for k in ann), (name, ann)
    tools = _tools(client)
    assert tools["agent_search"]["annotations"]["readOnlyHint"] is True
    want = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
            "openWorldHint": False}
    assert tools["import_record"]["annotations"] == want


# ---------------------------------------------------------------------------
# P3 — 거절 · 오류의 글
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("modern", [False, True])
def test_거절_봉투는_본문이_JSON_으로_시작한다(client, monkeypatch, modern):
    """이 허브의 거절은 정상 결과에 실은 봉투({"error", "code", …})다 — 소비처(에이전트 서버 ·
    심의 엔진)가 그 꼴을 읽어 그대로 둔다(계약 P3 끝 문장). 본문 글이 JSON 하나로 시작해야
    풀린다."""
    from api import mcp_runtime
    from api.services import onto_svc

    async def _bad(*_a, **_kw):
        raise ValueError("type_slug · key 가 비었다")

    monkeypatch.setattr(mcp_runtime, "SessionLocal", _Session)
    monkeypatch.setattr(onto_svc, "cards_by_core", _bad)
    args = {"type_slug": "failure_mode", "key": " "}
    res = _call(client, "cards_by_core", args, modern=modern)
    assert res.get("isError") is False
    text = _text(res)
    assert text.startswith("{"), text[:200]
    assert json.loads(text) == {
        "error": "type_slug · key 가 비었다", "code": "bad_request", "recoverable": True}


@pytest.mark.parametrize("modern", [False, True])
def test_뜻한_오류는_까닭이_보이고_뜻밖의_오류는_가린다(client, monkeypatch, modern):
    """2.x 는 ToolError 가 아닌 예외의 글을 가린다. 부른 쪽이 고칠 것(ValueError)과 한도 손잡이
    이름(TimeoutError)은 1.x 와 같은 글로 보이고(_surface_reasons), 그 밖은
    「Error executing tool <이름>」 만 간다."""
    from api import mcp_runtime

    def _no_db():  # pragma: no cover - 불리면 그 자체가 실패다
        raise AssertionError("as_of 가 틀렸는데 DB 를 열었다")

    monkeypatch.setattr(mcp_runtime, "SessionLocal", _no_db)
    args = {"agent_type": "x", "q": "낙하", "as_of": "2025/06/01"}
    res = _call(client, "agent_search", args, modern=modern)
    assert res.get("isError") is True
    assert _text(res).startswith(
        "Error executing tool agent_search: as_of must be an ISO date 'YYYY-MM-DD'"), _text(res)

    def _slow():
        raise TimeoutError(
            "검색이 0.3초 안에 끝나지 않아 취소했다(AIDH_SEARCH_STATEMENT_TIMEOUT_S)")

    monkeypatch.setattr(mcp_runtime, "SessionLocal", _slow)
    res = _call(client, "get_record", {"record_id": "DOC-X"}, modern=modern)
    assert res.get("isError") is True and "AIDH_SEARCH_STATEMENT_TIMEOUT_S" in _text(res)

    def _crash():
        raise RuntimeError("postgresql://user:secret@db/x 연결 실패")

    monkeypatch.setattr(mcp_runtime, "SessionLocal", _crash)
    res = _call(client, "get_record", {"record_id": "DOC-X"}, modern=modern)
    assert res.get("isError") is True and _text(res) == "Error executing tool get_record"


def test_인자_검증_실패는_스키마_글로_온다(client):
    """인자 꼴이 틀리면 함수 앞에서 막히고 무엇이 틀렸는지 보인다(모델이 고칠 수 있게)."""
    res = _call(client, "agent_search", {"agent_type": "x", "q": "낙하", "mode": "vector"})
    assert res.get("isError") is True
    assert _text(res).startswith("Error executing tool agent_search:") and "mode" in _text(res)


# ---------------------------------------------------------------------------
# 연합 클라이언트 — 진짜 2.x 서버에 SDK 2.x 클라이언트 API 로 붙는다
# ---------------------------------------------------------------------------
@pytest.fixture
def upstream_url():
    """작은 2.x MCP 서버를 빈 포트에 띄운다(uvicorn 스레드)."""
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.transport_security import TransportSecuritySettings

    up = MCPServer("upstream")

    @up.tool(description="두 수를 더한다")
    def add(a: int, b: int = 1) -> int:
        return a + b

    @up.tool(description="늘 거절한다")
    def refuse() -> str:
        raise ToolError("nope")

    app = up.streamable_http_app(
        stateless_http=True, streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "업스트림이 뜨지 않았다"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        th.join(10)


async def test_연합_클라이언트가_진짜_2x_서버에서_목록과_결과를_읽는다(upstream_url, monkeypatch):
    """1.x 클라이언트 코드(streamablehttp_client · inputSchema · isError)는 2.x 에서 import 가
    깨지거나 칸이 조용히 None 이 된다. 진짜 서버로 목록의 인자 스키마 · 성공 결과 · 거절 결과를
    읽는다."""
    from api.services import mcp_federation as fed

    async def _no_audit(**_kw):
        return None

    monkeypatch.setattr(fed, "_audit_log_call", _no_audit)
    fed.reset_clients_for_test()
    cfg = fed.UpstreamConfig(alias="upstream", transport="http", url=upstream_url)
    try:
        tools = {t["name"]: t for t in await fed._fetch_remote_tools(cfg)}
        assert set(tools) == {"add", "refuse"}
        assert set(tools["add"]["input_schema"]["properties"]) == {"a", "b"}
        assert tools["add"]["input_schema"]["required"] == ["a"]

        fed._clients["upstream"] = fed._RegisteredUpstream(config=cfg)
        ok = await fed.dispatch_call("upstream", "add", {"a": 2, "b": 3})
        assert ok["ok"] is True and ok["result"]["isError"] is False, ok
        assert ok["result"]["content"][0]["text"] == "5"
        bad = await fed.dispatch_call("upstream", "refuse", {})
        assert bad["ok"] is False and bad["error_code"] == fed.ERR_UPSTREAM_PROTOCOL
        assert bad["result"]["isError"] is True
        assert "nope" in bad["result"]["content"][0]["text"]
    finally:
        fed.reset_clients_for_test()


def test_큰_요청_본문도_4MiB_에서_413_으로_막지_않는다(client):
    """SDK 2.x 기본 상한(4 MiB — 넘으면 413)을 1.x 처럼 넉넉히 연다(기본 128 MiB · AIDH_MCP_MAX_REQUEST_BODY) — 큰 import_record 가 게이트웨이를
    지나 여기서 막히지 않게."""
    from api import mcp_runtime

    big = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_pad": "x" * (5 * 1024 * 1024)}}
    assert client.post("/", json=big, headers=HDR).status_code != 413
    assert mcp_runtime._max_request_body("없는_손잡이_이름") == 128 * 1024 * 1024
