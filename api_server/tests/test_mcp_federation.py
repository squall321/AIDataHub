"""Wave-6 P1 — MCP federation 단위 테스트.

라이브 외부 MCP 서버 없이 다음을 검증:
    1. _namespace 정상
    2. invalid alias regex 거부
    3. yaml config 로더 (config/upstream_mcps.example.yaml)
    4. ALIAS_TAKEN 검출
    5. TOOL_CONFLICT 검출 (built-in 충돌)
    6. dispatch_call 정상 — _open_session 을 fake 로 mock
    7. dispatch_call UPSTREAM_TIMEOUT
    8. dispatch_call UPSTREAM_AUTH_FAILED
    9. _audit_log_call → mcp_proxy_calls 1행 INSERT (SQLite fixture)
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# 공용 import — pytest.importorskip 대신 정상 import (모듈 없으면 즉시 실패)
# ---------------------------------------------------------------------------
from api.services import mcp_federation as fed


# ---------------------------------------------------------------------------
# Fake session — call_tool / list_tools 응답을 사전 정의
# 응답은 진짜 SDK 2.x 결과 객체다 — 칸 이름(is_error · input_schema)이 1.x(isError · inputSchema)와
# 달라, 옛 이름을 흉내 낸 가짜는 클라이언트 코드가 칸을 잘못 읽어도(조용히 None) 잡지 못한다.
# ---------------------------------------------------------------------------
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool  # noqa: E402


def _call_result(text: str, is_error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=is_error)


class _FakeSession:
    def __init__(
        self,
        tools: list[Tool] | None = None,
        call_result: CallToolResult | None = None,
        call_exc: Exception | None = None,
        call_delay: float = 0.0,
    ) -> None:
        self._tools = tools or []
        self._call_result = call_result or _call_result("ok")
        self._call_exc = call_exc
        self._call_delay = call_delay
        self.calls: list[tuple[str, dict | None]] = []

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> ListToolsResult:
        return ListToolsResult(tools=self._tools)

    async def call_tool(self, name: str, arguments=None, **_kw):
        self.calls.append((name, arguments))
        if self._call_delay:
            await asyncio.sleep(self._call_delay)
        if self._call_exc:
            raise self._call_exc
        return self._call_result


def _make_open_session_factory(session: _FakeSession):
    """``_open_session`` 의 대체 — async fn 이 async-cm 반환하는 시그니처 유지."""

    async def fake_open_session(cfg, timeout: float = 10.0):
        @asynccontextmanager
        async def _ctx():
            yield session

        return _ctx()

    return fake_open_session


# ---------------------------------------------------------------------------
# 각 테스트마다 _clients 풀 격리
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _reset_pool():
    fed.reset_clients_for_test()
    yield
    fed.reset_clients_for_test()


# ===========================================================================
# 1. _namespace 정상
# ===========================================================================
def test_namespace_basic() -> None:
    assert fed._namespace("analytics", "report_X") == "analytics__report_X"
    assert fed._namespace("hq", "list_things") == "hq__list_things"


# ===========================================================================
# 2. invalid alias regex 거부
# ===========================================================================
@pytest.mark.parametrize(
    "bad_alias",
    [
        "Analytics",    # 대문자
        "ana-lytics",   # dash
        "a",            # 너무 짧음 (regex 는 최소 2자 — 1 lead + 1+ tail)
        "1analytics",   # 숫자 시작
        "x" * 32,       # 너무 김
        "",             # 빈
    ],
)
def test_validate_invalid_alias_rejected(bad_alias: str) -> None:
    with pytest.raises(fed.UpstreamConfigError) as ei:
        fed.validate_upstream_config(
            {"alias": bad_alias, "transport": "http", "url": "http://x"}
        )
    assert ei.value.code == fed.ERR_INVALID_ALIAS


# ===========================================================================
# 3. yaml config 로더 — example 파일 그대로 파싱 성공
# ===========================================================================
def test_load_example_yaml() -> None:
    repo = Path(__file__).resolve().parents[2]
    example = repo / "config" / "upstream_mcps.example.yaml"
    assert example.exists(), f"example yaml missing: {example}"

    cfgs = fed._load_config_from_yaml(example)
    # example 에는 analytics (enabled) + hq (disabled) 2개 (stdio 는 주석)
    aliases = [c.alias for c in cfgs]
    assert "analytics" in aliases
    assert "hq" in aliases
    # auth 가 dict 로 파싱
    ana = next(c for c in cfgs if c.alias == "analytics")
    assert ana.transport == "http"
    assert ana.url.startswith("http://")
    assert ana.auth and ana.auth.get("type") == "bearer"


# ===========================================================================
# 4. ALIAS_TAKEN 검출 — 같은 alias 두 번
# ===========================================================================
def test_alias_taken_detection() -> None:
    cfgs = [
        fed.validate_upstream_config(
            {"alias": "analytics", "transport": "http", "url": "http://a"}
        ),
        fed.validate_upstream_config(
            {"alias": "analytics", "transport": "http", "url": "http://b"}
        ),
    ]
    with pytest.raises(fed.UpstreamConfigError) as ei:
        fed.validate_no_alias_collision(cfgs)
    assert ei.value.code == fed.ERR_ALIAS_TAKEN


# ===========================================================================
# 5. TOOL_CONFLICT 검출 — built-in discover 와 충돌
# ===========================================================================
def test_tool_conflict_with_builtin() -> None:
    """alias__tool 이 이미 등록된 이름 (built-in 또는 다른 upstream) 과 충돌."""
    # 시나리오 1: 이미 등록된 이름 셋에 analytics__report 가 들어있으면 충돌
    existing = {"discover", "analytics__report"}
    with pytest.raises(fed.UpstreamConfigError) as ei:
        fed.check_tool_conflict("analytics", "report", existing)
    assert ei.value.code == fed.ERR_TOOL_CONFLICT

    # 시나리오 2: built-in 과 충돌 — alias 가 비어있는 잘못 경로 가드
    # (정상 흐름에서는 alias 가 항상 있으므로 alias='' 케이스만 가드 검증)
    existing2: set[str] = set()
    # 정상 호출 — alias='analytics', tool='discover' 은 'analytics__discover' 로
    # 노출되므로 built-in 의 'discover' 와 충돌하지 않는다. 즉 통과.
    exposed = fed.check_tool_conflict("analytics", "discover", existing2)
    assert exposed == "analytics__discover"


# ===========================================================================
# 6. dispatch_call 정상 — fake session 으로 success path
# ===========================================================================
@pytest.mark.asyncio
async def test_dispatch_call_success(monkeypatch) -> None:
    cfg = fed.UpstreamConfig(
        alias="analytics", transport="http", url="http://fake/mcp/"
    )
    # 풀에 사전 등록 (register_all_upstreams 우회)
    fed._clients["analytics"] = fed._RegisteredUpstream(
        config=cfg,
        exposed_tools=["analytics__report"],
        raw_to_exposed={"report": "analytics__report"},
        last_health_status="ok",
    )

    fake = _FakeSession(call_result=_call_result("42"))
    monkeypatch.setattr(fed, "_open_session", _make_open_session_factory(fake))

    out = await fed.dispatch_call("analytics", "report", {"q": "hello"})

    assert out["ok"] is True
    assert out["alias"] == "analytics"
    assert out["tool"] == "report"
    assert out["error_code"] is None
    # 결과는 전송 줄 꼴의 열쇠(isError · content)로 싣는다 — 2.x 칸 이름(is_error)이 아니다
    assert out["result"]["isError"] is False and "is_error" not in out["result"]
    assert [(c["type"], c["text"]) for c in out["result"]["content"]] == [("text", "42")]
    assert fake.calls == [("report", {"q": "hello"})]


@pytest.mark.asyncio
async def test_dispatch_call_upstream_is_error(monkeypatch) -> None:
    """업스트림이 isError 결과를 내면 실패로 센다.

    SDK 2.x 의 칸은 is_error 다(isError 를 읽으면 늘 거짓).
    """
    cfg = fed.UpstreamConfig(alias="analytics", transport="http", url="http://fake/mcp/")
    fed._clients["analytics"] = fed._RegisteredUpstream(config=cfg)
    fake = _FakeSession(call_result=_call_result("bad input", is_error=True))
    monkeypatch.setattr(fed, "_open_session", _make_open_session_factory(fake))

    out = await fed.dispatch_call("analytics", "report", {})

    assert out["ok"] is False
    assert out["error_code"] == fed.ERR_UPSTREAM_PROTOCOL
    assert out["result"]["isError"] is True


@pytest.mark.asyncio
async def test_fetch_remote_tools_reads_input_schema(monkeypatch) -> None:
    """목록의 인자 스키마를 싣는다.

    SDK 2.x 의 칸은 input_schema 다(inputSchema 를 읽으면 늘 빈 {}).
    """
    schema = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    fake = _FakeSession(tools=[Tool(name="report", description="d", input_schema=schema)])
    monkeypatch.setattr(fed, "_open_session", _make_open_session_factory(fake))
    cfg = fed.UpstreamConfig(alias="analytics", transport="http", url="http://fake/mcp/")

    out = await fed._fetch_remote_tools(cfg)

    assert out == [{"name": "report", "description": "d", "input_schema": schema}]


# ===========================================================================
# 7. UPSTREAM_TIMEOUT — asyncio.TimeoutError 시 정확한 에러 코드
# ===========================================================================
@pytest.mark.asyncio
async def test_dispatch_call_timeout(monkeypatch) -> None:
    cfg = fed.UpstreamConfig(
        alias="slow", transport="http", url="http://slow/mcp/"
    )
    fed._clients["slow"] = fed._RegisteredUpstream(config=cfg)

    # call_tool 안에서 asyncio.wait_for 의 timeout 보다 긴 sleep → TimeoutError
    fake = _FakeSession(call_delay=10.0)
    monkeypatch.setattr(fed, "_open_session", _make_open_session_factory(fake))

    out = await fed.dispatch_call("slow", "slow_tool", {}, timeout=0.05)

    assert out["ok"] is False
    assert out["error_code"] == fed.ERR_UPSTREAM_TIMEOUT


# ===========================================================================
# 8. UPSTREAM_AUTH_FAILED — call_tool 이 401 풍 예외
# ===========================================================================
@pytest.mark.asyncio
async def test_dispatch_call_auth_failed(monkeypatch) -> None:
    cfg = fed.UpstreamConfig(
        alias="locked", transport="http", url="http://locked/mcp/"
    )
    fed._clients["locked"] = fed._RegisteredUpstream(config=cfg)

    fake = _FakeSession(call_exc=RuntimeError("HTTP 401 Unauthorized"))
    monkeypatch.setattr(fed, "_open_session", _make_open_session_factory(fake))

    out = await fed.dispatch_call("locked", "any_tool", {})

    assert out["ok"] is False
    assert out["error_code"] == fed.ERR_UPSTREAM_AUTH_FAILED


# ===========================================================================
# 9. _audit_log_call → mcp_proxy_calls 1행 INSERT (SQLite fixture)
# ===========================================================================
# 메모리 규칙: dev PC 에 aiosqlite install 금지. fixture 는 aiosqlite 필요 →
# 미설치 시 skip (운영 PG 환경에서는 통합 테스트가 별도로 검증).
aiosqlite_available = True
try:
    import aiosqlite  # type: ignore[import-not-found] # noqa: F401
except ImportError:
    aiosqlite_available = False


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치 — dev PC install 금지 규칙")
async def test_audit_log_inserts_row(test_session_maker) -> None:
    from sqlalchemy import select

    from api.db.models import MCPProxyCall

    async with test_session_maker() as session:
        await fed._audit_log_call(
            session=session,
            alias="analytics",
            raw_tool="report",
            exposed_tool="analytics__report",
            latency_ms=42,
            status="ok",
        )
        await session.commit()

    async with test_session_maker() as s2:
        rows = (await s2.execute(select(MCPProxyCall))).scalars().all()
        assert len(rows) == 1
        r = rows[0]
        assert r.upstream_alias == "analytics"
        assert r.raw_tool_name == "report"
        assert r.exposed_tool_name == "analytics__report"
        assert r.latency_ms == 42
        assert r.status == "ok"
        assert r.error_code is None


# ===========================================================================
# 10. register_all_upstreams (no config) → no-op (빈 list)
# ===========================================================================
def test_register_all_upstreams_no_config(monkeypatch) -> None:
    """env / DB 둘 다 없으면 빈 list. dev box 안전망."""
    monkeypatch.delenv("AIDH_UPSTREAM_CONFIG", raising=False)
    monkeypatch.delenv("AIDH_MCP_FEDERATION", raising=False)

    out = fed.register_all_upstreams(mcp=None)
    assert out == []


# ---------------------------------------------------------------------------
# 업스트림 답의 SSE 한 사건 상한 — SDK 2.x 기본 1 MiB 를 게이트웨이와 같은 128 MiB 로 연다(HWAXPortal docs/ste-stepforge-1117 SS-13)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("env,want", [
    (None, 128 * 1024 * 1024),          # 기본 — 1 MiB 를 넘는 옛 세대 결과가 끊기지 않는다
    ("5000000", 5_000_000),              # 손잡이 GATEWAY_BACKEND_MAX_EVENT_BYTES
    ("0", 128 * 1024 * 1024),            # 0 이하는 '끔' 이 아니라 기본값
    ("abc", 128 * 1024 * 1024),          # 숫자가 아니면 기본값
])
def test_open_session_은_사건_상한을_SDK_기본_1MiB_보다_크게_넘긴다(monkeypatch, env, want) -> None:
    import mcp.client.streamable_http as sh

    if env is None:
        monkeypatch.delenv("GATEWAY_BACKEND_MAX_EVENT_BYTES", raising=False)
    else:
        monkeypatch.setenv("GATEWAY_BACKEND_MAX_EVENT_BYTES", env)
    seen: dict = {}

    @asynccontextmanager
    async def fake_client(url, **kw):
        seen.update(kw)
        raise RuntimeError("여기서 멈춘다 — 넘긴 인자만 본다")
        yield  # pragma: no cover

    monkeypatch.setattr(sh, "streamable_http_client", fake_client)
    cfg = fed.UpstreamConfig(alias="analytics", transport="http", url="http://fake/mcp/")

    async def go():
        async with await fed._open_session(cfg, timeout=1.0):
            pass  # pragma: no cover

    with pytest.raises(RuntimeError):
        asyncio.run(go())
    assert seen.get("max_sse_event_size") == want
    assert want > sh.DEFAULT_MAX_SSE_EVENT_SIZE or env == "5000000"
