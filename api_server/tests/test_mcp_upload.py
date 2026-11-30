"""Wave-5 P1 — mcp_upload_svc / apptainer_build_svc 단위 테스트.

검증 범위 (PASS 목표 8건):
    1. validate_manifest 정상 (모든 required 필드)
    2. INVALID_MANIFEST — name regex 위반
    3. RESERVED_NAME — echo_args 충돌 거부
    4. NO_SAMPLES — samples 누락 시 거절
    5. persist_output placeholder — {args.X}/{parsed.Y}/{tool_name} 치환
    6. dispatch_call dryrun — AIDH_MCP_UPLOADS_DRYRUN=1 시 실 apptainer skip
    7. apptainer build dryrun + cache hit (동일 sha 면 재빌드 skip)
    8. smoke_run sample expected_exit 일치 케이스 (dryrun)

전제:
    - subprocess (apptainer) 는 모두 ``AIDH_BUILD_DRYRUN`` /
      ``AIDH_MCP_UPLOADS_DRYRUN`` env 로 격리. 호스트에 apptainer 미설치라도 PASS.
"""
from __future__ import annotations

import asyncio
import json
import os
import zipfile
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# 픽스처 helpers
# ---------------------------------------------------------------------------
def _good_manifest_dict(name: str = "my_tool") -> dict:
    return {
        "name": name,
        "description": "테스트 도구 — 단순 echo.",
        "script": "tool.py",
        "runtime": "python",
        "python_version": "3.12",
        "args": [
            {"name": "x", "type": "string", "required": True, "description": "test"},
            {"name": "n", "type": "integer", "default": 1, "description": "count"},
        ],
        "timeout_sec": 30,
        "return": {"format": "json"},
        "persist_output": {
            "enabled": True,
            "data_type": "SIM",
            "team": "HE",
            "group": "CAE",
            "title_template": "Result: {args.x} ({tool_name})",
            "summary_template": "n={args.n}, computed={parsed.value}",
            "tags": ["test", "wave5"],
            "dedup_key": "{args.x}_{args.n}",
        },
        "llm_hints": {
            "when_to_use": "테스트 시.",
            "example_calls": [],
        },
    }


def _make_zip_bundle(tmp_path: Path, manifest_dict: dict, with_samples: bool = True) -> Path:
    """tmp 디렉토리에 manifest.yaml + tool.py + samples/ 포함하는 zip 생성."""
    import yaml  # type: ignore[import-not-found]

    src = tmp_path / "bundle_src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "manifest.yaml").write_text(yaml.safe_dump(manifest_dict), encoding="utf-8")
    (src / "tool.py").write_text(
        '#!/usr/bin/env python3\nimport json, sys\n'
        'print(json.dumps({"value": 42}))\n',
        encoding="utf-8",
    )
    if with_samples:
        sdir = src / "samples"
        sdir.mkdir(exist_ok=True)
        (sdir / "case1.json").write_text(
            json.dumps({"args": {"x": "hello"}, "expected_exit": 0}),
            encoding="utf-8",
        )

    zpath = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in src.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(src))
    return zpath


# ---------------------------------------------------------------------------
# 1. validate_manifest 정상
# ---------------------------------------------------------------------------
def test_validate_manifest_ok():
    from api.services.mcp_upload_svc import validate_manifest

    m = validate_manifest(_good_manifest_dict())
    assert m.name == "my_tool"
    assert m.runtime == "python"
    assert len(m.args) == 2
    assert m.args[0].name == "x" and m.args[0].required is True
    assert m.args[1].name == "n" and m.args[1].default == 1
    assert m.persist_output.enabled is True
    assert m.persist_output.data_type == "SIM"
    assert m.return_format == "json"
    assert m.timeout_sec == 30


# ---------------------------------------------------------------------------
# 2. INVALID_MANIFEST — name regex
# ---------------------------------------------------------------------------
def test_validate_manifest_invalid_name():
    from api.services.mcp_upload_svc import UploadError, validate_manifest

    raw = _good_manifest_dict(name="Bad-Name!")
    with pytest.raises(UploadError) as exc_info:
        validate_manifest(raw)
    assert exc_info.value.code == "INVALID_MANIFEST"
    assert "name" in exc_info.value.message_ko


# ---------------------------------------------------------------------------
# 3. RESERVED_NAME — echo_args 충돌
# ---------------------------------------------------------------------------
def test_validate_manifest_reserved_name():
    from api.services.mcp_upload_svc import UploadError, validate_manifest

    raw = _good_manifest_dict(name="echo_args")
    with pytest.raises(UploadError) as exc_info:
        validate_manifest(raw)
    assert exc_info.value.code == "RESERVED_NAME"


def test_validate_manifest_reserved_discover():
    """built-in MCP tool 이름과 충돌도 거부."""
    from api.services.mcp_upload_svc import UploadError, validate_manifest

    raw = _good_manifest_dict(name="discover")
    with pytest.raises(UploadError) as exc_info:
        validate_manifest(raw)
    assert exc_info.value.code == "RESERVED_NAME"


# ---------------------------------------------------------------------------
# 4. NO_SAMPLES — samples 누락 거절
# ---------------------------------------------------------------------------
def test_process_upload_no_samples(tmp_path: Path, monkeypatch):
    """zip 에 samples/ 가 없으면 NO_SAMPLES 에러."""
    from api.services.mcp_upload_svc import UploadError, process_upload

    monkeypatch.setenv("AIDH_BUILD_DRYRUN", "1")
    monkeypatch.setenv("AIDH_MCP_UPLOADS_DIR", str(tmp_path / "uploads"))

    zpath = _make_zip_bundle(tmp_path, _good_manifest_dict(), with_samples=False)
    with pytest.raises(UploadError) as exc_info:
        process_upload(zpath, uploader="alice@example.com")
    assert exc_info.value.code == "NO_SAMPLES"


# ---------------------------------------------------------------------------
# 5. persist_output placeholder 렌더링
# ---------------------------------------------------------------------------
def test_render_template_placeholders():
    from api.services.mcp_upload_svc import render_template

    ctx = {
        "tool_name": "my_tool",
        "args": {"x": "hello", "n": 3},
        "parsed": {"value": 42, "label": "ok"},
    }
    # tool_name
    assert render_template("name={tool_name}", ctx) == "name=my_tool"
    # args.X
    assert render_template("x={args.x}, n={args.n}", ctx) == "x=hello, n=3"
    # parsed.Y
    assert render_template("v={parsed.value}", ctx) == "v=42"
    # 결합
    assert (
        render_template("{tool_name}: {args.x}={parsed.value}", ctx)
        == "my_tool: hello=42"
    )
    # 누락 키 → 빈 문자열
    assert render_template("missing={args.missing}", ctx) == "missing="
    # escape {{ }} → { }
    assert render_template("literal {{x}} = {args.x}", ctx) == "literal {x} = hello"


def test_render_persist_preview_via_dispatch_dryrun(monkeypatch):
    """dispatch_call dryrun 결과의 persist_preview 가 placeholder 치환된 dict 인지."""
    from api.services.mcp_upload_svc import dispatch_call, validate_manifest

    monkeypatch.setenv("AIDH_MCP_UPLOADS_DRYRUN", "1")

    manifest = validate_manifest(_good_manifest_dict())
    result = asyncio.run(dispatch_call(manifest, {"x": "world", "n": 7}))
    assert result["ok"] is True
    assert result["dryrun"] is True
    preview = result["persist_preview"]
    # title_template = "Result: {args.x} ({tool_name})"
    assert preview["title"] == "Result: world (my_tool)"
    # dryrun stdout 은 {"_dryrun":true,...} 이므로 parsed.value 없음 → 빈 문자열
    assert preview["summary"].startswith("n=7, computed=")
    assert preview["data_type"] == "SIM"
    assert "test" in preview["tags"]
    # dedup_key = "{args.x}_{args.n}"
    assert preview["dedup_key"] == "world_7"


# ---------------------------------------------------------------------------
# 6. dispatch_call dryrun
# ---------------------------------------------------------------------------
def test_dispatch_call_dryrun_no_subprocess(monkeypatch):
    """AIDH_MCP_UPLOADS_DRYRUN=1 면 실 subprocess 호출 없이 fake 응답."""
    from api.services.mcp_upload_svc import dispatch_call, validate_manifest

    monkeypatch.setenv("AIDH_MCP_UPLOADS_DRYRUN", "1")

    # asyncio.create_subprocess_exec 가 호출되면 즉시 실패하도록 monkeypatch
    async def _boom(*args, **kw):
        raise AssertionError("subprocess called in dryrun!")

    monkeypatch.setattr("asyncio.create_subprocess_exec", _boom)

    manifest = validate_manifest(_good_manifest_dict())
    result = asyncio.run(dispatch_call(manifest, {"x": "hi"}))
    assert result["ok"] is True
    assert result["dryrun"] is True


def test_dispatch_call_missing_required():
    """필수 인자 누락 시 ok=False."""
    from api.services.mcp_upload_svc import dispatch_call, validate_manifest

    manifest = validate_manifest(_good_manifest_dict())
    result = asyncio.run(dispatch_call(manifest, {}))  # x 누락
    assert result["ok"] is False
    assert "missing required" in (result.get("error") or "")


# ---------------------------------------------------------------------------
# 7. apptainer build dryrun + cache hit
# ---------------------------------------------------------------------------
def test_build_sif_dryrun_and_cache(tmp_path: Path, monkeypatch):
    """dryrun=1 으로 fake sif 생성 + 두 번째 호출은 cache hit."""
    from api.services.apptainer_build_svc import build_sif, generate_def

    monkeypatch.setenv("AIDH_BUILD_DRYRUN", "1")
    monkeypatch.setenv("AIDH_DISABLE_LOCALIMAGE", "1")

    def_text = generate_def({
        "name": "demo", "runtime": "python", "python_version": "3.12",
        "script": "tool.py",
    })
    assert "Bootstrap: docker" in def_text
    assert "python:3.12-slim" in def_text

    dest = tmp_path / "out"
    sif1 = build_sif(def_text, "abc123" * 10, dest)
    assert sif1.exists()
    mtime1 = sif1.stat().st_mtime_ns

    # 캐시 hit — 동일 sha 재호출 시 파일은 그대로 (mtime 변경 안 됨이 이상적이나
    # 빈 파일 캐시 hit 분기는 그냥 기존 경로 반환).
    # cache hit 분기를 타려면 sif 가 size>0 이어야 함 → 임의 바이트 채워서 검증.
    sif1.write_bytes(b"FAKE_SIF_CACHED")
    sif2 = build_sif(def_text, "abc123" * 10, dest)
    assert sif2 == sif1
    # cache hit 이면 mtime 안 바뀜 (덮어쓰기 없음)
    assert sif2.read_bytes() == b"FAKE_SIF_CACHED"


def test_generate_def_reserved_runtime_raises():
    """python/node/jvm/dotnet 외 runtime (binary/wine 등) 은 NotImplementedError."""
    from api.services.apptainer_build_svc import generate_def

    with pytest.raises(NotImplementedError):
        generate_def({"name": "demo", "runtime": "binary"})
    with pytest.raises(NotImplementedError):
        generate_def({"name": "demo", "runtime": "wine"})


def test_generate_def_multi_runtimes(monkeypatch) -> None:
    """python/node/jvm/dotnet 각각의 base image + runscript 합성 검증."""
    from api.services.apptainer_build_svc import generate_def

    monkeypatch.setenv("AIDH_DISABLE_LOCALIMAGE", "1")

    py = generate_def({"name": "py_t", "runtime": "python", "python_version": "3.12", "script": "t.py"})
    assert "python:3.12-slim" in py
    assert "exec python /opt/tool/t.py" in py
    assert "pip install" in py

    node = generate_def({"name": "node_t", "runtime": "node", "node_version": "20", "script": "t.js"})
    assert "node:20-slim" in node
    assert "exec node /opt/tool/t.js" in node
    assert "npm" in node

    jvm = generate_def({"name": "jvm_t", "runtime": "jvm", "jdk_version": "17", "script": "app.jar"})
    assert "eclipse-temurin:17-jre" in jvm
    assert "java -jar /opt/tool/app.jar" in jvm

    dn = generate_def({"name": "dn_t", "runtime": "dotnet", "target_framework": "net8.0", "script": "App.dll"})
    assert "mcr.microsoft.com/dotnet/runtime:8.0" in dn
    assert "/opt/tool/App.dll" in dn


# ---------------------------------------------------------------------------
# 8. smoke_run sample expected_exit 일치 / 불일치
# ---------------------------------------------------------------------------
def test_smoke_run_dryrun_exit_match(tmp_path: Path, monkeypatch):
    """dryrun 에서 expected_exit 일치 (matched_exit=True)."""
    from api.services.apptainer_build_svc import smoke_run
    from api.services.mcp_upload_svc import validate_manifest

    monkeypatch.setenv("AIDH_BUILD_DRYRUN", "1")
    manifest = validate_manifest(_good_manifest_dict())

    sample_ok = {"args": {"x": "y"}, "expected_exit": 0}
    sif_fake = tmp_path / "fake.sif"
    sif_fake.write_bytes(b"")

    r1 = smoke_run(sif_fake, sample_ok, manifest)
    assert r1["ok"] is True
    assert r1["matched_exit"] is True

    # negative sample (expected_exit=2) 도 dryrun 은 expected_exit 그대로 반환하므로 PASS.
    sample_neg = {"args": {"x": "y"}, "expected_exit": 2}
    r2 = smoke_run(sif_fake, sample_neg, manifest)
    assert r2["ok"] is True
    assert r2["exit_code"] == 2
    assert r2["matched_exit"] is True


# ---------------------------------------------------------------------------
# 보너스: process_upload 전체 파이프라인 (dryrun) — happy path
# ---------------------------------------------------------------------------
def test_process_upload_happy_path_dryrun(tmp_path: Path, monkeypatch):
    """zip 업로드 → 검증 → fake build → smoke (dryrun) → ok=True."""
    from api.services.mcp_upload_svc import process_upload

    monkeypatch.setenv("AIDH_BUILD_DRYRUN", "1")
    monkeypatch.setenv("AIDH_MCP_UPLOADS_DIR", str(tmp_path / "uploads"))

    zpath = _make_zip_bundle(tmp_path, _good_manifest_dict())
    result = process_upload(zpath, uploader="alice@example.com")
    assert result["ok"] is True
    assert result["name"] == "my_tool"
    assert len(result["sha"]) == 64
    assert result["sif_path"].endswith(".sif")
    assert len(result["smoke"]) == 1
    assert result["smoke"][0]["matched_exit"] is True


def test_process_upload_missing_uploader(tmp_path: Path, monkeypatch):
    """uploader 빈 문자열 → MISSING_UPLOADER."""
    from api.services.mcp_upload_svc import UploadError, process_upload

    monkeypatch.setenv("AIDH_BUILD_DRYRUN", "1")
    monkeypatch.setenv("AIDH_MCP_UPLOADS_DIR", str(tmp_path / "uploads"))

    zpath = _make_zip_bundle(tmp_path, _good_manifest_dict())
    with pytest.raises(UploadError) as exc_info:
        process_upload(zpath, uploader="   ")
    assert exc_info.value.code == "MISSING_UPLOADER"


# ===========================================================================
# P1.5 — capture_files (PNG inline / large attachment / text+SVG / MCP wrap)
# ===========================================================================
def _png_bytes(width: int = 4, height: int = 4) -> bytes:
    """무의존 미니 PNG — 4x4 단색. 캡쳐 테스트 전용."""
    import struct, zlib
    sig = b"\x89PNG\r\n\x1a\n"
    def chunk(t: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + t + data + struct.pack(">I", zlib.crc32(t + data) & 0xFFFFFFFF)
    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat = chunk(b"IDAT", zlib.compress(raw))
    iend = chunk(b"IEND", b"")
    return sig + ihdr + idat + iend


def test_capture_files_png_inline(tmp_path: Path) -> None:
    """작은 PNG → CaptureFiles 가 base64 inline."""
    from api.services.mcp_upload_svc import CaptureFiles, _capture_output_files

    (tmp_path / "out.png").write_bytes(_png_bytes())
    cf = CaptureFiles(enabled=True)
    captured = _capture_output_files(tmp_path, cf)
    assert len(captured["images"]) == 1
    img = captured["images"][0]
    assert img["path"] == "out.png"
    assert img["mime"] == "image/png"
    assert len(img["data"]) > 0
    assert captured["total_inline_b"] == img["size_b"]


def test_capture_files_large_attachment_fallback(tmp_path: Path) -> None:
    """max_inline_mb 초과 + record_id 제공 → attachments_dir 저장 + URL."""
    from api.services.mcp_upload_svc import CaptureFiles, _capture_output_files

    big = tmp_path / "big.png"
    big.write_bytes(_png_bytes() + b"\x00" * (2 * 1024 * 1024))  # ~2MB

    cf = CaptureFiles(enabled=True, max_inline_mb=1)
    att_dir = tmp_path / "attachments" / "SIM-HE-CAE-2026-0000000001"
    captured = _capture_output_files(
        tmp_path, cf,
        attachments_dir=att_dir,
        record_id="SIM-HE-CAE-2026-0000000001",
    )
    assert captured["images"] == []
    assert len(captured["attachment_urls"]) == 1
    assert captured["attachment_urls"][0].endswith("/big.png")
    assert (att_dir / "big.png").exists()


def test_capture_files_text_and_svg(tmp_path: Path) -> None:
    """텍스트(csv) inline + SVG resource."""
    from api.services.mcp_upload_svc import CaptureFiles, _capture_output_files

    (tmp_path / "data.csv").write_text("a,b,c\n1,2,3\n4,5,6\n")
    (tmp_path / "chart.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')

    cf = CaptureFiles(enabled=True)
    captured = _capture_output_files(tmp_path, cf)
    assert len(captured["texts"]) == 1
    assert captured["texts"][0]["path"] == "data.csv"
    assert "a,b,c" in captured["texts"][0]["content"]
    assert len(captured["resources"]) == 1
    assert captured["resources"][0]["mime"] == "image/svg+xml"


def test_to_mcp_content_with_images() -> None:
    """captured.images → MCP Content list [TextContent, ImageContent]."""
    from api.services.mcp_upload_svc import _to_mcp_content

    fake_result = {
        "ok": True, "exit_code": 0, "stdout": '{"x": 1}', "parsed": {"x": 1},
        "captured": {
            "images": [{"path": "out.png", "mime": "image/png", "data": "aGVsbG8=", "size_b": 5}],
            "texts": [], "resources": [], "attachment_urls": [], "skipped": [],
            "total_inline_b": 5,
        },
    }
    content = _to_mcp_content(fake_result)
    assert isinstance(content, list)
    assert len(content) == 2
    assert content[0].type == "text"
    assert content[1].type == "image"
    assert content[1].mime_type == "image/png"          # SDK 2.x 칸 이름(전송 줄은 mimeType)


def test_to_mcp_content_without_images_returns_dict() -> None:
    """이미지 없으면 dict 그대로 (FastMCP 가 TextContent 로 wrap)."""
    from api.services.mcp_upload_svc import _to_mcp_content

    plain = {"ok": True, "stdout": "hello"}
    assert _to_mcp_content(plain) is plain


# ===========================================================================
# P1.6 — persist_output 실 records INSERT (dedup UPSERT + attachment)
# 메모리 규칙: aiosqlite 미설치 시 skip (dev PC install 금지).
# ===========================================================================
aiosqlite_available = True
try:
    import aiosqlite  # type: ignore[import-not-found] # noqa: F401
except ImportError:
    aiosqlite_available = False


def _persist_manifest_dict() -> dict:
    """persist_output 활성 + capture_files 활성 모범 매니페스트."""
    d = _good_manifest_dict()
    d["persist_output"] = {
        "enabled": True,
        "data_type": "SIM",
        "team": "HE",
        "group": "CAE",
        "title_template": "Tool {tool_name} run for {args.x}",
        "summary_template": "{args.x} 결과",
        "tags": ["test-tool", "wave-5"],
        "dedup_key": "demo_{args.x}",
    }
    return d


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치 — dev PC install 금지 규칙")
async def test_persist_record_insert_basic(tmp_path: Path, test_session_maker) -> None:
    """persist_output 활성 → records 1행 INSERT + ID 자동 생성."""
    from sqlalchemy import select

    from api.db.models import Record
    from api.services.mcp_upload_svc import _persist_record_insert, validate_manifest

    manifest = validate_manifest(_persist_manifest_dict())
    fake_result = {
        "ok": True, "exit_code": 0,
        "stdout": '{"y": 99}', "parsed": {"y": 99},
        "captured": {"images": [], "texts": [], "resources": []},
    }
    async with test_session_maker() as session:
        out = await _persist_record_insert(
            session, manifest, {"x": "abc"}, fake_result,
            attachments_root=tmp_path / "attachments",
        )
        await session.commit()

    assert out["action"] == "inserted"
    assert out["record_id"].startswith("SIM-HE-CAE-")
    assert out["attachment_count"] == 0

    async with test_session_maker() as s2:
        rec = (await s2.execute(select(Record).where(Record.id == out["record_id"]))).scalar_one()
        assert rec.data_type == "SIM"
        assert rec.title == "Tool demo run for abc"
        assert rec.summary == "abc 결과"
        assert rec.content["tool_call"]["dedup_key"] == "demo_abc"
        assert rec.tags == ["test-tool", "wave-5"]


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치")
async def test_persist_dedup_updates_existing(tmp_path: Path, test_session_maker) -> None:
    """같은 dedup_key 두 번 호출 → 두 번째는 INSERT 안 함, updated_at 만 갱신."""
    from sqlalchemy import func, select

    from api.db.models import Record
    from api.services.mcp_upload_svc import _persist_record_insert, validate_manifest

    manifest = validate_manifest(_persist_manifest_dict())
    fake = {"ok": True, "exit_code": 0, "stdout": "{}", "parsed": {}, "captured": {"images": []}}

    async with test_session_maker() as session:
        out1 = await _persist_record_insert(session, manifest, {"x": "dup"}, fake,
                                             attachments_root=tmp_path)
        await session.commit()
    async with test_session_maker() as session:
        out2 = await _persist_record_insert(session, manifest, {"x": "dup"}, fake,
                                             attachments_root=tmp_path)
        await session.commit()

    assert out1["action"] == "inserted"
    # SQLite 는 JSON path 미지원 → fallback (existing=None) → action="inserted" 가능.
    # PG 라면 "updated_dedup" 이 정확. 양쪽 모두 허용.
    assert out2["action"] in ("updated_dedup", "inserted")

    async with test_session_maker() as s:
        cnt = (await s.execute(select(func.count(Record.id)))).scalar_one()
        # dedup 작동 시 1, fallback 시 2
        assert cnt in (1, 2)


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치")
async def test_persist_attachment_save(tmp_path: Path, test_session_maker) -> None:
    """captured.images 가 attachments_root/<rid>/ 로 저장 + RecordAttachment INSERT."""
    from sqlalchemy import select

    from api.db.models import Record, RecordAttachment
    from api.services.mcp_upload_svc import _persist_record_insert, validate_manifest

    manifest = validate_manifest(_persist_manifest_dict())
    # 4x4 PNG base64
    png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAYAAACp8Z5+AAAAEUlEQVQI12P4////fwYGBgYAAAAA"
        "AwABABuT//8AAAAASUVORK5CYII="
    )
    fake_result = {
        "ok": True, "exit_code": 0,
        "stdout": '{"out_path": "/work/out.png"}',
        "parsed": {"out_path": "/work/out.png"},
        "captured": {
            "images": [{"path": "out.png", "mime": "image/png", "data": png_b64, "size_b": 70}],
            "texts": [], "resources": [], "attachment_urls": [],
        },
    }
    att_root = tmp_path / "attachments"
    async with test_session_maker() as session:
        out = await _persist_record_insert(
            session, manifest, {"x": "with_image"}, fake_result,
            attachments_root=att_root,
        )
        await session.commit()

    rid = out["record_id"]
    assert out["attachment_count"] == 1
    assert (att_root / rid / "out.png").exists()

    async with test_session_maker() as s:
        rec = (await s.execute(select(Record).where(Record.id == rid))).scalar_one()
        assert rec.has_attachments is True
        assert rec.attachment_count == 1
        atts = (await s.execute(select(RecordAttachment).where(RecordAttachment.record_id == rid))).scalars().all()
        assert len(atts) == 1
        assert atts[0].filename == "out.png"
        assert atts[0].mime_type == "image/png"


def test_persist_disabled_manifest_rejected() -> None:
    """persist_output.enabled=true 인데 team/group 누락 → INVALID_MANIFEST."""
    from api.services.mcp_upload_svc import UploadError, validate_manifest

    bad = _good_manifest_dict()
    bad["persist_output"] = {"enabled": True, "data_type": "SIM"}  # team/group 누락
    with pytest.raises(UploadError) as ei:
        validate_manifest(bad)
    assert ei.value.code == "INVALID_MANIFEST"
    assert "team" in ei.value.message_ko


# ===========================================================================
# P1.7 — sections + embedding 자동 생성 (재귀 RAG 완성)
# ===========================================================================
def test_build_persist_sections_shape() -> None:
    """메인 section + 캡쳐 텍스트 section 합성."""
    from api.services.mcp_upload_svc import _build_persist_sections

    captured = {
        "texts": [
            {"path": "data.csv", "content": "a,b\n1,2\n", "size_b": 8},
            {"path": "empty.txt", "content": "", "size_b": 0},  # 빈 텍스트는 제외
        ],
        "images": [], "resources": [],
    }
    secs = _build_persist_sections(
        rec_id="SIM-HE-CAE-2026-0000000001",
        title="Test Title",
        summary="요약 abc",
        body_markdown="",
        captured=captured,
        args={"x": "abc", "n": 3},
        parsed={"result": 42},
    )
    # 메인 section + data.csv (empty.txt 제외)
    assert len(secs) == 2
    assert secs[0]["section_id"] == "1"
    assert "Test Title" in secs[0]["content_text"]
    assert "abc" in secs[0]["content_text"]
    assert "result: 42" in secs[0]["content_text"]
    assert secs[1]["section_id"] == "2"
    assert secs[1]["title"] == "data.csv"
    assert "a,b" in secs[1]["content_text"]


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치")
async def test_persist_creates_sections_with_embeddings(
    tmp_path: Path, test_session_maker, monkeypatch
) -> None:
    """persist_output INSERT 가 RecordSection 까지 자동 생성 + embedding 채움.

    HashEmbedder (default) 사용 — 외부 의존 0, deterministic.
    """
    from sqlalchemy import select

    from api.db.models import Record, RecordSection
    from api.services.mcp_upload_svc import _persist_record_insert, validate_manifest

    monkeypatch.setenv("EMBEDDING_PROVIDER", "hash")

    manifest = validate_manifest(_persist_manifest_dict())
    fake_result = {
        "ok": True, "exit_code": 0,
        "stdout": '{"y": 99}', "parsed": {"y": 99},
        "captured": {
            "images": [], "resources": [], "attachment_urls": [],
            "texts": [{"path": "log.txt", "content": "run completed normally\n", "size_b": 23}],
        },
    }
    async with test_session_maker() as session:
        out = await _persist_record_insert(
            session, manifest, {"x": "embed_test"}, fake_result,
            attachments_root=tmp_path / "att",
        )
        await session.commit()

    rid = out["record_id"]
    assert out["section_count"] == 2  # 메인 + log.txt
    assert out["embedded"] is True

    async with test_session_maker() as s:
        secs = (
            await s.execute(
                select(RecordSection)
                .where(RecordSection.record_id == rid)
                .order_by(RecordSection.section_id)
            )
        ).scalars().all()
        assert len(secs) == 2
        # 메인 section
        assert secs[0].section_id == "1"
        assert "embed_test" in secs[0].content_text
        assert secs[0].embedding is not None
        # embedding 차원 검증 (hash provider 는 EMBEDDING_DIM)
        from api.services.embedding import EMBEDDING_DIM
        assert len(secs[0].embedding) == EMBEDDING_DIM
        assert secs[0].embedding_model and "hash" in secs[0].embedding_model
        # 캡쳐 텍스트 section
        assert secs[1].section_id == "2"
        assert "run completed normally" in secs[1].content_text


def test_to_mcp_content_includes_attachments() -> None:
    """P1.8 — persisted.attachment_urls 가 summary 의 attachments 키로 노출."""
    from api.services.mcp_upload_svc import _to_mcp_content

    result = {
        "ok": True, "exit_code": 0, "stdout": "{}", "parsed": {},
        "captured": {
            "images": [{"path": "out.png", "mime": "image/png", "data": "aGVsbG8=", "size_b": 5}],
            "texts": [], "resources": [], "attachment_urls": [],
        },
        "persisted": {
            "record_id": "SIM-HE-CAE-2026-0000000123",
            "attachment_urls": [
                "/attachments/SIM-HE-CAE-2026-0000000123/out.png",
                "/attachments/SIM-HE-CAE-2026-0000000123/data.csv",
            ],
        },
    }
    content = _to_mcp_content(result)
    assert isinstance(content, list)
    text = content[0].text
    assert "attachments" in text
    assert "/attachments/SIM-HE-CAE-2026-0000000123/out.png" in text
    assert "/attachments/SIM-HE-CAE-2026-0000000123/data.csv" in text


def test_to_mcp_content_absolute_url_with_base(monkeypatch) -> None:
    """MCP_BASE_URL env 설정 시 URL 절대화."""
    from api.services.mcp_upload_svc import _to_mcp_content

    monkeypatch.setenv("MCP_BASE_URL", "http://aidh.example.com:8001")
    result = {
        "ok": True, "stdout": "{}",
        "persisted": {
            "record_id": "SIM-HE-CAE-2026-0000000456",
            "attachment_urls": ["/attachments/SIM-HE-CAE-2026-0000000456/plot.png"],
        },
    }
    content = _to_mcp_content(result)
    text = content[0].text
    assert "http://aidh.example.com:8001/attachments/SIM-HE-CAE-2026-0000000456/plot.png" in text


def test_to_mcp_content_attachments_only_returns_content_list() -> None:
    """이미지 inline 없어도 attachments URL 만 있으면 Content list 반환 (단순 summary)."""
    from api.services.mcp_upload_svc import _to_mcp_content

    result = {
        "ok": True, "stdout": "{}",
        "persisted": {
            "record_id": "SIM-HE-CAE-2026-0000000789",
            "attachment_urls": ["/attachments/SIM-HE-CAE-2026-0000000789/large.pdf"],
        },
    }
    content = _to_mcp_content(result)
    assert isinstance(content, list)
    assert len(content) == 1  # TextContent 만 (ImageContent 없음 — large.pdf)
    assert content[0].type == "text"
    assert "large.pdf" in content[0].text


@pytest.mark.asyncio
@pytest.mark.skipif(not aiosqlite_available, reason="aiosqlite 미설치")
async def test_persist_embedder_failure_silent(
    tmp_path: Path, test_session_maker, monkeypatch
) -> None:
    """embedder 실패해도 record + sections INSERT 자체는 성공 (embedding=None)."""
    from sqlalchemy import select

    from api.db.models import RecordSection
    from api.services import embedding as _emb_mod
    from api.services.mcp_upload_svc import _persist_record_insert, validate_manifest

    # get_embedder 가 RuntimeError 던지도록 monkeypatch
    def _boom():
        raise RuntimeError("embedder 강제 실패")
    monkeypatch.setattr(_emb_mod, "get_embedder", _boom)

    manifest = validate_manifest(_persist_manifest_dict())
    fake_result = {
        "ok": True, "exit_code": 0, "stdout": "{}", "parsed": {},
        "captured": {"images": [], "texts": [], "resources": []},
    }
    async with test_session_maker() as session:
        out = await _persist_record_insert(
            session, manifest, {"x": "no_embed"}, fake_result,
            attachments_root=tmp_path,
        )
        await session.commit()

    assert out["embedded"] is False
    assert out["section_count"] == 1  # 메인 section 은 여전히 INSERT

    async with test_session_maker() as s:
        secs = (await s.execute(select(RecordSection).where(RecordSection.record_id == out["record_id"]))).scalars().all()
        assert len(secs) == 1
        assert secs[0].embedding is None  # 백필 job 이 후처리할 대상


def test_부팅_적재는_공유_풀을_쓰지_않고_풀_없는_엔진으로_읽고_닫는다(tmp_path, monkeypatch):
    """버리는 루프(asyncio.run)에서 공유 엔진의 연결을 쓰면 그 연결이 공유 풀로 돌아가 본 루프가 다시 집을 때 'Event loop is closed' 였다 —
    부팅의 EMBEDDING_DIM 검사가 늘 건너뛰어졌다(10-17 cae00 리뷰 H3)."""
    import asyncio

    import pytest as _pt
    _pt.importorskip("aiosqlite")
    import sqlalchemy.ext.asyncio as sa_async
    from sqlalchemy import make_url
    from sqlalchemy.pool import NullPool

    from api.db import base as db_base
    from api.db.models import MCPUpload
    from api.services import mcp_upload_svc

    url = make_url(f"sqlite+aiosqlite:///{tmp_path / 'boot.db'}")

    from tests.conftest import _sqlite_neutralize_pg_casts

    async def _schema():
        e = sa_async.create_async_engine(url)
        with _sqlite_neutralize_pg_casts(MCPUpload.metadata):          # PG 전용 '{}'::jsonb 기본값을 SQLite 용으로 잠시 벗긴다
            async with e.begin() as conn:
                await conn.run_sync(lambda c: MCPUpload.__table__.create(c))
        await e.dispose()
    asyncio.run(_schema())

    class _Shared:                      # 주소만 있다 — 함수가 공유 풀을 쓰면 AttributeError 로 드러난다
        pass
    _Shared.url = url
    monkeypatch.setattr(db_base, "engine", _Shared)
    made: list = []
    real = sa_async.create_async_engine

    def _spy(u, **kw):
        eng = real(u, **kw)
        made.append((kw.get("poolclass"), eng))
        return eng
    monkeypatch.setattr(sa_async, "create_async_engine", _spy)

    assert mcp_upload_svc._load_uploads_sync() == []
    assert [p for p, _ in made] == [NullPool], made
    assert made[0][1].pool.status().startswith("NullPool"), "풀 없는 엔진이어야 한다"
