"""Phase 1 tests: v8 actions/grants, capability layer, local Agent router, and ASR guardrails."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from siftark.application.agent_router import route_local_turn
from siftark.application.capabilities import (
    InteractionContext,
    build_registry,
    cancel_action,
    confirm_action,
    reject_action,
    request_transcription_action,
)
from siftark.application.capabilities.actions import maybe_enqueue_auto_transcription
from siftark.application.transcription_settings import (
    load_transcription_settings,
    save_transcription_settings,
)
from siftark.application.workspace import Workspace
from siftark.asr.destination import (
    classify_asr_endpoint,
    endpoint_fingerprint,
    probe_local_asr,
)
from siftark.asr.omlx import OmlxAsrProvider
from siftark.asr.provider import TranscriptResult, TranscriptSegment
from siftark.catalog import MIGRATIONS, connect, current_version, migrate
from siftark.desktop import bridge, views
from siftark.jobs.asr_worker import AsrWorker
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.policy import load_policy
from siftark.service import ClipService, LibraryConfig
from siftark.service.resource_state import inspect_resource_state


class _TestMediaHooks:
    """Mutable media hook dispatch for synthetic test PlatformPlugin."""

    fetch_temporary_audio = None
    ensure_persistent_audio = None
    ensure_vision_media = None


_TEST_MEDIA_HOOKS = _TestMediaHooks()


def _dispatch_test_asr_media(
    conn,
    resource_id: str,
    *,
    library_root: Path,
    policy,
    capture_id: str | None = None,
    work_dir: Path | None = None,
    temporary: bool = False,
    runner=None,
) -> Path | None:
    if temporary:
        fn = _TEST_MEDIA_HOOKS.fetch_temporary_audio
        if fn is None:
            return None
        return fn(
            conn,
            resource_id,
            library_root=library_root,
            policy=policy,
            work_dir=work_dir,
            runner=runner,
        )
    fn = _TEST_MEDIA_HOOKS.ensure_persistent_audio
    if fn is None:
        return None
    return fn(
        conn,
        resource_id,
        library_root=library_root,
        policy=policy,
        capture_id=capture_id,
        runner=runner,
    )


def _dispatch_test_vision_media(
    conn,
    resource_id: str,
    *,
    library_root: Path,
    policy,
    capture_id: str | None = None,
) -> Path | None:
    fn = _TEST_MEDIA_HOOKS.ensure_vision_media
    if fn is None:
        return None
    return fn(
        conn,
        resource_id,
        library_root=library_root,
        policy=policy,
        capture_id=capture_id,
    )


@pytest.fixture(autouse=True)
def _register_test_bilibili_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register synthetic bilibili PlatformPlugin for ASR/vision core tests."""
    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", None)
    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "ensure_persistent_audio", None)
    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "ensure_vision_media", None)
    register_plugin(
        Plugin(
            name="test-bili-asr-fixture",
            platforms=(
                PlatformPlugin(
                    id="bilibili",
                    label="B站",
                    source_kind="bilibili",
                    is_video=True,
                    supports_local_asr=True,
                    ensure_asr_media=_dispatch_test_asr_media,
                    ensure_vision_media=_dispatch_test_vision_media,
                ),
            ),
        )
    )


def _write_policy(
    root: Path, *, endpoint: str = "http://127.0.0.1:8000/v1/audio/transcriptions"
) -> Path:
    policy_dir = root / "policy"
    policy_dir.mkdir(parents=True, exist_ok=True)
    path = policy_dir / "policy.json"
    data = {
        "schema_version": 1,
        "privacy_mode": "strict_local",
        "permissions_default": {
            "asr": False,
            "vision": False,
            "cloud_processing": False,
        },
        "media_retention": {"keep_audio": False, "keep_video": False},
        "snapshot": {"max_lossless_bytes": 1024, "allow_downscale": False, "long_edge_px": 1080},
        "retry": {"max_attempts": 3, "backoff_seconds": [1.0]},
        "network": {
            "forbid_internal_targets": True,
            "local_service_allowlist": [
                "http://127.0.0.1:8000",
                "http://localhost:8000",
                "http://[::1]:8000",
            ],
        },
        "asr": {"endpoint": endpoint, "key_ref": "~/.secrets/fake-asr-key"},
        "secrets_refs": {},
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_service(
    tmp_path: Path, *, endpoint: str = "http://127.0.0.1:8000/v1/audio/transcriptions"
) -> ClipService:
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    _write_policy(root, endpoint=endpoint)
    cfg = LibraryConfig(root)
    return ClipService(cfg, embedder=None)


def _seed_bilibili_video(
    service: ClipService,
    *,
    rid: str = "01RES000000000000000000001",
    cid: str = "01CAP000000000000000000001",
    native_id: str = "BV1Gj1Zz2ELv",
    title: str = "正面击败全球药王，中国药企真支棱起来了？【差评君】",
    coverage_mode: str = "metadata_only",
    coverage_complete: int = 0,
    missing: list[str] | None = None,
    captured_at: str = "2026-12-29T04:00:00.000Z",
    docs: list[tuple[str, str, str]] | None = None,
    job_state: str = "awaiting_deep_read",
) -> str:
    miss_json = json.dumps(missing if missing is not None else ["subtitle"])
    res_dir = service.cfg.library_root / "objects" / rid
    cap_dir = res_dir / "captures" / cid
    cap_dir.mkdir(parents=True, exist_ok=True)
    manifest_mode = "platform_subtitle" if coverage_mode == "subtitle" else coverage_mode
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": f"https://www.bilibili.com/video/{native_id}",
        "resolved_page_url": f"https://www.bilibili.com/video/{native_id}",
        "canonical_identity": {
            "platform": "bilibili",
            "native_id": native_id,
            "part_id": None,
        },
        "content_type": "video",
        "access_state": "public",
        "captured_at": captured_at,
        "published_at": None,
        "provenance": {
            "adapter": "bilibili",
            "adapter_revision": None,
            "method": "api",
        },
        "coverage": {
            "mode": manifest_mode,
            "complete": bool(coverage_complete),
            "missing": missing if missing is not None else ["subtitle"],
        },
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    (res_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO resources"
            "(resource_id,platform,native_id,content_type,title,author) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "bilibili", native_id, "video", title, "差评君"),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,resolved_page_url,"
            "captured_at,access_state,adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                f"https://www.bilibili.com/video/{native_id}",
                f"https://www.bilibili.com/video/{native_id}",
                captured_at,
                "public",
                "bilibili",
                coverage_mode,
                coverage_complete,
                miss_json,
                f"objects/{rid}/captures/{cid}",
            ),
        )
        job_id = f"01JOB_{cid}"
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'capture',?,?)",
            (
                job_id,
                rid,
                cid,
                job_state,
                json.dumps({"asr": False, "vision": False, "cloud_processing": False}),
            ),
        )
        for idx, (doc_id, origin, text) in enumerate(docs or []):
            conn.execute(
                "INSERT INTO documents(doc_id,capture_id,ord,text,origin,kind) "
                "VALUES (?,?,?,?,?,'paragraph')",
                (doc_id, cid, idx, text, origin),
            )
        conn.commit()
    return job_id


def test_v7_to_v8_migration_preserves_rows_and_unique_active_index(tmp_path: Path) -> None:
    db_path = tmp_path / "catalog.sqlite"
    conn = connect(db_path)
    migrate(conn, target=7)
    conn.execute(
        "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
        "VALUES ('r1','bilibili','BV1TEST00001','video','测试视频')"
    )
    conn.execute(
        "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
        "coverage_mode,dir) VALUES ('c1','r1','https://b.example','2026-12-29T00:00:00Z','public','metadata_only','objects/r1/captures/c1')"
    )
    conn.commit()
    migrate(conn, target=8)
    assert current_version(conn) == 8
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (
        conn.execute("SELECT title FROM resources WHERE resource_id='r1'").fetchone()[0]
        == "测试视频"
    )
    conn.execute(
        "INSERT INTO action_requests(action_id,action_kind,resource_id,capture_id,caller,state) "
        "VALUES ('a1','video.transcription.request','r1','c1','agent','pending_confirmation')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO action_requests"
            "(action_id,action_kind,resource_id,capture_id,caller,state) "
            "VALUES ('a2','video.transcription.request','r1','c1','desktop','pending_confirmation')"
        )
    conn.commit()
    migrate(conn)
    assert current_version(conn) == max(MIGRATIONS) == 9
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_endpoint_classification_and_probe(tmp_path: Path) -> None:
    assert classify_asr_endpoint("http://127.0.0.1:8000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("http://localhost:9000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("http://[::1]:8000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("http://127.0.0.2:8000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("https://api.example.com/v1/audio/transcriptions") == "remote"
    assert classify_asr_endpoint("http://192.168.5.10:8000/v1/audio/transcriptions") == "remote"
    assert classify_asr_endpoint("http://localhost.evil.com/v1/audio/transcriptions") == "remote"
    assert (
        classify_asr_endpoint("http://user:pass@127.0.0.1:8000/v1/audio/transcriptions")
        == "invalid"
    )
    assert endpoint_fingerprint(
        "http://127.0.0.1:8000/v1/audio/transcriptions/"
    ) == endpoint_fingerprint("http://127.0.0.1:8000/v1/audio/transcriptions")

    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []}))
    res = probe_local_asr("http://127.0.0.1:8000/v1/audio/transcriptions", transport=transport)
    assert res["reachable"] is True
    assert res["tested_transcription"] is False

    redir = httpx.MockTransport(
        lambda req: httpx.Response(302, headers={"Location": "https://evil.example"})
    )
    blocked = probe_local_asr("http://127.0.0.1:8000/v1/audio/transcriptions", transport=redir)
    assert blocked["reachable"] is False
    assert blocked["reason"] == "redirect_blocked"

    from siftark.asr.provider import AsrError

    service = _make_service(tmp_path, endpoint="https://api.example.com/v1/audio/transcriptions")
    with pytest.raises(AsrError):
        OmlxAsrProvider(service.policy, local_only=True)


def test_resource_state_does_not_treat_ocr_or_notes_as_transcript(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(
        service,
        docs=[("d-ocr", "ocr", "画面里的文字")],
        coverage_mode="metadata_only",
    )
    with service.catalog_connection() as conn:
        state = inspect_resource_state(
            conn, service.cfg.library_root, service.policy, native_id="BV1Gj1Zz2ELv"
        )
    assert state["transcription"]["state"] == "awaiting_authorization"
    assert state["content"]["ocr"] is True
    assert state["content"]["asr"] is False
    assert state["content"]["platform_subtitle"] is False


def test_local_router_answers_without_cloud_llm_and_preserves_history(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    work = Workspace(service, agent_model=None)
    try:
        # No cloud LLM configured, yet asking about video transcription succeeds locally!
        reply = bridge.respond(
            work,
            bridge.Request(
                id=1,
                op="ask",
                args={
                    "question": "这个视频还没有转写吧？",
                    "request_id": "local-test-0001",
                    "web": False,
                    "session": None,
                    "capture": None,
                    "topic": None,
                },
            ),
        )
        assert "data" in reply, reply
        assert reply["data"]["local"] is True
        sid = reply["data"]["session_id"]

        # Read-only status question answers without mutating action_requests.
        conv = views.conversation(work, sid)
        assistant = conv["messages"][-1]
        assert "还没有转写" in assistant["text"]
        assert assistant["actions"] == []

        # Explicit affirmative request opens a pending_confirmation card,
        # and a repeated explicit request reuses the exact same card (idempotent).
        reply_req = bridge.respond(
            work,
            bridge.Request(
                id=2,
                op="ask",
                args={
                    "question": "帮我转写这条视频",
                    "request_id": "local-test-0002",
                    "web": False,
                    "session": sid,
                    "capture": None,
                    "topic": None,
                },
            ),
        )
        assert "data" in reply_req
        conv_req = views.conversation(work, sid)
        assert len(conv_req["messages"][-1]["actions"]) == 1
        card = conv_req["messages"][-1]["actions"][0]
        assert card["state"] == "pending_confirmation"
        assert card["capture_id"] == "01CAP000000000000000000001"

        reply2 = bridge.respond(
            work,
            bridge.Request(
                id=3,
                op="ask",
                args={
                    "question": "这个视频转写了吗",
                    "request_id": "local-test-0003",
                    "web": False,
                    "session": sid,
                    "capture": None,
                    "topic": None,
                },
            ),
        )
        assert "data" in reply2
        conv2 = views.conversation(work, sid)
        assert conv2["messages"][-1]["actions"][0]["action_id"] == card["action_id"]

        # Verify model_calls == 0 and tool_calls == 0.
        with service.catalog_connection() as conn:
            runs = conn.execute(
                "SELECT model_calls, tool_calls FROM agent_runs WHERE session_id=?", (sid,)
            ).fetchall()
            assert all(r["model_calls"] == 0 and r["tool_calls"] == 0 for r in runs)
    finally:
        work.close()


def test_local_router_disambiguates_multiple_videos(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(
        service,
        rid="01RES000000000000000000001",
        cid="01CAP000000000000000000001",
        native_id="BV1FIRST00001",
        title="第一条视频",
        captured_at="2026-12-29T01:00:00.000Z",
    )
    _seed_bilibili_video(
        service,
        rid="01RES000000000000000000002",
        cid="01CAP000000000000000000002",
        native_id="BV1SECND00002",
        title="第二条视频",
        captured_at="2026-12-29T02:00:00.000Z",
    )
    res = route_local_turn(
        service,
        question="这个视频还没有转写吧？",
        scope={},
        focus=None,
    )
    assert res is not None
    assert res["intent"] == "transcription_disambiguate"
    assert len(res["candidates"]) == 2
    assert res["action_cards"] == []

    # Providing focus resolves unambiguously (status stays read-only; explicit request makes card).
    res_focused = route_local_turn(
        service,
        question="这个视频还没有转写吧？",
        scope={},
        focus={
            "resource_id": "01RES000000000000000000002",
            "capture_id": "01CAP000000000000000000002",
            "source": "recent_capture",
        },
    )
    assert res_focused is not None
    assert res_focused["intent"] == "transcription_status"
    assert res_focused["resource_state"]["capture_id"] == "01CAP000000000000000000002"
    assert res_focused["action_cards"] == []

    res_focused_req = route_local_turn(
        service,
        question="帮我转写这条视频",
        scope={},
        focus={
            "resource_id": "01RES000000000000000000002",
            "capture_id": "01CAP000000000000000000002",
            "source": "recent_capture",
        },
    )
    assert res_focused_req is not None
    assert res_focused_req["action_cards"][0]["capture_id"] == "01CAP000000000000000000002"


def test_action_trust_boundary_and_capture_scoping(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES000000000000000000001",
        capture_id="01CAP000000000000000000001",
    )
    aid = req["action_id"]
    assert req["state"] == "awaiting_human_confirmation"
    assert req["executed"] is False

    # Non-human callers CANNOT confirm or reject!
    for caller in ("agent", "cli", "mcp", "desktop"):
        with pytest.raises(PermissionError):
            confirm_action(service, InteractionContext(caller=caller), action_id=aid)
        with pytest.raises(PermissionError):
            reject_action(service, InteractionContext(caller=caller), action_id=aid)

    # Mismatched capture cannot confirm!
    with pytest.raises(ValueError):
        confirm_action(
            service,
            InteractionContext(caller="desktop_human"),
            action_id=aid,
            expected_capture_id="01WRONG_CAPTURE",
        )

    # Trusted desktop human confirms once -> single queued ASR job.
    confirmed = confirm_action(
        service,
        InteractionContext(caller="desktop_human"),
        action_id=aid,
        expected_resource_id="01RES000000000000000000001",
        expected_capture_id="01CAP000000000000000000001",
    )
    assert confirmed["state"] == "queued"
    assert confirmed["execution_job_id"]

    # Double confirm fails cleanly.
    with pytest.raises(ValueError):
        confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid)

    # Cancel revokes grant & cancels job.
    cancelled = cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
    assert cancelled["state"] == "cancelled"
    with service.catalog_connection() as conn:
        g = conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid,)).fetchone()
        j = conn.execute(
            "SELECT state FROM jobs WHERE job_id=?", (confirmed["execution_job_id"],)
        ).fetchone()
        assert g["state"] == "revoked"
        assert j["state"] == "cancelled"


def test_asr_worker_preflight_abort_cleans_temp_audio(monkeypatch, tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES000000000000000000001",
        capture_id="01CAP000000000000000000001",
    )
    aid = req["action_id"]
    confirm_action(
        service,
        InteractionContext(caller="desktop_human"),
        action_id=aid,
    )

    # Simulate endpoint drift before execution -> aborted with zero audio fetch!
    bad_path = _write_policy(
        service.cfg.library_root, endpoint="https://evil.example/v1/audio/transcriptions"
    )
    service.policy = load_policy(bad_path)
    worker = AsrWorker(service)
    res = worker.run_once()
    assert res is not None and res["state"] == "cancelled"
    assert res["reason"] == "endpoint_not_local"


def test_auto_transcription_default_off_and_bounded_consent(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    cfg0 = load_transcription_settings(service)
    assert cfg0["enabled"] is False
    assert cfg0["permissions_default_asr"] is False

    # Historical video before enabling auto-transcription must NOT trigger.
    _seed_bilibili_video(
        service,
        rid="01RESOLD000000000000000001",
        cid="01CAPOLD000000000000000001",
        native_id="BV1OLD0000001",
        captured_at="2020-01-01T00:00:00.000Z",
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id="01RESOLD000000000000000001",
            capture_id="01CAPOLD000000000000000001",
            source_job_id=None,
        )
        is None
    )

    # Enable auto local transcription explicitly (still keeps permissions_default.asr == False!)
    saved = save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    assert saved["enabled"] is True
    assert saved["permissions_default_asr"] is False

    # Historical capture still skipped!
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id="01RESOLD000000000000000001",
            capture_id="01CAPOLD000000000000000001",
            source_job_id=None,
        )
        is None
    )

    # New video WITH platform subtitle skipped!
    _seed_bilibili_video(
        service,
        rid="01RESSUB000000000000000001",
        cid="01CAPSUB000000000000000001",
        native_id="BV1SUB0000001",
        coverage_mode="subtitle",
        coverage_complete=1,
        missing=[],
        captured_at="2099-01-01T00:00:00.000Z",
        docs=[("dsub", "manual_subtitle", "字幕正文")],
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id="01RESSUB000000000000000001",
            capture_id="01CAPSUB000000000000000001",
            source_job_id=None,
        )
        is None
    )

    # New video WITHOUT subtitle gets queued under auto_policy grant!
    _seed_bilibili_video(
        service,
        rid="01RESNEW000000000000000001",
        cid="01CAPNEW000000000000000001",
        native_id="BV1NEW0000001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    enqueued = maybe_enqueue_auto_transcription(
        service,
        resource_id="01RESNEW000000000000000001",
        capture_id="01CAPNEW000000000000000001",
        source_job_id=None,
    )
    assert enqueued is not None

    # Disabling immediately revokes the active auto_policy grant!
    save_transcription_settings(
        service,
        enabled=False,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        expected_revision=saved["consent_revision"],
    )
    with service.catalog_connection() as conn:
        g = conn.execute(
            "SELECT state FROM action_grants WHERE grant_id=?", (enqueued["grant_id"],)
        ).fetchone()
        assert g["state"] == "revoked"


def test_asr_worker_happy_path_cleans_temp_audio_and_registers_index(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod

    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES000000000000000000001",
        capture_id="01CAP000000000000000000001",
    )
    aid = req["action_id"]
    confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid)

    created_temp_paths: list[Path] = []

    def fake_fetch(_conn, _rid, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        audio = work_dir / "audio.m4a"
        audio.write_bytes(b"fake-m4a-bytes")
        created_temp_paths.append(audio)
        return audio

    class FakeAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-1"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(
                    TranscriptSegment(start_ms=0, end_ms=5000, text="第一段转写文字"),
                    TranscriptSegment(start_ms=5000, end_ms=10000, text="第二段转写文字"),
                ),
                raw_text="第一段转写文字 第二段转写文字",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 10.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 10.0)

    worker = AsrWorker(service, provider_factory=lambda _pol: FakeAsr())
    res = worker.run_once()
    assert res is not None and res["state"] == "completed"
    assert created_temp_paths and not created_temp_paths[0].exists()
    assert not created_temp_paths[0].parent.exists()

    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM artifacts WHERE kind='audio'").fetchone()[0] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM documents WHERE capture_id=? AND origin='asr'",
                ("01CAP000000000000000000001",),
            ).fetchone()[0]
            == 2
        )
        assert (
            conn.execute("SELECT state FROM action_requests WHERE action_id=?", (aid,)).fetchone()[
                0
            ]
            == "completed"
        )
        assert (
            conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid,)).fetchone()[0]
            == "consumed"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='index' AND capture_id=?",
                ("01CAP000000000000000000001",),
            ).fetchone()[0]
            == 1
        )


def test_asr_worker_disallows_audio_fetch_when_grant_forbids_it(
    monkeypatch, tmp_path: Path
) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES000000000000000000001",
        capture_id="01CAP000000000000000000001",
    )
    aid = req["action_id"]
    confirm_action(
        service,
        InteractionContext(caller="desktop_human"),
        action_id=aid,
    )
    with service.catalog_connection() as conn:
        conn.execute("UPDATE action_grants SET allow_audio_fetch=0 WHERE action_id=?", (aid,))
        conn.commit()

    fetch_calls: list[str] = []

    def _forbidden_temp_fetch(*_args, **_kwargs):
        fetch_calls.append("temp")
        raise AssertionError("temp_media_fetcher must not be called")

    def _forbidden_persistent_fetch(*_args, **_kwargs):
        fetch_calls.append("persistent")
        raise AssertionError("media_fetcher must not be called")

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", _forbidden_temp_fetch)
    monkeypatch.setattr(service, "_deep_media_fetcher", _forbidden_persistent_fetch)

    class _UnusedAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-1"

        def transcribe(self, *_args, **_kwargs):
            raise AssertionError("transcribe must not be called without media")

    worker = AsrWorker(service, provider_factory=lambda _pol: _UnusedAsr())
    res = worker.run_once()
    assert res is not None
    assert res["state"] == "needs_file"
    assert fetch_calls == []
    with service.catalog_connection() as conn:
        assert (
            conn.execute("SELECT state FROM action_requests WHERE action_id=?", (aid,)).fetchone()[
                0
            ]
            == "failed"
        )
        assert (
            conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid,)).fetchone()[0]
            == "revoked"
        )


def test_capability_registry_excludes_human_actions_for_agent_cli_mcp(tmp_path: Path) -> None:
    reg = build_registry()
    for caller in ("agent", "cli", "mcp"):
        ids = {spec.id for spec in reg.list(caller=caller)}
        assert "actions.confirm" not in ids
        assert "actions.reject" not in ids
        assert "video.transcription.request" in ids
    human_ids = {spec.id for spec in reg.list(caller="desktop_human")}
    assert "actions.confirm" in human_ids
    assert "actions.reject" in human_ids


@pytest.mark.anyio
async def test_b04_agent_tools_enforce_scope(tmp_path: Path) -> None:
    from siftark.agent.tools import AgentTools
    from siftark.search.scope import SearchScope

    service = _make_service(tmp_path)
    _seed_bilibili_video(
        service,
        rid="01RES_A0000000000000000001",
        cid="01CAP_A0000000000000000001",
        native_id="BV1SCOPEA001",
        title="范围内视频",
    )
    _seed_bilibili_video(
        service,
        rid="01RES_B0000000000000000002",
        cid="01CAP_B0000000000000000002",
        native_id="BV1SCOPEB002",
        title="范围外视频",
    )
    _seed_bilibili_video(
        service,
        rid="01RES_REM00000000000000003",
        cid="01CAP_REM00000000000000003",
        native_id="BV1SCOPER003",
        title="已移除视频",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO topics(topic_id, title, created_at) "
            "VALUES ('t1', '专题一', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO topic_members(topic_id, resource_id, added_at) "
            "VALUES ('t1', '01RES_A0000000000000000001', '2026-12-29T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, removed_at) "
            "VALUES ('01RES_REM00000000000000003', '2026-12-29T01:00:00Z')"
        )
        conn.commit()

        # Pinned capture scope blocks other capture/resource/native_id
        tools_cap = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(capture_id="01CAP_A0000000000000000001"),
            resource_id="01RES_A0000000000000000001",
            web_research=False,
            workdir=tmp_path / "w1",
        )
        assert (
            await tools_cap.inspect_resource_state(
                resource_id="01RES_B0000000000000000002",
                capture_id="01CAP_B0000000000000000002",
            )
        )["state"] == "outside_scope"
        assert (
            await tools_cap.propose_action(
                "video.transcription.request",
                "01RES_B0000000000000000002",
                "01CAP_B0000000000000000002",
            )
        )["state"] == "outside_scope"

        # Topic scope blocks out-of-topic & removed resources
        tools_topic = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(topic_id="t1"),
            resource_id=None,
            web_research=False,
            workdir=tmp_path / "w2",
        )
        assert (await tools_topic.inspect_resource_state(resource_id="01RES_A0000000000000000001"))[
            "resource_id"
        ] == "01RES_A0000000000000000001"
        assert (await tools_topic.inspect_resource_state(resource_id="01RES_B0000000000000000002"))[
            "state"
        ] == "outside_scope"
        assert (await tools_topic.inspect_resource_state(native_id="BV1SCOPER003"))[
            "state"
        ] == "outside_scope"


def test_b06_last_selection_skips_local_turns(tmp_path: Path) -> None:
    from siftark.agent import store as agent_store

    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    work = Workspace(service, agent_model=None)
    try:
        sel_a = {
            "name": "m-a",
            "provider": "prov-a",
            "model": "m-a",
            "recipient": "api.a.example",
        }
        with service.catalog_connection() as conn:
            rec, _ = agent_store.enqueue(
                conn,
                question="云端问题",
                scope={},
                scope_label="全部收藏",
                web_research=False,
                request_id="b06-cloud-1",
                owner="test",
                selection=sel_a,
            )
            sid = rec["session_id"]
            agent_store.finish(
                conn,
                rec["run_id"],
                state="completed",
                label="完成",
                text="来自 A 的回答",
                history_json='[{"role":"user","text":"cloud"}]',
            )
        work.agent.submit_local(
            question="这个视频还没有转写吧？",
            scope={},
            scope_label="全部收藏",
            request_id="b06-local-2",
            session_id=sid,
            reply={"text": "还没有转写。", "intent": "transcription_status"},
        )
        with service.catalog_connection() as conn:
            assert agent_store.last_selection(conn, sid)["recipient"] == "api.a.example"
            stored = agent_store.session(conn, sid)
            assert stored["history_json"] == '[{"role":"user","text":"cloud"}]'
    finally:
        work.close()


def test_b07_local_router_phrases_chain_and_followup_ordinal(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _seed_bilibili_video(
        service,
        rid="01RES_B07_0000000000000001",
        cid="01CAP_B07_0000000000000001",
        native_id="BV1B07FIRST1",
        title="第一条候选",
        captured_at="2026-12-29T01:00:00.000Z",
    )
    _seed_bilibili_video(
        service,
        rid="01RES_B07_0000000000000002",
        cid="01CAP_B07_0000000000000002",
        native_id="BV1B07SECND2",
        title="第二条候选",
        captured_at="2026-12-29T02:00:00.000Z",
    )

    class _FailCloudModel:
        def __call__(self, *_args, **_kwargs):
            raise AssertionError("cloud model must not be called for local router turns")

    work = Workspace(service, agent_model=_FailCloudModel())
    try:
        sid = None
        for idx, q in enumerate(
            [
                "纸燕支持哪些功能",
                "请把这条视频转成文字",
                "第二个",
                "BV1B07FIRST1 这条视频的 ASR 进度怎么样",
                "帮我转写这条视频 BV1B07FIRST1，转写后总结一下内容",
            ],
            start=1,
        ):
            reply = bridge.respond(
                work,
                bridge.Request(
                    id=idx,
                    op="ask",
                    args={
                        "question": q,
                        "request_id": f"b07-req-{idx:04d}",
                        "web": False,
                        "session": sid if q == "第二个" else None,
                        "capture": None,
                        "topic": None,
                    },
                ),
            )
            assert "data" in reply, (q, reply)
            assert reply["data"]["local"] is True, q
            if q == "请把这条视频转成文字":
                sid = reply["data"]["session_id"]
                conv = views.conversation(work, sid)
                assert len(conv["messages"][-1]["candidates"]) == 2
            elif q == "第二个":
                conv = views.conversation(work, sid)
                # Newest video first -> candidate 2 is BV1B07FIRST1
                assert len(conv["messages"][-1]["actions"]) == 1
                assert (
                    conv["messages"][-1]["actions"][0]["resource_id"]
                    == "01RES_B07_0000000000000001"
                )
            elif "转写后总结" in q:
                conv = views.conversation(work, reply["data"]["session_id"])
                assert "单独确认" in conv["messages"][-1]["text"]
    finally:
        work.close()


def test_b08_cancel_during_last_segment_publishes_nothing(monkeypatch, tmp_path: Path) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod

    service = _make_service(tmp_path)
    _seed_bilibili_video(service)
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES000000000000000000001",
        capture_id="01CAP000000000000000000001",
    )
    aid = req["action_id"]
    confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid)

    def fake_fetch(_conn, _rid, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        audio = work_dir / "audio.m4a"
        audio.write_bytes(b"fake-m4a-cancel")
        return audio

    class _CancelMidFlightAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-cancel"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            del audio_path, language, timeout_s
            cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="不应落库的文字"),),
                raw_text="不应落库的文字",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)

    res = AsrWorker(service, provider_factory=lambda _p: _CancelMidFlightAsr()).run_once()
    assert res is not None and res["state"] == "cancelled"
    asr_cache_dir = service.cfg.library_root / "cache" / "asr"
    assert not asr_cache_dir.exists() or list(asr_cache_dir.rglob("*.json")) == []
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents WHERE origin='asr'").fetchone()[0] == 0
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM artifacts WHERE kind IN "
                "('transcript_raw','transcript_readable')"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT state FROM action_requests WHERE action_id=?", (aid,)).fetchone()[
                0
            ]
            == "cancelled"
        )
        assert (
            conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid,)).fetchone()[0]
            == "revoked"
        )


def test_b09_recovery_dead_pid_orphan_and_partial_safety(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    # Case (a): unexpired lease with dead PID + pre-existing partial transcript -> failed!
    _seed_bilibili_video(
        service,
        rid="01RES_B09A0000000000000001",
        cid="01CAP_B09A0000000000000001",
        native_id="BV1B09A00001",
        docs=[("d-old", "asr", "上次部分成果")],
    )
    req_a = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES_B09A0000000000000001",
        capture_id="01CAP_B09A0000000000000001",
    )
    aid_a = req_a["action_id"]
    conf_a = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid_a)
    job_a = conf_a["execution_job_id"]
    orphan_dir = (
        service.cfg.library_root
        / "cache"
        / "media"
        / "01RES_B09A0000000000000001"
        / f"tmp-asr-{job_a}"
    )
    orphan_dir.mkdir(parents=True, exist_ok=True)
    (orphan_dir / "temp.m4a").write_bytes(b"tmp")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES ('art-old','01CAP_B09A0000000000000001','transcript_raw',"
            "'captures/01CAP_B09A0000000000000001/old.json','application/json',10,'0')",
        )
        conn.execute(
            "UPDATE jobs SET state='processing', owner='999999:asr:dead', "
            "lease_expires_at='2099-01-01T00:00:00.000Z' WHERE job_id=?",
            (job_a,),
        )
        conn.execute("UPDATE action_requests SET state='running' WHERE action_id=?", (aid_a,))
        conn.commit()

    # Case (b): job already completed with missing span, action stuck running -> partial + consumed
    _seed_bilibili_video(
        service,
        rid="01RES_B09B0000000000000002",
        cid="01CAP_B09B0000000000000002",
        native_id="BV1B09B00002",
        missing=["asr_missing_span:10-20"],
    )
    req_b = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES_B09B0000000000000002",
        capture_id="01CAP_B09B0000000000000002",
    )
    aid_b = req_b["action_id"]
    conf_b = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid_b)
    job_b = conf_b["execution_job_id"]
    with service.catalog_connection() as conn:
        conn.execute("UPDATE jobs SET state='completed' WHERE job_id=?", (job_b,))
        conn.execute("UPDATE action_requests SET state='running' WHERE action_id=?", (aid_b,))
        conn.commit()

    recovered = AsrWorker(service).recover_interrupted()
    assert recovered == 2
    assert not orphan_dir.exists()
    with service.catalog_connection() as conn:
        assert (
            conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid_a,)
            ).fetchone()[0]
            == "failed"
        )
        assert (
            conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid_a,)).fetchone()[
                0
            ]
            == "revoked"
        )
        assert (
            conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid_b,)
            ).fetchone()[0]
            == "partial"
        )
        assert (
            conn.execute("SELECT state FROM action_grants WHERE action_id=?", (aid_b,)).fetchone()[
                0
            ]
            == "consumed"
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='index' AND capture_id=?",
                ("01CAP_B09B0000000000000002",),
            ).fetchone()[0]
            == 1
        )


def test_s01_s03_s06_s07_s08_auto_capture_and_settings(monkeypatch, tmp_path: Path) -> None:
    from siftark.application import intake

    service = _make_service(tmp_path)
    _seed_bilibili_video(
        service,
        rid="01RES_S01_0000000000000001",
        cid="01CAP_S01_0000000000000001",
        native_id="BV1S01AUTO01",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    meta_dir = service.cfg.library_root / "cache" / "media-meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "01CAP_S01_0000000000000001.json").write_text(
        json.dumps({"duration_s": 180.0}), encoding="utf-8"
    )
    monkeypatch.setattr(
        intake,
        "capture_payload",
        lambda _s, _in: (
            200,
            {
                "job_id": "01JOB_01CAP_S01_0000000000000001",
                "resource_id": "01RES_S01_0000000000000001",
                "capture_id": "01CAP_S01_0000000000000001",
                "state": "awaiting_deep_read",
                "duplicate": False,
            },
        ),
    )

    work = Workspace(service, agent_model=None)
    try:
        # Default OFF -> zero auto ASR queued
        r1 = bridge.respond(
            work,
            bridge.Request(
                id=1,
                op="capture",
                args={
                    "url": "https://www.bilibili.com/video/BV1S01AUTO01",
                    "note": "",
                    "intent": "page",
                    "file": None,
                },
            ),
        )
        assert "data" in r1, r1
        with service.catalog_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='asr'").fetchone()[0] == 0

        # Enable with 2-minute cap -> 180s video skipped!
        saved = save_transcription_settings(
            service,
            enabled=True,
            platforms=["bilibili"],
            allow_audio_fetch=True,
            include_imports=False,
            keep_audio=False,
            max_duration_minutes=2,
            expected_revision=0,
        )
        r2 = bridge.respond(
            work,
            bridge.Request(
                id=2,
                op="capture",
                args={
                    "url": "https://www.bilibili.com/video/BV1S01AUTO01",
                    "note": "",
                    "intent": "page",
                    "file": None,
                },
            ),
        )
        assert "data" in r2, r2
        with service.catalog_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='asr'").fetchone()[0] == 0

        # Raise cap to 10 min -> queued!
        saved2 = save_transcription_settings(
            service,
            enabled=True,
            platforms=["bilibili"],
            allow_audio_fetch=True,
            include_imports=False,
            keep_audio=True,
            max_duration_minutes=10,
            expected_revision=saved["consent_revision"],
        )
        r3 = bridge.respond(
            work,
            bridge.Request(
                id=3,
                op="capture",
                args={
                    "url": "https://www.bilibili.com/video/BV1S01AUTO01",
                    "note": "",
                    "intent": "page",
                    "file": None,
                },
            ),
        )
        assert "data" in r3, r3
        with service.catalog_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='asr'").fetchone()[0] == 1

        # S06: tightening duration or turning off keep_audio revokes auto grant
        save_transcription_settings(
            service,
            enabled=True,
            platforms=["bilibili"],
            allow_audio_fetch=True,
            include_imports=False,
            keep_audio=False,
            max_duration_minutes=5,
            expected_revision=saved2["consent_revision"],
        )
        with service.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT state FROM action_grants WHERE grant_type='auto_policy'"
                ).fetchone()[0]
                == "revoked"
            )
    finally:
        work.close()

    # S07: idempotency key reused for different target/params must raise ValueError
    _seed_bilibili_video(
        service,
        rid="01RES_S07_0000000000000002",
        cid="01CAP_S07_0000000000000002",
        native_id="BV1S07OTHER2",
    )
    request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id="01RES_S01_0000000000000001",
        capture_id="01CAP_S01_0000000000000001",
        idempotency_key="shared-idem-key",
    )
    with pytest.raises(ValueError):
        request_transcription_action(
            service,
            InteractionContext(caller="agent"),
            resource_id="01RES_S07_0000000000000002",
            capture_id="01CAP_S07_0000000000000002",
            idempotency_key="shared-idem-key",
        )

    # S08: soft-removed video excluded from resolve candidates
    from siftark.application.capabilities.resources import resolve_resource

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, removed_at) "
            "VALUES ('01RES_S07_0000000000000002', '2026-12-29T00:00:00Z')"
        )
        conn.commit()
        resolved = resolve_resource(
            conn, InteractionContext(caller="agent"), query="这个视频", video_only=True
        )
        assert resolved["status"] == "resolved"
        assert resolved["match"]["resource_id"] == "01RES_S01_0000000000000001"


def test_r2_b02_duplicate_and_import_capture_skip_auto_asr(monkeypatch, tmp_path: Path) -> None:
    from siftark.application import intake

    service = _make_service(tmp_path)
    rid = "01RES_R2B02_00000000000001"
    cid = "01CAP_R2B02_00000000000001"
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R2B020001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE captures SET adapter='local_import', adapter_revision='manual' "
            "WHERE capture_id=?",
            (cid,),
        )
        conn.commit()
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id=rid,
            capture_id=cid,
            source_job_id=f"01JOB_{cid}",
            is_import=False,
            duration_seconds=30.0,
        )
        is None
    )

    monkeypatch.setattr(
        intake,
        "capture_payload",
        lambda _s, _in: (
            200,
            {
                "job_id": f"01JOB_{cid}",
                "resource_id": rid,
                "capture_id": cid,
                "state": "awaiting_deep_read",
                "duplicate": True,
            },
        ),
    )
    work = Workspace(service, agent_model=None)
    try:
        r = bridge.respond(
            work,
            bridge.Request(
                id=10,
                op="capture",
                args={
                    "url": "https://www.bilibili.com/video/BV1R2B020001",
                    "note": "",
                    "intent": "page",
                    "file": None,
                },
            ),
        )
        assert "data" in r
    finally:
        work.close()
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='asr'").fetchone()[0] == 0


def test_r2_b04_and_s01_scope_isolation_and_subtitle_phrase(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    rid_in = "01RES_R2B04_IN000000000001"
    cid_in = "01CAP_R2B04_IN000000000001"
    rid_out = "01RES_R2B04_OUT00000000002"
    cid_out = "01CAP_R2B04_OUT00000000002"
    _seed_bilibili_video(service, rid=rid_in, cid=cid_in, native_id="BV1R2IN00001", title="专题内")
    _seed_bilibili_video(
        service, rid=rid_out, cid=cid_out, native_id="BV1R2OUT0002", title="专题外"
    )
    with service.catalog_connection() as conn:
        conn.execute("INSERT INTO topics(topic_id, title) VALUES ('t1', '医学专题')")
        conn.execute("INSERT INTO topic_members(topic_id, resource_id) VALUES ('t1', ?)", (rid_in,))
        conn.commit()
    request_transcription_action(
        service, InteractionContext(caller="agent"), resource_id=rid_out, capture_id=cid_out
    )

    # Explicit out-of-topic BV must be rejected as outside_scope (0 actions).
    res_out = route_local_turn(
        service,
        question="BV1R2OUT0002 转写了吗",
        scope={"topic": "t1"},
        focus={"resource_id": rid_out, "capture_id": cid_out, "source": "last_focus"},
    )
    assert res_out is not None
    assert res_out["intent"] == "outside_scope"
    assert res_out["action_cards"] == []

    # Out-of-topic last_focus is ignored; resolves to topic member, incl. S01 phrase "没字幕吗".
    res_in = route_local_turn(
        service,
        question="这条视频没字幕吗",
        scope={"topic": "t1"},
        focus={"resource_id": rid_out, "capture_id": cid_out, "source": "last_focus"},
    )
    assert res_in is not None
    assert res_in["intent"] == "transcription_status"
    assert res_in["resource_state"]["resource_id"] == rid_in
    assert res_in["action_cards"] == []

    res_in_req = route_local_turn(
        service,
        question="帮我转写这条视频",
        scope={"topic": "t1"},
        focus={"resource_id": rid_out, "capture_id": cid_out, "source": "last_focus"},
    )
    assert res_in_req is not None
    assert res_in_req["action_cards"][0]["resource_id"] == rid_in

    # List queries respect topic scope.
    list_un = route_local_turn(service, question="还有哪些视频没转写", scope={"topic": "t1"})
    assert list_un is not None and "专题外" not in list_un["text"]
    assert "专题内" in list_un["text"]
    list_pend = route_local_turn(service, question="有哪些待确认操作", scope={"topic": "t1"})
    assert list_pend is not None and "BV1R2OUT0002" not in list_pend["text"]
    assert all(c["resource_id"] != rid_out for c in list_pend["action_cards"])


def test_r2_b05_b06_cancel_during_commit_guard_and_orphan_sweep(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R2B050001")
    manifest_path = service.cfg.library_root / "objects" / rid / "manifest.json"
    orig_manifest = manifest_path.read_bytes()

    req = request_transcription_action(
        service, InteractionContext(caller="agent"), resource_id=rid, capture_id=cid
    )
    aid = req["action_id"]
    conf = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
    job_id = conf["execution_job_id"]

    # Simulate cancel landing right before commit_guard runs (after transcribe finishes).
    real_deep_read = service.deep_read

    def wrapped_deep_read(*args, **kwargs):
        orig_guard = kwargs["commit_guard"]

        def cancelling_guard(tx_conn):
            tx_conn.execute(
                "UPDATE action_requests SET state='cancelled' WHERE action_id=?", (aid,)
            )
            tx_conn.execute("UPDATE action_grants SET state='revoked' WHERE action_id=?", (aid,))
            tx_conn.execute("UPDATE jobs SET state='cancelled' WHERE job_id=?", (job_id,))
            return orig_guard(tx_conn)

        kwargs["commit_guard"] = cancelling_guard
        return real_deep_read(*args, **kwargs)

    monkeypatch.setattr(service, "deep_read", wrapped_deep_read)
    monkeypatch.setattr(
        _TEST_MEDIA_HOOKS,
        "fetch_temporary_audio",
        lambda _c, _r, *, library_root, policy, work_dir, runner=None: (
            (
                work_dir.mkdir(parents=True, exist_ok=True),
                (work_dir / "audio.m4a").write_bytes(b"fake"),
            )
            and (work_dir / "audio.m4a")
        ),
    )
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)

    class _FakeOkAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-r2b05"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="不可落盘"),),
                raw_text="不可落盘",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    res = AsrWorker(service, provider_factory=lambda _p: _FakeOkAsr()).run_once()
    assert res is not None and res["state"] == "cancelled"
    assert manifest_path.read_bytes() == orig_manifest
    cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
    assert list(cap_dir.glob("transcript-*")) == []
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents WHERE origin='asr'").fetchone()[0] == 0
        assert (
            conn.execute("SELECT state FROM action_requests WHERE action_id=?", (aid,)).fetchone()[
                0
            ]
            == "cancelled"
        )

    # cancel_action must reject cancelling an already completed job.
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(service, rid=rid2, cid=cid2, native_id="BV1R2B050002")
    req2 = request_transcription_action(
        service, InteractionContext(caller="agent"), resource_id=rid2, capture_id=cid2
    )
    aid2 = req2["action_id"]
    conf2 = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid2)
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='completed' WHERE job_id=?", (conf2["execution_job_id"],)
        )
        conn.commit()
    with pytest.raises(ValueError, match="已保存完成"):
        cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid2)

    # R2-B06: orphan tmp-asr-<cancelled_job_id> & unreferenced temp wav removed; registered kept.
    orphan_tmp = service.cfg.library_root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
    orphan_tmp.mkdir(parents=True, exist_ok=True)
    (orphan_tmp / f"audio-{cid}.wav").write_bytes(b"stale-wav")
    orphan_wav = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid}.wav"
    orphan_wav.write_bytes(b"unreferenced-wav")
    kept_asset = service.cfg.library_root / "objects" / rid / "captures" / cid / "kept.wav"
    kept_asset.write_bytes(b"registered-wav")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES ('art-keep',?,'audio',?,'audio/wav',14,'0')",
            (cid, f"objects/{rid}/captures/{cid}/kept.wav"),
        )
        conn.commit()
    AsrWorker(service).recover_interrupted()
    assert not orphan_tmp.exists()
    assert not orphan_wav.exists()
    assert kept_asset.is_file()


def test_r2_b05_keep_audio_post_commit_cancel_rejected(monkeypatch, tmp_path: Path) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R2B05KEEP")
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id=rid,
        capture_id=cid,
        keep_audio=True,
    )
    aid = req["action_id"]
    confirm_action(
        service, InteractionContext(caller="desktop_human"), action_id=aid, keep_audio=True
    )

    def fake_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        out = work_dir / f"audio-{cid}.m4a"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-keep-audio")
        return out

    cancel_blocked = False
    real_settle = dr_mod.settle_media_retention

    def intercept_settle(*args, **kwargs):
        nonlocal cancel_blocked
        with pytest.raises(ValueError, match="已保存完成"):
            cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
        cancel_blocked = True
        return real_settle(*args, **kwargs)

    class _FakeKeepAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-keep"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="已提交转写"),),
                raw_text="已提交转写",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(dr_mod, "settle_media_retention", intercept_settle)

    res = AsrWorker(service, provider_factory=lambda _p: _FakeKeepAsr()).run_once()
    assert cancel_blocked is True
    assert res is not None and res["state"] == "completed"
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM documents WHERE origin='asr'").fetchone()[0] == 1
        assert (
            conn.execute("SELECT state FROM action_requests WHERE action_id=?", (aid,)).fetchone()[
                0
            ]
            == "completed"
        )


def test_r2_b07_worker_aborts_stale_auto_grant_when_policy_tightened(
    monkeypatch, tmp_path: Path
) -> None:
    service = _make_service(tmp_path)
    rid = "01RES_R2B07_00000000000001"
    cid = "01CAP_R2B07_00000000000001"
    _seed_bilibili_video(
        service, rid=rid, cid=cid, native_id="BV1R2B070001", captured_at="2099-01-01T00:00:00.000Z"
    )
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=True,
        max_duration_minutes=30,
        expected_revision=0,
    )
    queued = maybe_enqueue_auto_transcription(
        service,
        resource_id=rid,
        capture_id=cid,
        source_job_id=f"01JOB_{cid}",
        is_import=False,
        duration_seconds=30.0,
    )
    assert queued is not None

    # Tighten policy on disk directly without refreshing service.policy in memory (R2-B07).
    policy_path = service.cfg.library_root / "policy" / "policy.json"
    raw = json.loads(policy_path.read_text(encoding="utf-8"))
    raw["auto_transcription"]["keep_audio"] = False
    policy_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    res = AsrWorker(service).run_once()
    assert res is not None and res["state"] == "cancelled"
    assert res["reason"] == "auto_policy_changed"


def test_r2_b08_capture_scoped_audio_fetch_and_retention(monkeypatch, tmp_path: Path) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import MediaChoice, settle_media_retention

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid_a, native_id="BV1R2B080001")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R2B080001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
            parents=True, exist_ok=True
        )
        conn.commit()

    calls: list[str] = []

    def _fake_ensure_audio(
        conn, resource_id: str, *, library_root: Path, policy, capture_id=None, runner=None
    ) -> Path:
        del policy, runner
        assert capture_id is not None
        calls.append(capture_id)
        rel = f"cache/media/{resource_id}/{capture_id}/audio-{capture_id}.m4a"
        out = library_root / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = f"audio-{capture_id}".encode()
        out.write_bytes(payload)
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,'audio',?,'audio/mp4',?,?)",
            (new_ulid(), capture_id, rel, len(payload), hashlib.sha256(payload).hexdigest()),
        )
        conn.commit()
        return out

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "ensure_persistent_audio", _fake_ensure_audio)
    with service.catalog_connection() as conn:
        path_a = service._deep_media_fetcher(conn, rid, capture_id=cid_a)
        path_b = service._deep_media_fetcher(conn, rid, capture_id=cid_b)
        assert path_a is not None and path_b is not None and path_a != path_b
        assert calls == [cid_a, cid_b]
        settle_media_retention(
            conn,
            library_root=service.cfg.library_root,
            resource_id=rid,
            capture_id=cid_b,
            media_path=path_b,
            media_kind="audio",
            extracted_wav=None,
            choice=MediaChoice(keep_audio=True, keep_video=False),
        )
        rows_a = conn.execute("SELECT path FROM artifacts WHERE capture_id=?", (cid_a,)).fetchall()
        rows_b = conn.execute("SELECT path FROM artifacts WHERE capture_id=?", (cid_b,)).fetchall()
        assert len(rows_a) == 1
        assert len(rows_b) == 1


def test_r2_b08_shared_cache_file_not_unlinked_while_older_capture_references_it(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import MediaChoice, settle_media_retention

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid_a, native_id="BV1R2SHARED1")
    shared_dir = service.cfg.library_root / "cache" / "media" / rid
    shared_dir.mkdir(parents=True, exist_ok=True)
    shared_file = shared_dir / "shared.mp4"
    payload = b"shared-video-bytes-r2b08"
    shared_file.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    rel = f"cache/media/{rid}/shared.mp4"
    (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
        parents=True, exist_ok=True
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R2SHARED1",
                "2099-01-01T00:00:00.000Z",
                "public",
                "local_import",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        for art_id, cid in (("art-shared-a", cid_a), ("art-shared-b", cid_b)):
            conn.execute(
                "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
                "VALUES (?,?,'video',?,'video/mp4',?,?)",
                (art_id, cid, rel, len(payload), sha),
            )
        conn.commit()
        settle_media_retention(
            conn,
            library_root=service.cfg.library_root,
            resource_id=rid,
            capture_id=cid_b,
            media_path=shared_file,
            media_kind="video",
            extracted_wav=None,
            choice=MediaChoice(keep_audio=False, keep_video=True),
        )
        row_a = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=?", (cid_a,)
        ).fetchone()
        assert row_a is not None and row_a["path"] == rel
        assert shared_file.is_file()
        assert hashlib.sha256(shared_file.read_bytes()).hexdigest() == sha


def test_r2_b05_b06_segment_preflight_keep_audio_cancel_and_job_owned_segments(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R2B06SEG1")
    req = request_transcription_action(
        service,
        InteractionContext(caller="agent"),
        resource_id=rid,
        capture_id=cid,
        keep_audio=True,
    )
    aid = req["action_id"]
    conf = confirm_action(
        service, InteractionContext(caller="desktop_human"), action_id=aid, keep_audio=True
    )
    job_id = conf["execution_job_id"]

    # Case 1: Cancel during temp download with keep_audio=True -> 0 artifacts & no temp dir left.
    def cancelling_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        out = work_dir / "audio.m4a"
        out.write_bytes(b"cancel-during-dl")
        cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
        return out

    class _DummyAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-dummy"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            raise AssertionError("should not transcribe after cancel during download")

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", cancelling_fetch)
    res1 = AsrWorker(service, provider_factory=lambda _p: _DummyAsr()).run_once()
    assert res1 is not None and res1["state"] == "cancelled"
    assert not (service.cfg.library_root / "cache" / "media" / rid / f"tmp-asr-{job_id}").exists()
    with service.catalog_connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM artifacts WHERE capture_id=?", (cid,)).fetchone()[0]
            == 0
        )

    # Case 2: Cancel during extract_segment -> seg dir inside tmp-asr-<jid> & 0 transcribe calls.
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(service, rid=rid2, cid=cid2, native_id="BV1R2B06SEG2")
    req2 = request_transcription_action(
        service, InteractionContext(caller="agent"), resource_id=rid2, capture_id=cid2
    )
    aid2 = req2["action_id"]
    conf2 = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid2)
    job2 = conf2["execution_job_id"]
    seg_paths_seen: list[Path] = []
    transcribe_calls = 0

    def ok_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        out = work_dir / "audio.m4a"
        out.write_bytes(b"ok-m4a")
        return out

    def cancelling_extract(_src, _s, _e, dst: Path) -> None:
        seg_paths_seen.append(dst)
        dst.write_bytes(b"seg-wav")
        cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid2)

    class _CountingAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-count"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            nonlocal transcribe_calls
            del audio_path, language, timeout_s
            transcribe_calls += 1
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="不应调用"),),
                raw_text="不应调用",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", ok_fetch)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(lf_mod, "extract_segment", cancelling_extract)
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)

    res2 = AsrWorker(service, provider_factory=lambda _p: _CountingAsr()).run_once()
    assert res2 is not None and res2["state"] == "cancelled"
    assert transcribe_calls == 0
    assert seg_paths_seen
    expected_seg_root = (
        service.cfg.library_root / "cache" / "media" / rid2 / f"tmp-asr-{job2}" / "segments"
    )
    assert seg_paths_seen[0].parent == expected_seg_root
    assert not expected_seg_root.parent.exists()


@pytest.mark.anyio
async def test_r3_b01_agent_inspect_resource_state_omits_signed_url(tmp_path: Path) -> None:
    from siftark.agent.tools import AgentTools
    from siftark.search.scope import SearchScope

    service = _make_service(tmp_path)
    rid = "01RES_R3B01_00000000000001"
    cid = "01CAP_R3B01_00000000000001"
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R3B010001")
    secret_url = "https://cdn.example.com/v.mp4?signature=SECRET_SIG_999&token=TOP_SECRET"
    with service.catalog_connection() as conn:
        conn.execute("UPDATE captures SET submitted_url=? WHERE capture_id=?", (secret_url, cid))
        conn.commit()
        tools = AgentTools(
            conn,
            policy=service.policy,
            library_root=service.cfg.library_root,
            scope=SearchScope(),
            resource_id=rid,
            web_research=False,
            workdir=tmp_path,
        )
        out = await tools.inspect_resource_state(resource_id=rid, capture_id=cid)
    serialized = json.dumps(out, ensure_ascii=False)
    assert "submitted_url" not in out
    assert "SECRET_SIG_999" not in serialized
    assert "signature=" not in serialized
    assert "TOP_SECRET" not in serialized


def test_r4_b01_vision_refetch_never_fetches_other_capture_video(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.jobs import new_ulid
    from siftark.service import approvals as approvals_mod

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid_a, native_id="BV1R4B010001")
    vid_a = service.cfg.library_root / "cache" / "media" / rid / f"video-{cid_a}.mp4"
    vid_a.parent.mkdir(parents=True, exist_ok=True)
    vid_a.write_bytes(b"video-from-capture-a")
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid_a,
                "video_cache",
                f"cache/media/{rid}/video-{cid_a}.mp4",
                "video/mp4",
                20,
                "0",
            ),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R4B010001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
            parents=True, exist_ok=True
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'vision','queued',?)",
            (
                new_ulid(),
                rid,
                cid_b,
                json.dumps({"asr": False, "vision": True, "cloud_processing": True}),
            ),
        )
        req = approvals_mod.create_request(
            conn, rid, ["vision", "cloud_processing"], requested_by="cli", capture_id=cid_b
        )
        approvals_mod.decide(conn, req.request_id, "approved", decided_by="cli")
        conn.commit()

    seen_capture_ids: list[str | None] = []
    ocr_calls = 0

    def _missing_vision_media(_conn, _rid, *, library_root, policy, capture_id=None):
        del library_root, policy
        seen_capture_ids.append(capture_id)
        return None

    class _CountingVision:
        model_id = "fake-vision"

        def ocr(self, *args, **kwargs):
            nonlocal ocr_calls
            del args, kwargs
            ocr_calls += 1
            return "SHOULD-NOT-RUN"

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "ensure_vision_media", _missing_vision_media)
    res = service.vision_sample(rid, capture_id=cid_b, provider=_CountingVision())
    assert res.state == "needs_file"
    assert ocr_calls == 0
    assert seen_capture_ids == [cid_b]


def test_r4_b02_inherited_v7_snapshot_denied_on_multi_capture_resource(tmp_path: Path) -> None:
    from siftark.jobs import new_ulid
    from siftark.policy import PermissionDenied
    from siftark.service import approvals as approvals_mod

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid_a, native_id="BV1R4B020001")
    with service.catalog_connection() as conn:
        req = approvals_mod.create_request(
            conn, rid, ["asr", "vision"], requested_by="cli", capture_id=cid_a
        )
        approvals_mod.decide(conn, req.request_id, "approved", decided_by="cli")
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R4B020001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
            parents=True, exist_ok=True
        )
        inherited = json.dumps({"asr": True, "vision": True, "cloud_processing": True})
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'capture','awaiting_deep_read',?)",
            (new_ulid(), rid, cid_b, inherited),
        )
        conn.commit()

    asr_calls = 0
    ocr_calls = 0

    class _FakeAsr:
        provider_name = "fake_local"
        model_id = "fake-asr"

        def transcribe(self, *args, **kwargs):
            nonlocal asr_calls
            del args, kwargs
            asr_calls += 1
            raise AssertionError("ASR must not be called")

    class _FakeVision:
        model_id = "fake-vision"

        def ocr(self, *args, **kwargs):
            nonlocal ocr_calls
            del args, kwargs
            ocr_calls += 1
            raise AssertionError("OCR must not be called")

    with pytest.raises(PermissionDenied):
        service.deep_read(rid, capture_id=cid_b, provider=_FakeAsr())
    with pytest.raises(PermissionDenied):
        service.vision_sample(rid, capture_id=cid_b, provider=_FakeVision())
    assert asr_calls == 0
    assert ocr_calls == 0
    with service.catalog_connection() as conn:
        row = conn.execute(
            "SELECT status, capture_id FROM approval_requests WHERE request_id=?",
            (req.request_id,),
        ).fetchone()
        assert row["status"] == "approved" and row["capture_id"] == cid_a


def test_r4_b03_keep_audio_cancel_and_restart_sweep_leave_no_wav(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import _sweep_orphan_asr_media

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R4B030001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    mp4 = service.cfg.library_root / "cache" / "media" / rid / f"src-{cid}.mp4"
    mp4.parent.mkdir(parents=True, exist_ok=True)
    mp4.write_bytes(b"fake-mp4")
    import hashlib as _hl

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid,
                "video_cache",
                f"cache/media/{rid}/src-{cid}.mp4",
                "video/mp4",
                8,
                _hl.sha256(b"fake-mp4").hexdigest(),
            ),
        )
        conn.commit()
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=True,
        keep_audio=True,
        max_duration_minutes=30,
        expected_revision=0,
    )
    queued = maybe_enqueue_auto_transcription(
        service,
        resource_id=rid,
        capture_id=cid,
        source_job_id=f"01JOB_{cid}",
        is_import=True,
        duration_seconds=5.0,
    )
    assert queued is not None
    aid = queued["action_id"]

    def cancelling_extract(_src, _s, _e, dst: Path):
        dst.write_bytes(b"wav-bytes")
        cancel_action(service, InteractionContext(caller="desktop_human"), action_id=aid)

    class _DummyAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-b03"

        def transcribe(self, *args, **kwargs):
            del args, kwargs
            raise AssertionError("ASR must not run after cancellation")

    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(dr_mod, "extract_segment", cancelling_extract)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)

    res = AsrWorker(service, provider_factory=lambda _p: _DummyAsr()).run_once()
    assert res is not None and res["state"] == "cancelled"
    assert list((service.cfg.library_root / "cache" / "media" / rid).glob("*.wav")) == []
    assert list((service.cfg.library_root / "cache" / "media" / rid).rglob("*.wav")) == []

    # Restart sweep removes unregistered orphan WAV even when dead job had keep_audio=True.
    orphan = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid}.wav"
    orphan.write_bytes(b"orphan-wav")
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET permissions=? WHERE kind='asr' AND capture_id=?",
            (
                json.dumps(
                    {
                        "asr": True,
                        "vision": False,
                        "cloud_processing": False,
                        "keep_media": {"keep_audio": True, "keep_video": False},
                    }
                ),
                cid,
            ),
        )
        conn.commit()
        _sweep_orphan_asr_media(conn, service.cfg.library_root)
    assert not orphan.exists()


def test_r4_b04_live_duration_tighten_and_missing_policy_abort(monkeypatch, tmp_path: Path) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid1 = new_ulid()
    cid1 = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid1,
        cid=cid1,
        native_id="BV1R4B040001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id=rid1,
            capture_id=cid1,
            source_job_id=f"01JOB_{cid1}",
            is_import=False,
            duration_seconds=60.0,
        )
        is not None
    )

    policy_path = service.cfg.policy_path
    asr_calls = 0

    def fake_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        raw = json.loads(policy_path.read_text(encoding="utf-8"))
        raw["auto_transcription"]["max_duration_minutes"] = 15
        policy_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        out = work_dir / f"audio-{cid1}.m4a"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-audio-20m")
        return out

    class _CountingAsr:
        provider_name = "fake_local"
        model_id = "fake-asr"

        def transcribe(self, *args, **kwargs):
            nonlocal asr_calls
            del args, kwargs
            asr_calls += 1
            raise AssertionError("ASR must not run")

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 1200.0)
    res1 = AsrWorker(service, provider_factory=lambda _p: _CountingAsr()).run_once()
    assert res1 is not None and res1["state"] == "cancelled"
    assert res1["error_category"] == "duration_exceeded"
    assert asr_calls == 0

    # Part (b): missing policy.json aborts fail-closed instead of keeping in-memory grant.
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid2,
        cid=cid2,
        native_id="BV1R4B040002",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id=rid2,
            capture_id=cid2,
            source_job_id=f"01JOB_{cid2}",
            is_import=False,
            duration_seconds=60.0,
        )
        is not None
    )
    policy_path.unlink()
    res2 = AsrWorker(service, provider_factory=lambda _p: _CountingAsr()).run_once()
    assert res2 is not None and res2["state"] == "cancelled"
    assert res2["reason"] == "policy_missing"
    assert asr_calls == 0


def test_r4_b06_transcription_settings_rejects_stale_policy_overwrite(tmp_path: Path) -> None:
    from siftark.application.settings import StaleSettings, edit_policy

    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    _write_policy(root)
    service_a = ClipService(LibraryConfig(root), embedder=None)
    service_b = ClipService(LibraryConfig(root), embedder=None)
    with edit_policy(service_b) as doc:
        doc["permissions_default"]["cloud_processing"] = False

    # Seed service_a with stale cloud_processing=True so it conflicts with disk state.
    raw_disk = json.loads(service_a.cfg.policy_path.read_text(encoding="utf-8"))
    raw_disk["permissions_default"]["cloud_processing"] = True
    service_a.policy = load_policy(service_a.cfg.policy_path)
    from dataclasses import replace

    service_a.policy = replace(
        service_a.policy,
        permissions_default=replace(service_a.policy.permissions_default, cloud_processing=True),
    )

    with pytest.raises(StaleSettings):
        save_transcription_settings(
            service_a,
            enabled=True,
            platforms=["bilibili"],
            allow_audio_fetch=True,
            include_imports=False,
            keep_audio=False,
            max_duration_minutes=30,
        )
    persisted = json.loads(service_a.cfg.policy_path.read_text(encoding="utf-8"))
    assert persisted["permissions_default"]["cloud_processing"] is False


def test_r4_b07_partial_asr_write_rolls_back_new_file_and_keeps_reused_file(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid
    from siftark.objects.writer import CaptureWriter
    from siftark.service import approvals as approvals_mod

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R4B070001")
    audio = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid}.m4a"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"fake-audio")
    import hashlib as _hl

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid,
                "audio",
                f"cache/media/{rid}/audio-{cid}.m4a",
                "audio/mp4",
                10,
                _hl.sha256(b"fake-audio").hexdigest(),
            ),
        )
        conn.execute(
            "UPDATE jobs SET permissions=? WHERE resource_id=? AND capture_id=?",
            (json.dumps({"asr": True, "vision": False, "cloud_processing": False}), rid, cid),
        )
        req = approvals_mod.create_request(conn, rid, ["asr"], requested_by="cli", capture_id=cid)
        approvals_mod.decide(conn, req.request_id, "approved", decided_by="cli")
        conn.commit()

    class _FakeAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-b07"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="部分写入测试"),),
                raw_text="部分写入测试",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)
    real_write = CaptureWriter.write_artifact

    def fail_on_readable(self, kind, filename, payload, mime=None, **kw):
        if kind == "transcript_readable":
            raise OSError("ENOSPC")
        return real_write(self, kind, filename, payload, mime=mime, **kw)

    cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
    monkeypatch.setattr(CaptureWriter, "write_artifact", fail_on_readable)
    out_fail = service.deep_read(rid, capture_id=cid, provider=_FakeAsr(), allow_audio_fetch=False)
    assert out_fail.state == "retryable_failure"
    assert list(cap_dir.glob("transcript-*")) == []

    # Now retry normally: succeeds with clean manifest.
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='awaiting_deep_read' WHERE resource_id=? AND capture_id=?",
            (rid, cid),
        )
        conn.commit()
    monkeypatch.setattr(CaptureWriter, "write_artifact", real_write)
    out_ok = service.deep_read(rid, capture_id=cid, provider=_FakeAsr(), allow_audio_fetch=False)
    assert out_ok.state == "completed"
    raw_files = list(cap_dir.glob("transcript-*.raw.json"))
    md_files = list(cap_dir.glob("transcript-*.readable.md"))
    assert len(raw_files) == 1 and len(md_files) == 1

    # Reused pre-existing raw.json must NOT be deleted when a second write fails.
    md_files[0].unlink()
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='awaiting_deep_read' WHERE resource_id=? AND capture_id=?",
            (rid, cid),
        )
        conn.commit()
    monkeypatch.setattr(CaptureWriter, "write_artifact", fail_on_readable)
    out_fail2 = service.deep_read(rid, capture_id=cid, provider=_FakeAsr(), allow_audio_fetch=False)
    assert out_fail2.state == "retryable_failure"
    assert raw_files[0].is_file()


def test_r4_s02_historical_capture_deep_read_leaves_latest_manifest_intact(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid
    from siftark.service import approvals as approvals_mod

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid_a,
        native_id="BV1R4S020001",
        captured_at="2026-01-01T00:00:00.000Z",
    )
    audio_a = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid_a}.m4a"
    audio_a.parent.mkdir(parents=True, exist_ok=True)
    audio_a.write_bytes(b"audio-a")
    manifest_path = service.cfg.library_root / "objects" / rid / "manifest.json"
    manifest_b = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid_b,
        "captured_at": "2099-01-01T00:00:00.000Z",
        "platform": "bilibili",
        "native_id": "BV1R4S020001",
        "access_state": "public",
        "coverage": {"mode": "metadata_only", "complete": False, "missing": ["subtitle"]},
        "artifacts": [],
    }
    manifest_b_text = json.dumps(manifest_b, ensure_ascii=False, indent=2) + "\n"
    manifest_path.write_text(manifest_b_text, encoding="utf-8")
    import hashlib as _hl

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid_a,
                "audio",
                f"cache/media/{rid}/audio-{cid_a}.m4a",
                "audio/mp4",
                7,
                _hl.sha256(b"audio-a").hexdigest(),
            ),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R4S020001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
            parents=True, exist_ok=True
        )
        conn.execute(
            "UPDATE jobs SET permissions=? WHERE resource_id=? AND capture_id=?",
            (json.dumps({"asr": True, "vision": False, "cloud_processing": False}), rid, cid_a),
        )
        req = approvals_mod.create_request(conn, rid, ["asr"], requested_by="cli", capture_id=cid_a)
        approvals_mod.decide(conn, req.request_id, "approved", decided_by="cli")
        conn.commit()

    class _FakeAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-s02"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="历史版本转写"),),
                raw_text="历史版本转写",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 5.0)
    out = service.deep_read(rid, capture_id=cid_a, provider=_FakeAsr(), allow_audio_fetch=False)
    assert out.state == "completed", out
    assert manifest_path.read_text(encoding="utf-8") == manifest_b_text
    with service.catalog_connection() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM documents WHERE capture_id=? AND origin='asr'", (cid_a,)
            ).fetchone()[0]
            == 1
        )


def test_r5_b01_old_capture_job_cannot_borrow_other_asr_jobs_active_grant(tmp_path: Path) -> None:
    from siftark.jobs import new_ulid
    from siftark.policy import PermissionDenied
    from siftark.service import approvals as approvals_mod

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid_a = new_ulid()
    cid_b = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid_a, native_id="BV1R5B010001")
    job_old = new_ulid()
    with service.catalog_connection() as conn:
        req_a = approvals_mod.create_request(
            conn, rid, ["asr"], requested_by="cli", capture_id=cid_a
        )
        approvals_mod.decide(conn, req_a.request_id, "approved", decided_by="cli")
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1R5B010001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        (service.cfg.library_root / "objects" / rid / "captures" / cid_b).mkdir(
            parents=True, exist_ok=True
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'capture','awaiting_deep_read',?)",
            (
                job_old,
                rid,
                cid_b,
                json.dumps({"asr": True, "vision": False, "cloud_processing": False}),
            ),
        )
        conn.commit()

    req = request_transcription_action(
        service, InteractionContext(caller="desktop_human"), resource_id=rid, capture_id=cid_b
    )
    confirmed = confirm_action(
        service, InteractionContext(caller="desktop_human"), action_id=req["action_id"]
    )
    assert confirmed["execution_job_id"] != job_old

    asr_calls = 0

    class _FakeAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-r5b01"

        def transcribe(self, *args, **kwargs):
            nonlocal asr_calls
            del args, kwargs
            asr_calls += 1
            raise AssertionError("old capture job must not borrow new ASR job grant")

    with pytest.raises(PermissionDenied):
        service.deep_read(
            rid, capture_id=cid_b, job_id=job_old, provider=_FakeAsr(), allow_audio_fetch=False
        )
    assert asr_calls == 0


def test_r5_b02_mid_run_allowlist_revocation_aborts_next_segment(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R5B020001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id=rid,
            capture_id=cid,
            source_job_id=f"01JOB_{cid}",
            is_import=False,
            duration_seconds=20.0,
        )
        is not None
    )

    def fake_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        out = work_dir / f"audio-{cid}.m4a"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-2seg-audio")
        return out

    calls = 0
    policy_path = service.cfg.policy_path

    class _TwoSegAsr:
        provider_name = "fake_local"
        model_id = "fake-asr-r5b02"

        def transcribe(self, audio_path, *, language=None, timeout_s=600):
            nonlocal calls
            del audio_path, language, timeout_s
            calls += 1
            raw = json.loads(policy_path.read_text(encoding="utf-8"))
            raw["network"]["local_service_allowlist"] = []
            policy_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=10000, text="第一段"),),
                raw_text="第一段",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-rev",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(dr_mod, "_MAX_SEG_S", 10.0)
    monkeypatch.setattr(dr_mod, "_OVERLAP_S", 0.0)
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 20.0)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 20.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )

    res = AsrWorker(service, provider_factory=lambda _p: _TwoSegAsr()).run_once()
    assert res is not None and res["state"] == "cancelled"
    assert res["error_category"] == "endpoint_forbidden"
    assert calls == 1


def test_r5_b04_retention_manifest_or_db_failure_rolls_back_copied_file(
    monkeypatch, tmp_path: Path
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import (
        MediaChoice,
        MediaRetentionError,
        settle_media_retention,
    )
    from siftark.objects.writer import CaptureWriter

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R5B040001")
    src = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid}.m4a"
    src.parent.mkdir(parents=True, exist_ok=True)
    payload = b"retain-audio-bytes-r5b04"
    src.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    manifest_path = service.cfg.library_root / "objects" / rid / "manifest.json"
    orig_manifest = manifest_path.read_bytes()
    cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid,
                "audio",
                f"cache/media/{rid}/audio-{cid}.m4a",
                "audio/mp4",
                len(payload),
                sha,
            ),
        )
        conn.commit()

        # (a) Manifest write fails -> newly copied file is removed, cache src stays.
        real_write_manifest = CaptureWriter.write_manifest

        def boom(self, manifest):
            del self, manifest
            raise OSError("ENOSPC")

        monkeypatch.setattr(CaptureWriter, "write_manifest", boom)
        with pytest.raises(MediaRetentionError):
            settle_media_retention(
                conn,
                library_root=service.cfg.library_root,
                resource_id=rid,
                capture_id=cid,
                media_path=src,
                media_kind="audio",
                extracted_wav=None,
                choice=MediaChoice(keep_audio=True, keep_video=False),
            )
        assert list(cap_dir.glob("audio-*")) == []
        assert src.is_file()
        assert manifest_path.read_bytes() == orig_manifest

        # (b) DB insert fails after manifest write -> manifest restored & new file unlinked.
        monkeypatch.setattr(CaptureWriter, "write_manifest", real_write_manifest)
        conn.execute(
            "CREATE TRIGGER fail_art_ins BEFORE INSERT ON artifacts "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        with pytest.raises(sqlite3.IntegrityError):
            settle_media_retention(
                conn,
                library_root=service.cfg.library_root,
                resource_id=rid,
                capture_id=cid,
                media_path=src,
                media_kind="audio",
                extracted_wav=None,
                choice=MediaChoice(keep_audio=True, keep_video=False),
            )
        assert list(cap_dir.glob("audio-*")) == []
        assert manifest_path.read_bytes() == orig_manifest

        # (c) Pre-existing reused destination file is NOT unlinked on DB failure.
        reused_dest = cap_dir / f"audio-{cid}.m4a"
        reused_dest.write_bytes(payload)
        with pytest.raises(sqlite3.IntegrityError):
            settle_media_retention(
                conn,
                library_root=service.cfg.library_root,
                resource_id=rid,
                capture_id=cid,
                media_path=src,
                media_kind="audio",
                extracted_wav=None,
                choice=MediaChoice(keep_audio=True, keep_video=False),
            )
        assert reused_dest.is_file()
        assert manifest_path.read_bytes() == orig_manifest

        # Clean up trigger and retry succeeds idempotently.
        conn.execute("DROP TRIGGER fail_art_ins")
        kept = settle_media_retention(
            conn,
            library_root=service.cfg.library_root,
            resource_id=rid,
            capture_id=cid,
            media_path=src,
            media_kind="audio",
            extracted_wav=None,
            choice=MediaChoice(keep_audio=True, keep_video=False),
        )
        assert len(kept) == 1
        assert reused_dest.is_file()


def test_r6_b01_real_omlx_provider_aborts_post_when_allowlist_revoked_during_models_get(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.deep_read import AsrAborted
    from siftark.jobs import JobState, new_ulid

    service = _make_service(tmp_path)
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    key_file = secrets_dir / "fake-asr-key"
    key_file.write_text("dummy-local-asr-key", encoding="utf-8")
    policy_path = service.cfg.policy_path
    pol_doc = json.loads(policy_path.read_text(encoding="utf-8"))
    pol_doc["asr"]["key_ref"] = str(key_file)
    policy_path.write_text(json.dumps(pol_doc, indent=2), encoding="utf-8")
    service.policy = load_policy(policy_path)

    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R6B010001",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=False,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    assert (
        maybe_enqueue_auto_transcription(
            service,
            resource_id=rid,
            capture_id=cid,
            source_job_id=f"01JOB_{cid}",
            is_import=False,
            duration_seconds=10.0,
        )
        is not None
    )

    def fake_fetch(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        out = work_dir / f"audio-{cid}.m4a"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-audio-r6b01")
        return out

    get_calls = 0
    post_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET" and request.url.path == "/v1/models":
            get_calls += 1
            if get_calls == 1:
                # Force deep_read pre-resolve to fail softly so model_id stays None.
                return httpx.Response(500, json={"error": "transient"})
            # Revoke allowlist mid-request inside transcribe()->resolve_model()->GET /v1/models.
            cur = json.loads(policy_path.read_text(encoding="utf-8"))
            cur["network"]["local_service_allowlist"] = []
            policy_path.write_text(json.dumps(cur, indent=2), encoding="utf-8")
            return httpx.Response(200, json={"data": [{"id": "whisper-local"}]})
        if request.method == "POST":
            post_calls += 1
            return httpx.Response(500, json={"error": "must not reach POST"})
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 10.0)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 10.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod, "extract_segment", lambda _src, _s, _e, dst: dst.write_bytes(b"wav")
    )

    res = AsrWorker(
        service,
        provider_factory=lambda pol: OmlxAsrProvider(
            pol,
            transport=transport,
            secrets_dir=secrets_dir,
            local_only=True,
        ),
    ).run_once()
    assert res is not None and res["state"] == "cancelled"
    assert res["error_category"] == "endpoint_forbidden"
    assert get_calls == 2
    assert post_calls == 0

    # Also verify pre-resolve does NOT swallow AsrAborted when already revoked.
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid2,
        cid=cid2,
        native_id="BV1R6B010002",
        captured_at="2099-01-01T00:00:00.000Z",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'capture','awaiting_deep_read',?)",
            (
                new_ulid(),
                rid2,
                cid2,
                json.dumps({"asr": True, "vision": False, "cloud_processing": False}),
            ),
        )
        conn.commit()
    pre_get = 0

    def _abort_preflight() -> None:
        raise AsrAborted("endpoint_forbidden", terminal_state="cancelled")

    def _fail_handler(request: httpx.Request) -> httpx.Response:
        nonlocal pre_get
        del request
        pre_get += 1
        return httpx.Response(200, json={"data": [{"id": "whisper-local"}]})

    restored_pol = json.loads(policy_path.read_text(encoding="utf-8"))
    restored_pol["network"]["local_service_allowlist"] = ["http://127.0.0.1:8000"]
    policy_path.write_text(json.dumps(restored_pol, indent=2), encoding="utf-8")
    service.policy = load_policy(policy_path)
    out2 = service.deep_read(
        rid2,
        capture_id=cid2,
        provider=OmlxAsrProvider(
            service.policy,
            transport=httpx.MockTransport(_fail_handler),
            secrets_dir=secrets_dir,
            local_only=True,
        ),
        preflight_check=_abort_preflight,
        allow_audio_fetch=False,
    )
    assert out2.state == JobState.CANCELLED
    assert out2.error_category == "endpoint_forbidden"
    assert pre_get == 0


def test_r6_b03_atomic_manifest_restore_failure_preserves_file_and_recovery_cleans_orphan(
    monkeypatch, tmp_path: Path
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media import retention as ret_mod
    from siftark.media.retention import (
        MediaChoice,
        reconcile_pending_retention,
        settle_media_retention,
    )

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R6B030001")
    src = service.cfg.library_root / "cache" / "media" / rid / f"audio-{cid}.m4a"
    src.parent.mkdir(parents=True, exist_ok=True)
    payload = b"retain-audio-bytes-r6b03"
    src.write_bytes(payload)
    sha = hashlib.sha256(payload).hexdigest()
    manifest_path = service.cfg.library_root / "objects" / rid / "manifest.json"
    cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
    dest = cap_dir / f"audio-{cid}.m4a"
    marker_dir = service.cfg.library_root / "cache" / "media" / ".pending-retention"

    # (a) DB insert fails AND atomic manifest restore fails -> dest & marker preserved!
    real_atomic_write = ret_mod.atomic_write_bytes

    def fail_manifest_restore(path, data):
        if Path(path) == manifest_path:
            raise OSError("ENOSPC on restore")
        return real_atomic_write(path, data)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                new_ulid(),
                cid,
                "audio",
                f"cache/media/{rid}/audio-{cid}.m4a",
                "audio/mp4",
                len(payload),
                sha,
            ),
        )
        conn.execute(
            "CREATE TRIGGER fail_art_ins_r6 BEFORE INSERT ON artifacts "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
        conn.commit()
        monkeypatch.setattr(ret_mod, "atomic_write_bytes", fail_manifest_restore)
        with pytest.raises(sqlite3.IntegrityError):
            settle_media_retention(
                conn,
                library_root=service.cfg.library_root,
                resource_id=rid,
                capture_id=cid,
                media_path=src,
                media_kind="audio",
                extracted_wav=None,
                choice=MediaChoice(keep_audio=True, keep_video=False),
            )
        # Manifest still points to dest because restore failed; dest & marker MUST survive.
        assert dest.is_file()
        assert len(list(marker_dir.glob("*.json"))) == 1

        # (b) Recovery reconciles the manifest-declared file into artifacts & removes marker.
        conn.execute("DROP TRIGGER fail_art_ins_r6")
        conn.commit()
        monkeypatch.setattr(ret_mod, "atomic_write_bytes", real_atomic_write)
        leftover_tmp = cap_dir / ".tmp-abandoned-r6"
        leftover_tmp.write_bytes(b"partial")
        assert AsrWorker(service).recover_interrupted() >= 0
        assert not leftover_tmp.exists()
        assert list(marker_dir.glob("*.json")) == []
        row = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND path=?",
            (cid, f"captures/{cid}/audio-{cid}.m4a"),
        ).fetchone()
        assert row is not None
        assert not src.exists()

        # (c) Crash after copy before manifest update -> orphan dest cleaned by recovery.
        orphan_name = f"audio-orphan-{cid}.m4a"
        orphan_dest = cap_dir / orphan_name
        orphan_payload = b"orphan-audio-r6b03"
        orphan_dest.write_bytes(orphan_payload)
        orphan_sha = hashlib.sha256(orphan_payload).hexdigest()
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / f"{rid}__{cid}__{orphan_sha[:16]}.json").write_text(
            json.dumps(
                {
                    "resource_id": rid,
                    "capture_id": cid,
                    "name": orphan_name,
                    "rel": f"captures/{cid}/{orphan_name}",
                    "kind": "audio",
                    "mime": "audio/mp4",
                    "bytes": len(orphan_payload),
                    "sha256": orphan_sha,
                    "src_rel": None,
                    "created_dest": True,
                }
            ),
            encoding="utf-8",
        )
        assert reconcile_pending_retention(conn, service.cfg.library_root) == 1
        assert not orphan_dest.exists()
        assert list(marker_dir.glob("*.json")) == []


def test_r6_s02_approve_vision_updates_queued_vision_job(tmp_path: Path) -> None:
    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R6S020001")
    vision_job_id = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES (?,?,?,'vision','queued',?)",
            (vision_job_id, rid, cid, json.dumps({"asr": False, "vision": False})),
        )
        conn.commit()
    service.approve(rid, ["vision"], channel="cli")
    with service.catalog_connection() as conn:
        rows = conn.execute(
            "SELECT kind, permissions FROM jobs WHERE resource_id=? AND capture_id=?",
            (rid, cid),
        ).fetchall()
    by_kind = {r["kind"]: json.loads(r["permissions"]) for r in rows}
    assert by_kind["capture"]["vision"] is True
    assert by_kind["vision"]["vision"] is True


def test_r7_b02_worker_crash_after_transcript_committed_recovers_kept_audio_and_completes_action(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import reconcile_pending_retention

    def _seed_crashed_job(
        service: ClipService, *, suffix: str, payload: bytes, stage: str
    ) -> tuple[str, str, str, str, Path, Path]:
        rid = new_ulid()
        cid = new_ulid()
        job_id = new_ulid()
        aid = new_ulid()
        gid = new_ulid()
        _seed_bilibili_video(
            service,
            rid=rid,
            cid=cid,
            native_id=f"BV1R7B02{suffix}",
            coverage_mode="local_transcript",
            coverage_complete=1,
            missing=[],
            job_state="processing",
        )
        root = service.cfg.library_root
        tmp_dir = root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        src = tmp_dir / f"audio-{cid}.m4a"
        src.write_bytes(payload)
        sha = hashlib.sha256(payload).hexdigest()
        cap_dir = root / "objects" / rid / "captures" / cid
        dest = cap_dir / f"audio-{cid}.m4a"
        rel = f"captures/{cid}/audio-{cid}.m4a"
        manifest_path = root / "objects" / rid / "manifest.json"
        marker_dir = root / "cache" / "media" / ".pending-retention"
        marker_dir.mkdir(parents=True, exist_ok=True)

        with service.catalog_connection() as conn:
            conn.execute(
                "UPDATE jobs SET job_id=?, kind='asr', owner='dead:asr:1' WHERE capture_id=?",
                (job_id, cid),
            )
            conn.execute(
                "INSERT INTO action_requests("
                "action_id, action_kind, resource_id, capture_id, caller, state, "
                "params_json, summary_text, execution_job_id"
                ") VALUES (?, 'video.transcription.request', ?, ?, 'desktop_human', 'running', "
                "'{}', '测试保留音频', ?)",
                (aid, rid, cid, job_id),
            )
            conn.execute(
                "INSERT INTO action_grants("
                "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
                "destination_mode, endpoint_fingerprint, keep_audio, allow_audio_fetch, "
                "policy_revision, decided_by, state"
                ") VALUES (?, ?, 'single_action', 'video.transcription.request', ?, ?, "
                "'local_only', 'fp', 1, 1, 'rev1', 'desktop_human', 'consumed')",
                (gid, aid, rid, cid),
            )
            conn.execute(
                "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
                "VALUES (?, ?, 'transcript_committed', 'asr_worker', ?)",
                (new_ulid(), aid, json.dumps({"documents_n": 1, "keep_audio": True})),
            )
            conn.commit()

        if stage in ("window_a", "window_b"):
            dest.write_bytes(payload)
            (marker_dir / f"{rid}__{cid}__{sha[:16]}.json").write_text(
                json.dumps(
                    {
                        "job_id": job_id,
                        "resource_id": rid,
                        "capture_id": cid,
                        "name": f"audio-{cid}.m4a",
                        "rel": rel,
                        "kind": "audio",
                        "mime": "audio/mp4",
                        "bytes": len(payload),
                        "sha256": sha,
                        "src_rel": f"cache/media/{rid}/tmp-asr-{job_id}/audio-{cid}.m4a",
                        "created_dest": True,
                    }
                ),
                encoding="utf-8",
            )
        if stage == "window_b":
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["artifacts"].append(
                {
                    "kind": "audio",
                    "path": rel,
                    "mime": "audio/mp4",
                    "bytes": len(payload),
                    "sha256": sha,
                    "model_revision": None,
                    "prompt_version": None,
                }
            )
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return rid, cid, job_id, aid, tmp_dir, dest

    service = _make_service(tmp_path)
    cases = [
        ("0001", b"window-a-audio-bytes", "window_a"),
        ("0002", b"window-b-audio-bytes", "window_b"),
        ("0003", b"window-c-audio-bytes", "window_c"),
    ]
    seeded = [
        (stage, payload, *_seed_crashed_job(service, suffix=sfx, payload=payload, stage=stage))
        for sfx, payload, stage in cases
    ]
    # Also ensure standalone reconcile does NOT delete window_a's committed dest.
    with service.catalog_connection() as conn:
        reconcile_pending_retention(conn, service.cfg.library_root)
    assert seeded[0][7].is_file()

    # R8-S02: non-active committed job IS reconciled immediately by standalone reconcile.
    (_d_rid, d_cid, d_job_id, _d_aid, _d_tmp, d_dest) = _seed_crashed_job(
        service, suffix="0004", payload=b"window-d-audio-bytes", stage="window_a"
    )
    with service.catalog_connection() as conn:
        conn.execute("UPDATE jobs SET state='retryable_failure' WHERE job_id=?", (d_job_id,))
        conn.commit()
        assert reconcile_pending_retention(conn, service.cfg.library_root) >= 1
        d_art = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (d_cid,)
        ).fetchone()
    assert d_dest.is_file() and d_art is not None

    assert AsrWorker(service).recover_interrupted() >= 3
    with service.catalog_connection() as conn:
        for stage, payload, _rid, cid, job_id, aid, tmp_dir, dest in seeded:
            assert dest.is_file() and dest.read_bytes() == payload, stage
            assert not tmp_dir.exists(), stage
            art = conn.execute(
                "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (cid,)
            ).fetchone()
            assert art is not None and art["path"] == f"captures/{cid}/audio-{cid}.m4a", stage
            job_state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[
                "state"
            ]
            act_state = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid,)
            ).fetchone()["state"]
            assert job_state == "completed", stage
            assert act_state == "completed", stage
    marker_dir = service.cfg.library_root / "cache" / "media" / ".pending-retention"
    assert not marker_dir.exists() or list(marker_dir.glob("*.json")) == []


def test_r8_b02_retention_failure_preserves_temp_audio_and_second_recovery_succeeds(
    monkeypatch, tmp_path: Path
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import _sweep_orphan_asr_media
    from siftark.media.retention import complete_pending_retention_for_job
    from siftark.objects.writer import CaptureWriter

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    job_id = new_ulid()
    aid = new_ulid()
    gid = new_ulid()
    payload = b"sole-copy-retained-audio-r8b02"
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R8B020001",
        coverage_mode="local_transcript",
        coverage_complete=1,
        missing=[],
        job_state="processing",
    )
    root = service.cfg.library_root
    tmp_dir = root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    src = tmp_dir / f"audio-{cid}.m4a"
    src.write_bytes(payload)
    dest = root / "objects" / rid / "captures" / cid / f"audio-{cid}.m4a"

    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET job_id=?, kind='asr', owner='dead:asr:1' WHERE capture_id=?",
            (job_id, cid),
        )
        conn.execute(
            "INSERT INTO action_requests("
            "action_id, action_kind, resource_id, capture_id, caller, state, "
            "params_json, summary_text, execution_job_id"
            ") VALUES (?, 'video.transcription.request', ?, ?, 'desktop_human', 'running', "
            "'{}', '保留音频故障恢复', ?)",
            (aid, rid, cid, job_id),
        )
        conn.execute(
            "INSERT INTO action_grants("
            "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
            "destination_mode, endpoint_fingerprint, keep_audio, allow_audio_fetch, "
            "policy_revision, decided_by, state"
            ") VALUES (?, ?, 'single_action', 'video.transcription.request', ?, ?, "
            "'local_only', 'fp', 1, 1, 'rev1', 'desktop_human', 'consumed')",
            (gid, aid, rid, cid),
        )
        conn.execute(
            "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
            "VALUES (?, ?, 'transcript_committed', 'asr_worker', ?)",
            (new_ulid(), aid, json.dumps({"documents_n": 1, "keep_audio": True})),
        )
        conn.commit()

    # 1st recovery fails manifest write -> sole temp audio MUST survive even after sweep.
    real_write_manifest = CaptureWriter.write_manifest

    def fail_manifest(self, manifest):
        del self, manifest
        raise OSError("ENOSPC")

    monkeypatch.setattr(CaptureWriter, "write_manifest", fail_manifest)
    AsrWorker(service).recover_interrupted()
    with service.catalog_connection() as conn:
        _sweep_orphan_asr_media(conn, root)
        job_state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[
            "state"
        ]
        act_state = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()["state"]
    assert src.is_file() and src.read_bytes() == payload
    assert job_state == "retryable_failure"
    assert act_state == "partial"

    # R8-S03: stale DB row pointing to missing/corrupted file MUST NOT falsely succeed.
    from siftark.media.retention import MediaRetentionError

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (
                new_ulid(),
                cid,
                f"captures/{cid}/missing.m4a",
                len(payload),
                hashlib.sha256(payload).hexdigest(),
            ),
        )
        conn.commit()
        with pytest.raises(MediaRetentionError):
            complete_pending_retention_for_job(
                conn, root, job_id=job_id, resource_id=rid, capture_id=cid
            )
        conn.execute("DELETE FROM artifacts WHERE path=?", (f"captures/{cid}/missing.m4a",))
        conn.commit()

    # 2nd recovery succeeds with manifest restored -> audio saved, job/action completed, tmp gone.
    monkeypatch.setattr(CaptureWriter, "write_manifest", real_write_manifest)
    assert AsrWorker(service).recover_interrupted() >= 1
    with service.catalog_connection() as conn:
        art = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (cid,)
        ).fetchone()
        job_state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[
            "state"
        ]
        act_state = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()["state"]
    assert dest.is_file() and dest.read_bytes() == payload
    assert art is not None and art["path"] == f"captures/{cid}/audio-{cid}.m4a"
    assert job_state == "completed"
    assert act_state == "completed"
    assert not tmp_dir.exists()


def _seed_committed_asr_job(
    service,
    *,
    native_id: str,
    job_state: str = "processing",
    action_state: str = "running",
    action_error: str | None = None,
    payload: bytes = b"cli-worker-recover-r8b03",
    keep_audio: bool = True,
):
    from siftark.jobs import new_ulid

    rid = new_ulid()
    cid = new_ulid()
    job_id = new_ulid()
    aid = new_ulid()
    gid = new_ulid()
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id=native_id,
        coverage_mode="local_transcript",
        coverage_complete=1,
        missing=[],
        job_state=job_state,
    )
    tmp_dir = service.cfg.library_root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    (tmp_dir / f"audio-{cid}.m4a").write_bytes(payload)
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE jobs SET job_id=?, kind='asr', owner='dead:asr:1', "
            "lease_expires_at='2020-01-01T00:00:00.000Z' WHERE capture_id=?",
            (job_id, cid),
        )
        conn.execute(
            "INSERT INTO action_requests("
            "action_id, action_kind, resource_id, capture_id, caller, state, error_category, "
            "params_json, summary_text, execution_job_id"
            ") VALUES (?, 'video.transcription.request', ?, ?, 'desktop_human', ?, ?, "
            "'{}', 'ASR 恢复用例', ?)",
            (aid, rid, cid, action_state, action_error, job_id),
        )
        conn.execute(
            "INSERT INTO action_grants("
            "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
            "destination_mode, endpoint_fingerprint, keep_audio, allow_audio_fetch, "
            "policy_revision, decided_by, state"
            ") VALUES (?, ?, 'single_action', 'video.transcription.request', ?, ?, "
            "'local_only', 'fp', ?, 1, 'rev1', 'desktop_human', 'consumed')",
            (gid, aid, rid, cid, 1 if keep_audio else 0),
        )
        conn.execute(
            "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
            "VALUES (?, ?, 'transcript_committed', 'asr_worker', ?)",
            (new_ulid(), aid, json.dumps({"documents_n": 1, "keep_audio": keep_audio})),
        )
        conn.commit()
    return rid, cid, job_id, aid, tmp_dir


@pytest.mark.parametrize(
    ("extra_args", "native_id", "seed_index"),
    [
        (["--kinds", "asr"], "BV1R9S030001", False),
        (["--include-asr"], "BV1R9S030002", False),
        (["--kinds", "index,asr"], "BV1R9S030003", True),
    ],
)
def test_r8_b03_cli_worker_isolates_stage_worker_and_recovers_committed_asr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
    extra_args: list[str],
    native_id: str,
    seed_index: bool,
) -> None:
    from siftark.cli import app as cli_app
    from siftark.jobs.worker import StageWorker

    monkeypatch.setattr(cli_app, "_load_embedder", lambda: None)
    service = _make_service(tmp_path)
    with pytest.raises(ValueError, match="unsupported stage worker kind"):
        StageWorker(service, kinds=("asr",))

    assert (
        cli_app.main(
            ["worker", "--once", "--kinds", "bogus", "--root", str(service.cfg.library_root)]
        )
        == 2
    )
    capsys.readouterr()

    rid, cid, job_id, aid, _ = _seed_committed_asr_job(service, native_id=native_id)
    if seed_index:
        from siftark.service.stages import register_stage_jobs

        with service.catalog_connection() as conn:
            register_stage_jobs(conn, rid, cid, kinds=("index",))

    rc = cli_app.main(["worker", "--once", *extra_args, "--root", str(service.cfg.library_root)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["asr_recovered"] >= 1
    assert out["stages_completed"] == 0
    assert out["stages_waiting_embedder"] == (1 if seed_index else 0)
    if seed_index:
        assert any(ev["outcome"] == "waiting_embedder" for ev in out["stage_events"])
    with service.catalog_connection() as conn:
        job_state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[
            "state"
        ]
        act_state = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()["state"]
        art = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (cid,)
        ).fetchone()
    assert job_state == "completed"
    assert act_state == "completed"
    assert art is not None and art["path"] == f"captures/{cid}/audio-{cid}.m4a"


def test_r9_b02_sqlite_failure_and_split_crash_recover_committed_asr_atomically(
    monkeypatch, tmp_path: Path
) -> None:
    import sqlite3

    from siftark.media import retention as retention_mod

    service = _make_service(tmp_path)
    payload = b"sqlite-fail-audio-r9b02"
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R9B020001",
        job_state="retryable_failure",
        action_state="failed",
        action_error="internal_error",
        payload=payload,
    )
    real_settle = retention_mod.settle_media_retention

    def boom_sqlite(*args, **kwargs):
        del args, kwargs
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(retention_mod, "settle_media_retention", boom_sqlite)
    assert AsrWorker(service).recover_interrupted() == 0
    assert (tmp_dir / f"audio-{cid}.m4a").is_file()

    # Restoring SQLite allows second recovery to rescue failed action + retryable job atomically.
    monkeypatch.setattr(retention_mod, "settle_media_retention", real_settle)
    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        job = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        act = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()
        art = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (cid,)
        ).fetchone()
    assert job["state"] == "completed" and job["last_error"] is None
    assert act["state"] == "completed" and act["error_category"] is None
    assert art is not None and art["path"] == f"captures/{cid}/audio-{cid}.m4a"
    assert not tmp_dir.exists()

    # Scenario 2: split crash where job='completed' but action stayed 'partial'/'interrupted'.
    rid2, cid2, job2, aid2, tmp_dir2 = _seed_committed_asr_job(
        service,
        native_id="BV1R9B020002",
        job_state="completed",
        action_state="partial",
        action_error="interrupted",
        payload=b"split-crash-audio-r9b02",
    )
    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        act2 = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid2,)
        ).fetchone()
        art2 = conn.execute(
            "SELECT path FROM artifacts WHERE capture_id=? AND kind='audio'", (cid2,)
        ).fetchone()
    assert act2["state"] == "completed" and act2["error_category"] is None
    assert art2 is not None and art2["path"] == f"captures/{cid2}/audio-{cid2}.m4a"
    assert not tmp_dir2.exists()
    del rid, rid2, job2


def test_r9_b03_same_path_stale_audio_row_uses_safe_filename_and_rejects_digest_mismatch(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import (
        MediaRetentionError,
        _append_manifest_artifact,
        _commit_retained_artifact_row,
        complete_pending_retention_for_job,
    )

    service = _make_service(tmp_path)
    payload = b"fresh-audio-payload-r9b03"
    sha = hashlib.sha256(payload).hexdigest()
    rid, cid, job_id, _aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R9B030001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="interrupted",
        payload=payload,
    )
    stale_rel = f"captures/{cid}/audio-{cid}.m4a"
    safe_rel = f"captures/{cid}/audio-{cid}-{sha[:8]}.m4a"
    root = service.cfg.library_root
    src_file = tmp_dir / f"audio-{cid}.m4a"

    stale_sha = "0" * 64
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', 999, ?)",
            (new_ulid(), cid, stale_rel, stale_sha),
        )
        conn.commit()
        with pytest.raises(MediaRetentionError) as exc_db:
            _commit_retained_artifact_row(
                conn,
                root,
                cid,
                stale_rel,
                "audio",
                "audio/mp4",
                len(payload),
                sha,
                src_file.relative_to(root).as_posix(),
            )
        assert exc_db.value.category == "schema_mismatch"
        assert src_file.is_file()

        manifest_path = root / "objects" / rid / "manifest.json"
        orig_manifest_text = manifest_path.read_text(encoding="utf-8")
        mdoc = json.loads(orig_manifest_text)
        mdoc["artifacts"].append(
            {
                "kind": "audio",
                "path": stale_rel,
                "mime": "audio/mp4",
                "bytes": 999,
                "sha256": stale_sha,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(MediaRetentionError) as exc_mf:
            _append_manifest_artifact(
                root, rid, cid, stale_rel, "audio", "audio/mp4", len(payload), sha
            )
        assert exc_mf.value.category == "schema_mismatch"
        manifest_path.write_text(orig_manifest_text, encoding="utf-8")

        assert (
            complete_pending_retention_for_job(
                conn, root, job_id=job_id, resource_id=rid, capture_id=cid
            )
            is True
        )
        new_row = conn.execute(
            "SELECT path, bytes, sha256 FROM artifacts WHERE capture_id=? AND path=?",
            (cid, safe_rel),
        ).fetchone()
    dest_safe = root / "objects" / rid / safe_rel
    assert dest_safe.is_file() and dest_safe.read_bytes() == payload
    assert new_row is not None and int(new_row["bytes"]) == len(payload)
    assert new_row["sha256"] == sha
    final_manifest = json.loads(
        (root / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
    )
    assert any(
        a["path"] == safe_rel and a["bytes"] == len(payload) and a["sha256"] == sha
        for a in final_manifest["artifacts"]
    )


def test_r10_b01_native_agent_chat_redacts_signed_urls_in_enqueue_model_payload_and_history(
    tmp_path: Path,
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from siftark.agent.runtime import run_agent
    from siftark.application.workspace import Workspace
    from siftark.desktop import bridge
    from siftark.search.scope import SearchScope

    service = _make_service(tmp_path)
    rid = "01RES_R10B0100000000000001"
    cid = "01CAP_R10B0100000000000001"
    _seed_bilibili_video(
        service,
        rid=rid,
        cid=cid,
        native_id="BV1R10B01001",
        title="安全测试文章",
        coverage_mode="full",
        coverage_complete=1,
        missing=[],
        job_state="completed",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-r10b01', ?, 0, '文章强调外发边界必须脱敏。', 'source')",
            (cid,),
        )
        conn.commit()

    seen_payloads: list[str] = []

    async def scripted(messages, info):
        seen_payloads.append(str(messages))
        if not info.output_tools or "valid" in info.output_tools[0].parameters_json_schema.get(
            "properties", {}
        ):
            payload = {"valid": True, "issues": []}
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(json.dumps(payload))])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])
        draft = {
            "answer_md": "文章强调外发边界必须脱敏。[来源1]",
            "overview": "",
            "points": [],
            "takeaway": "",
            "missing": [],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, draft)])

    model = FunctionModel(scripted)
    workspace = Workspace(service, agent_model=model)
    try:
        signed_q = (
            "请分析这篇文章 https://example.com/file?sig=TOPSECRET_SIG&exp=999#frag=XYZ "
            "以及 HTTPS://user:pass@cdn.example.com/doc?signature=TOPSECRET2"
        )
        receipt = bridge.ask(
            workspace,
            question=signed_q,
            request_id="req_r10_b01_signed_001",
            web=False,
            session=None,
            capture=cid,
            topic=None,
        )
        import time as _time

        deadline = _time.monotonic() + 10.0
        while _time.monotonic() < deadline:
            with service.catalog_connection() as conn:
                st = conn.execute(
                    "SELECT state FROM agent_runs WHERE run_id=?", (receipt["run_id"],)
                ).fetchone()["state"]
            if st not in ("queued", "running"):
                break
            _time.sleep(0.02)
    finally:
        workspace.close()

    assert seen_payloads, "expected draft + review model calls"
    combined = "\n".join(seen_payloads)
    assert "https://example.com/file" in combined
    assert "https://cdn.example.com/doc" in combined
    for secret in ("TOPSECRET_SIG", "exp=999", "frag=XYZ", "user:pass", "TOPSECRET2"):
        assert secret not in combined

    with service.catalog_connection() as conn:
        run_row = conn.execute(
            "SELECT question, state FROM agent_runs WHERE run_id=?", (receipt["run_id"],)
        ).fetchone()
        sess_row = conn.execute(
            "SELECT title, history_json FROM agent_sessions WHERE session_id=?",
            (receipt["session_id"],),
        ).fetchone()
        msg_rows = conn.execute(
            "SELECT text FROM agent_messages WHERE session_id=?", (receipt["session_id"],)
        ).fetchall()
    assert run_row["state"] == "completed"
    persisted = "\n".join(
        [
            run_row["question"] or "",
            sess_row["title"] or "",
            sess_row["history_json"] or "",
            *(m["text"] or "" for m in msg_rows),
        ]
    )
    for secret in ("TOPSECRET_SIG", "exp=999", "frag=XYZ", "user:pass", "TOPSECRET2"):
        assert secret not in persisted

    # Legacy history replay containing a signed URL must also strip query/userinfo.
    legacy_history = json.dumps(
        {
            "version": 2,
            "scope_hash": json.loads(sess_row["history_json"])["scope_hash"],
            "resource_id": None,
            "x_vault_allowed": False,
            "personal_notes_allowed": False,
            "conversation": [
                {
                    "role": "user",
                    "text": "之前问过 https://legacy.example.com/a?sig=LEGACY_SECRET_999",
                },
                {"role": "assistant", "text": "好的。[来源1]"},
            ],
        },
        ensure_ascii=False,
    )
    seen_payloads.clear()
    with service.catalog_connection() as conn:
        res2 = run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="继续说明核心结论",
            scope=SearchScope(capture_id=cid),
            mode="chat",
            history_json=legacy_history,
            web_research=False,
            notes=False,
            model=model,
        )
    replay_combined = "\n".join(seen_payloads)
    assert "https://legacy.example.com/a" in replay_combined
    assert "LEGACY_SECRET_999" not in replay_combined
    assert "LEGACY_SECRET_999" not in res2.history_json


def test_r10_b02_retry_max_attempts_one_retention_sqlite_error_recovers_from_unavailable(
    monkeypatch, tmp_path: Path
) -> None:
    import sqlite3

    from siftark.asr import deep_read as deep_read_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import AsrError, TranscriptResult, TranscriptSegment
    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import _sweep_orphan_asr_media
    from siftark.policy import load_policy

    service = _make_service(tmp_path)
    # Set valid policy.retry.max_attempts = 1 (minimum allowed by schema).
    raw_policy = json.loads(service.cfg.policy_path.read_text(encoding="utf-8"))
    raw_policy["retry"]["max_attempts"] = 1
    service.cfg.policy_path.write_text(json.dumps(raw_policy, ensure_ascii=False), encoding="utf-8")
    service.policy = load_policy(service.cfg.policy_path)
    service._policy_disk_sig = None

    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R10B02001")

    req = request_transcription_action(
        service,
        InteractionContext(caller="agent", scope_kind="library"),
        resource_id=rid,
        capture_id=cid,
        keep_audio=True,
    )
    confirm_action(
        service,
        InteractionContext(caller="desktop_human", scope_kind="library"),
        action_id=req["action_id"],
        keep_audio=True,
    )
    with service.catalog_connection() as conn:
        job_id = conn.execute(
            "SELECT execution_job_id FROM action_requests WHERE action_id=?", (req["action_id"],)
        ).fetchone()["execution_job_id"]

    audio_payload = b"sole-temp-audio-r10b02-max-attempts-1"

    def fake_fetch(_conn, _rid, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        out = work_dir / f"audio-{cid}.m4a"
        out.write_bytes(audio_payload)
        return out

    class FakeProvider:
        provider_name = "omlx"
        model_id = "fake-r10b02"

        def resolve_model(self):
            return self.model_id

        def transcribe(self, audio_path: Path, *, language: str = "zh", timeout_s: float = 600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="第一段转写成功"),),
                raw_text="第一段转写成功",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-r10b02",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", fake_fetch)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(deep_read_mod, "probe_duration", lambda _p: 5.0)

    real_settle = deep_read_mod.settle_media_retention

    def boom_sqlite(*args, **kwargs):
        del args, kwargs
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(deep_read_mod, "settle_media_retention", boom_sqlite)
    worker = AsrWorker(service, provider_factory=lambda _p: FakeProvider())
    res = worker.run_once()
    assert res is not None and res["state"] == "unavailable"

    tmp_dir = service.cfg.library_root / "cache" / "media" / rid / f"tmp-asr-{job_id}"
    with service.catalog_connection() as conn:
        _sweep_orphan_asr_media(conn, service.cfg.library_root)
        job = conn.execute(
            "SELECT state, attempts, max_attempts FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        act = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?",
            (req["action_id"],),
        ).fetchone()
        cap = conn.execute(
            "SELECT coverage_mode FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
    assert job["state"] == "unavailable" and job["attempts"] == 1 and job["max_attempts"] == 1
    assert act["state"] == "partial" and act["error_category"] == "internal_error"
    assert cap["coverage_mode"] == "local_transcript"
    assert tmp_dir.is_dir() and list(tmp_dir.glob("*.m4a"))

    # Restoring SQLite allows recovery to settle retention even from jobs.state='unavailable'.
    monkeypatch.setattr(deep_read_mod, "settle_media_retention", real_settle)
    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        job_after = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        act_after = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?",
            (req["action_id"],),
        ).fetchone()
        art = conn.execute(
            "SELECT path, bytes FROM artifacts WHERE capture_id=? AND kind='audio'", (cid,)
        ).fetchone()
    assert job_after["state"] == "completed" and job_after["last_error"] is None
    assert act_after["state"] == "completed" and act_after["error_category"] is None
    assert art is not None and int(art["bytes"]) == len(audio_payload)
    assert (service.cfg.library_root / "objects" / rid / art["path"]).read_bytes() == audio_payload
    assert not tmp_dir.exists()

    # Model-call failure before transcript_committed with max_attempts=1 stays unavailable.
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(service, rid=rid2, cid=cid2, native_id="BV1R10B02002")
    req2 = request_transcription_action(
        service,
        InteractionContext(caller="agent", scope_kind="library"),
        resource_id=rid2,
        capture_id=cid2,
        keep_audio=True,
    )
    confirm_action(
        service,
        InteractionContext(caller="desktop_human", scope_kind="library"),
        action_id=req2["action_id"],
        keep_audio=True,
    )

    class FailingProvider:
        provider_name = "omlx"
        model_id = "fake-r10b02-fail"

        def resolve_model(self):
            return self.model_id

        def transcribe(self, audio_path: Path, *, language: str = "zh", timeout_s: float = 600):
            del audio_path, language, timeout_s
            raise AsrError("upstream_error", "boom")

    res2 = AsrWorker(service, provider_factory=lambda _p: FailingProvider()).run_once()
    assert res2 is not None and res2["state"] == "unavailable"
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        job2 = conn.execute("SELECT state FROM jobs WHERE job_id=?", (res2["job_id"],)).fetchone()
        act2 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (req2["action_id"],)
        ).fetchone()
    assert job2["state"] == "unavailable"
    assert act2["state"] == "failed"


def test_r10_b03_recovery_does_not_mistake_existing_valid_audio_a_for_new_audio_b(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import MediaRetentionError, complete_pending_retention_for_job

    service = _make_service(tmp_path)
    payload_a = b"old-valid-retained-audio-A-r10b03"
    sha_a = hashlib.sha256(payload_a).hexdigest()
    payload_b = b"new-extracted-video-audio-B-r10b03-different"
    sha_b = hashlib.sha256(payload_b).hexdigest()

    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R10B03001",
        job_state="processing",
        action_state="running",
        payload=payload_b,
    )
    root = service.cfg.library_root
    # Replace m4a with wav extracted from higher-priority video, same filename as existing audio A.
    (tmp_dir / f"audio-{cid}.m4a").unlink()
    src_b = tmp_dir / f"audio-{cid}.wav"
    src_b.write_bytes(payload_b)

    rel_a = f"captures/{cid}/audio-{cid}.wav"
    dest_a = root / "objects" / rid / rel_a
    dest_a.write_bytes(payload_a)
    manifest_path = root / "objects" / rid / "manifest.json"
    mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdoc["artifacts"].append(
        {
            "kind": "audio",
            "path": rel_a,
            "mime": "audio/wav",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/wav', ?, ?)",
            (new_ulid(), cid, rel_a, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": [],
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_b,
                            "bytes": len(payload_b),
                            "name": f"audio-{cid}.wav",
                            "source_in_objects": False,
                        },
                    }
                ),
                aid,
            ),
        )
        conn.commit()

    # If the hashed target name also conflicts, recovery must raise schema_mismatch
    # and preserve tmp-asr-<job_id> audio B untouched.
    rel_b_safe = f"captures/{cid}/audio-{cid}-{sha_b[:8]}.wav"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/wav', 999, ?)",
            (new_ulid(), cid, rel_b_safe, "f" * 64),
        )
        conn.commit()
        with pytest.raises(MediaRetentionError) as exc_info:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_b,
                expected_bytes=len(payload_b),
            )
        assert exc_info.value.category == "schema_mismatch"
        assert src_b.is_file() and src_b.read_bytes() == payload_b
        # Remove the injected stale conflict on safe path, then run real recovery.
        conn.execute("DELETE FROM artifacts WHERE path=?", (rel_b_safe,))
        conn.commit()

    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        rows = conn.execute(
            "SELECT path, bytes, sha256 FROM artifacts WHERE capture_id=? AND kind='audio' "
            "ORDER BY path",
            (cid,),
        ).fetchall()
        job_state = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()[
            "state"
        ]
        act_state = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()["state"]
    by_path = {r["path"]: (int(r["bytes"]), r["sha256"]) for r in rows}
    assert by_path[rel_a] == (len(payload_a), sha_a)
    assert by_path[rel_b_safe] == (len(payload_b), sha_b)
    assert dest_a.read_bytes() == payload_a
    assert (root / "objects" / rid / rel_b_safe).read_bytes() == payload_b
    assert job_state == "completed" and act_state == "completed"
    assert not tmp_dir.exists()


def test_r10_b04_subsequent_complete_transcription_preserves_historical_partial_action(
    tmp_path: Path,
) -> None:
    import hashlib
    import shutil

    from siftark.jobs import new_ulid

    service = _make_service(tmp_path)
    payload_1 = b"first-partial-run-audio-r10b04"
    sha_1 = hashlib.sha256(payload_1).hexdigest()
    rid, cid, job1, aid1, tmp_dir1 = _seed_committed_asr_job(
        service,
        native_id="BV1R10B04001",
        job_state="completed",
        action_state="partial",
        action_error=None,
        payload=payload_1,
    )
    root = service.cfg.library_root
    rel_1 = f"captures/{cid}/audio-{cid}.m4a"
    (root / "objects" / rid / rel_1).write_bytes(payload_1)
    manifest_path = root / "objects" / rid / "manifest.json"
    mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdoc["artifacts"].append(
        {
            "kind": "audio",
            "path": rel_1,
            "mime": "audio/mp4",
            "bytes": len(payload_1),
            "sha256": sha_1,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
    shutil.rmtree(tmp_dir1)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, rel_1, len(payload_1), sha_1),
        )
        # Simulate a later run on the same capture succeeding cleanly (captures.missing=[]).
        conn.execute(
            "UPDATE captures SET coverage_complete=1, missing='[]' WHERE capture_id=?", (cid,)
        )
        # Also test a crashed partial run whose snapshot says final_state='partial' while
        # captures.missing is now '[]' due to the subsequent successful run.
        job2 = new_ulid()
        aid2 = new_ulid()
        gid2 = new_ulid()
        payload_2 = b"crashed-partial-run-audio-r10b04"
        sha_2 = hashlib.sha256(payload_2).hexdigest()
        tmp_dir2 = root / "cache" / "media" / rid / f"tmp-asr-{job2}"
        tmp_dir2.mkdir(parents=True, exist_ok=True)
        (tmp_dir2 / f"audio-{cid}.m4a").write_bytes(payload_2)
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions, "
            "attempts, max_attempts, last_error) "
            "VALUES (?, ?, ?, 'asr', 'retryable_failure', '{}', 1, 3, 'internal_error')",
            (job2, rid, cid),
        )
        conn.execute(
            "INSERT INTO action_requests("
            "action_id, action_kind, resource_id, capture_id, caller, state, error_category, "
            "params_json, summary_text, execution_job_id"
            ") VALUES (?, 'video.transcription.request', ?, ?, 'desktop_human', 'partial', "
            "'internal_error', '{}', '崩溃部分转写', ?)",
            (aid2, rid, cid, job2),
        )
        conn.execute(
            "INSERT INTO action_grants("
            "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
            "destination_mode, endpoint_fingerprint, keep_audio, allow_audio_fetch, "
            "policy_revision, decided_by, state"
            ") VALUES (?, ?, 'single_action', 'video.transcription.request', ?, ?, "
            "'local_only', 'fp', 1, 1, 'rev1', 'desktop_human', 'consumed')",
            (gid2, aid2, rid, cid),
        )
        conn.execute(
            "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
            "VALUES (?, ?, 'transcript_committed', 'asr_worker', ?)",
            (
                new_ulid(),
                aid2,
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": ["asr_missing_span:10-20"],
                        "final_state": "partial",
                        "expected_audio": {
                            "sha256": sha_2,
                            "bytes": len(payload_2),
                            "name": f"audio-{cid}.m4a",
                            "source_in_objects": False,
                        },
                    }
                ),
            ),
        )
        conn.commit()

    # Recovery must leave settled aid1 untouched and settle aid2 as 'partial'.
    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        act1 = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        ev1 = conn.execute(
            "SELECT event_type FROM action_events WHERE action_id=?", (aid1,)
        ).fetchall()
        act2 = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid2,)
        ).fetchone()
        job2_row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job2,)).fetchone()
    assert act1["state"] == "partial" and act1["error_category"] is None
    assert all(e["event_type"] != "recovered_completed" for e in ev1)
    assert job2_row["state"] == "completed"
    assert act2["state"] == "partial" and act2["error_category"] is None
    del job1


def test_r10_b05_x_single_post_capture_scope_registers_x_vault_and_blocks_non_x_capture(
    tmp_path: Path,
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from siftark.agent.runtime import run_agent
    from siftark.plugins import VaultProvider
    from siftark.search.scope import SearchScope

    register_plugin(
        Plugin(
            name="test-xvault-plugin",
            vault_provider=VaultProvider(
                id="x_vault",
                display_name="X Vault",
                is_configured=lambda: True,
                workbench_url_prefix=lambda: "x-vault:",
                query=lambda **_kw: {"items": [], "total": 0},
            ),
        )
    )

    service = _make_service(tmp_path)
    x_rid = "01RES_R10B05X0000000000001"
    x_cid = "01CAP_R10B05X0000000000001"
    b_rid = "01RES_R10B05B0000000000001"
    b_cid = "01CAP_R10B05B0000000000001"
    _seed_bilibili_video(
        service,
        rid=b_rid,
        cid=b_cid,
        native_id="BV1R10B05001",
        coverage_mode="full",
        coverage_complete=1,
        missing=[],
        job_state="completed",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://x.com/demo/status/999001', 'article', 'X 帖子')",
            (x_rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://x.com/demo/status/999001', '2026-12-30T00:00:00.000Z', "
            "'public', 'full', 1, '[]', ?)",
            (x_cid, x_rid, f"objects/{x_rid}/captures/{x_cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-x-b05', ?, 0, '主帖安全观点。', 'source')",
            (x_cid,),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-b-b05', ?, 0, 'B站视频安全观点。', 'asr')",
            (b_cid,),
        )
        conn.commit()

    seen_tools: list[set[str]] = []

    async def probe(messages, info):
        del messages
        if not info.output_tools or "valid" in info.output_tools[0].parameters_json_schema.get(
            "properties", {}
        ):
            payload = {"valid": True, "issues": []}
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(json.dumps(payload))])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])
        seen_tools.append({t.name for t in info.function_tools})
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "answer_md": "资料记录了安全观点。[来源1]",
                        "overview": "",
                        "points": [],
                        "takeaway": "",
                        "missing": [],
                    },
                )
            ]
        )

    with service.catalog_connection() as conn:
        run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="请说明资料中的整体安全观点",
            scope=SearchScope(capture_id=x_cid),
            x_vault=True,
            check_access=lambda: None,
            web_research=False,
            notes=False,
            model=FunctionModel(probe),
        )
        run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="请说明推文和资料中的整体安全观点",
            scope=SearchScope(capture_id=b_cid),
            x_vault=True,
            check_access=lambda: None,
            web_research=False,
            notes=False,
            model=FunctionModel(probe),
        )
    assert "x_vault_query" in seen_tools[0]
    assert "x_vault_query" not in seen_tools[1]


def test_r10_s01_s02_bilibili_article_is_not_video_and_partial_hint_mentions_cache(
    tmp_path: Path,
) -> None:
    service = _make_service(tmp_path)
    art_rid = "01RES_R10S01A0000000000001"
    art_cid = "01CAP_R10S01A0000000000001"
    part_rid = "01RES_R10S02P0000000000001"
    part_cid = "01CAP_R10S02P0000000000001"

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'bilibili', 'cv12345678', 'article', 'B站专栏文章')",
            (art_rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://www.bilibili.com/read/cv12345678', '2026-12-30T00:00:00.000Z', "
            "'public', 'full', 1, '[]', ?)",
            (art_cid, art_rid, f"objects/{art_rid}/captures/{art_cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-bili-art', ?, 0, '这是一篇B站专栏。', 'source')",
            (art_cid,),
        )
        conn.commit()
        st = inspect_resource_state(
            conn,
            service.cfg.library_root,
            service.policy,
            resource_id=art_rid,
            capture_id=art_cid,
        )
    assert st["transcription"]["state"] == "not_applicable"
    assert st["transcription"]["can_request_local"] is False
    assert "video.transcription.request" not in st["available_actions"]

    list_reply = route_local_turn(
        service, question="最近有哪些B站视频没有转写？", scope={}, focus=None
    )
    assert list_reply is not None
    assert all(c["resource_id"] != art_rid for c in list_reply["candidates"])

    _seed_bilibili_video(
        service,
        rid=part_rid,
        cid=part_cid,
        native_id="BV1R10S02001",
        title="部分转写视频",
        coverage_mode="local_transcript",
        coverage_complete=0,
        missing=["asr_missing_span:10-20"],
        job_state="completed",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-part-s02', ?, 0, '已转写段落。', 'asr')",
            (part_cid,),
        )
        conn.commit()
    partial_reply = route_local_turn(
        service,
        question="BV1R10S02001 转写了吗？",
        scope={},
        focus=None,
    )
    assert partial_reply is not None
    assert "缓存" in partial_reply["text"]


def test_r11_b01_agent_model_payload_strips_paren_signed_urls_body_title_and_source_url(
    tmp_path: Path,
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from siftark.agent.runtime import run_agent
    from siftark.jobs import new_ulid
    from siftark.search.scope import SearchScope

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    signed_source_url = "https://box.com/page(2)?sig=META_SECRET&exp=999"
    signed_title = "资料 https://example.com/title(1).pdf?sig=TITLE_SECRET"
    body_text = (
        "正" * 2380
        + " 详见 https://example.com/report(1).pdf?sig=BODY_SECRET&exp=888 "
        + "以及 https://example.com/chunk(3).pdf?sig=CHUNK_CROSS_SECRET 末尾观点。"
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', ?, 'article', ?)",
            (rid, signed_source_url, signed_title),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, ?, ?, '2026-12-30T00:00:00.000Z', 'public', 'full', 1, '[]', ?)",
            (cid, rid, signed_source_url, signed_source_url, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text, origin) "
            "VALUES ('doc-r11b01', ?, 0, ?, 'source')",
            (cid, body_text),
        )
        conn.commit()

    seen_payloads: list[str] = []
    seen_tools: list[set[str]] = []

    async def scripted(messages, info):
        seen_payloads.append(str(messages))
        if not info.output_tools or "valid" in info.output_tools[0].parameters_json_schema.get(
            "properties", {}
        ):
            payload = {"valid": True, "issues": []}
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(json.dumps(payload))])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])
        seen_tools.append({t.name for t in info.function_tools})
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "answer_md": "原文给出了末尾观点。[来源1]",
                        "overview": "",
                        "points": [],
                        "takeaway": "",
                        "missing": [],
                    },
                )
            ]
        )

    with service.catalog_connection() as conn:
        run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="请分析 (https://example.com/report(1).pdf?sig=Q_SECRET&exp=777) 的末尾观点",
            scope=SearchScope(capture_id=cid),
            x_vault=True,
            check_access=lambda: None,
            web_research=False,
            notes=False,
            model=FunctionModel(scripted),
        )
        # Local original DB records stay untouched.
        raw_cap = conn.execute(
            "SELECT submitted_url FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
    assert raw_cap["submitted_url"] == signed_source_url
    # R11-S01: box.com must NOT falsely match x.com for x_vault_query.
    assert seen_tools and "x_vault_query" not in seen_tools[0]

    combined = "\n".join(seen_payloads)
    assert "https://example.com/report(1).pdf" in combined
    assert "https://box.com/page(2)" in combined
    for secret in (
        "TITLE_SECRET",
        "META_SECRET",
        "BODY_SECRET",
        "CHUNK_CROSS_SECRET",
        "Q_SECRET",
        "exp=999",
        "exp=888",
        "exp=777",
    ):
        assert secret not in combined


def test_r11_b02_imported_cached_m4a_recovers_from_unavailable_without_marker(
    monkeypatch, tmp_path: Path
) -> None:
    import hashlib
    import sqlite3

    from siftark.asr import deep_read as deep_read_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import TranscriptResult, TranscriptSegment
    from siftark.jobs import new_ulid
    from siftark.policy import load_policy

    service = _make_service(tmp_path)
    raw_policy = json.loads(service.cfg.policy_path.read_text(encoding="utf-8"))
    raw_policy["retry"]["max_attempts"] = 1
    service.cfg.policy_path.write_text(json.dumps(raw_policy, ensure_ascii=False), encoding="utf-8")
    service.policy = load_policy(service.cfg.policy_path)
    service._policy_disk_sig = None

    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R11B02001")
    root = service.cfg.library_root
    audio_payload = b"imported-lecture-m4a-payload-r11b02"
    audio_sha = hashlib.sha256(audio_payload).hexdigest()
    cache_rel = f"cache/media/{rid}/lecture.m4a"
    cache_file = root / cache_rel
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(audio_payload)
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, cache_rel, len(audio_payload), audio_sha),
        )
        conn.commit()

    req = request_transcription_action(
        service,
        InteractionContext(caller="agent", scope_kind="library"),
        resource_id=rid,
        capture_id=cid,
        keep_audio=True,
    )
    confirm_action(
        service,
        InteractionContext(caller="desktop_human", scope_kind="library"),
        action_id=req["action_id"],
        keep_audio=True,
    )

    class FakeProvider:
        provider_name = "omlx"
        model_id = "fake-r11b02"

        def resolve_model(self):
            return self.model_id

        def transcribe(self, audio_path: Path, *, language: str = "zh", timeout_s: float = 600):
            del audio_path, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="本地导入音频转写"),),
                raw_text="本地导入音频转写",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-r11b02",
                error_category=None,
            )

    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(deep_read_mod, "probe_duration", lambda _p: 5.0)

    real_settle = deep_read_mod.settle_media_retention

    def boom_sqlite(*args, **kwargs):
        del args, kwargs
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(deep_read_mod, "settle_media_retention", boom_sqlite)
    res = AsrWorker(service, provider_factory=lambda _p: FakeProvider()).run_once()
    assert res is not None and res["state"] == "unavailable"
    assert cache_file.is_file()

    # No pending marker and no tmp-asr file; recovery must find cache/media/<rid>/lecture.m4a.
    marker_dir = root / "cache" / "media" / ".pending-retention"
    assert not marker_dir.exists() or list(marker_dir.glob("*.json")) == []

    monkeypatch.setattr(deep_read_mod, "settle_media_retention", real_settle)
    assert AsrWorker(service).recover_interrupted() == 1
    assert AsrWorker(service).recover_interrupted() == 0
    with service.catalog_connection() as conn:
        job_after = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (res["job_id"],)
        ).fetchone()
        act_after = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?",
            (req["action_id"],),
        ).fetchone()
        kept_art = conn.execute(
            "SELECT path, bytes, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'",
            (cid,),
        ).fetchone()
        stale_cache = conn.execute(
            "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, cache_rel)
        ).fetchone()
    assert job_after["state"] == "completed" and job_after["last_error"] is None
    assert act_after["state"] == "completed" and act_after["error_category"] is None
    assert kept_art is not None and kept_art["path"] == f"captures/{cid}/lecture.m4a"
    assert kept_art["sha256"] == audio_sha and int(kept_art["bytes"]) == len(audio_payload)
    assert (root / "objects" / rid / kept_art["path"]).read_bytes() == audio_payload
    assert stale_cache is None
    assert not cache_file.exists()


def test_r11_b03_marker_recovery_rejects_modified_or_truncated_source_with_schema_mismatch(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import MediaRetentionError, complete_pending_retention_for_job

    service = _make_service(tmp_path)
    payload_b = b"expected-audio-b-payload-r11b03-original"
    sha_b = hashlib.sha256(payload_b).hexdigest()
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R11B03001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    root = service.cfg.library_root
    src_file = tmp_dir / f"audio-{cid}.m4a"
    src_rel = src_file.relative_to(root).as_posix()
    name = f"audio-{cid}.m4a"
    rel = f"captures/{cid}/{name}"
    marker_dir = root / "cache" / "media" / ".pending-retention"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_path = marker_dir / f"{rid}__{cid}__{sha_b[:16]}.json"
    marker_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "resource_id": rid,
                "capture_id": cid,
                "name": name,
                "rel": rel,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": src_rel,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": [],
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_b,
                            "bytes": len(payload_b),
                            "name": name,
                            "source_in_objects": False,
                        },
                    }
                ),
                aid,
            ),
        )
        conn.commit()

    # Corrupt/truncate src_file while leaving it non-empty.
    src_file.write_bytes(b"truncated")

    # Branch 1: dest missing -> marker recovery must reject corrupted source with schema_mismatch.
    with service.catalog_connection() as conn:
        with pytest.raises(MediaRetentionError) as exc1:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_b,
                expected_bytes=len(payload_b),
            )
        assert exc1.value.category == "schema_mismatch"
    assert AsrWorker(service).recover_interrupted() == 0
    assert src_file.is_file() and marker_path.is_file()

    # Branch 2: dest matches sha_b but DB row conflicts -> fallback to corrupted src_file must fail.
    dest_file = root / "objects" / rid / rel
    dest_file.write_bytes(payload_b)
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', 999, ?)",
            (new_ulid(), cid, rel, "a" * 64),
        )
        conn.commit()
        with pytest.raises(MediaRetentionError) as exc2:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_b,
                expected_bytes=len(payload_b),
            )
        assert exc2.value.category == "schema_mismatch"
    assert src_file.is_file() and marker_path.is_file()


def test_r11_b04_cache_cleared_rerun_writes_versioned_transcript_and_preserves_old_partial(
    monkeypatch, tmp_path: Path
) -> None:
    import shutil

    from siftark.application.capabilities.resources import resolve_resource
    from siftark.asr import deep_read as deep_read_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import AsrError, TranscriptResult, TranscriptSegment
    from siftark.jobs import JobQueue, new_ulid
    from siftark.policy import PolicyEngine

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    _seed_bilibili_video(service, rid=rid, cid=cid, native_id="BV1R11B04001")
    root = service.cfg.library_root
    audio_rel = f"cache/media/{rid}/sample.wav"
    audio_path = root / audio_rel
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    audio_path.write_bytes(b"RIFF-fake-audio-r11b04")
    import hashlib as _hl

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/wav', 22, ?)",
            (new_ulid(), cid, audio_rel, _hl.sha256(b"RIFF-fake-audio-r11b04").hexdigest()),
        )
        conn.commit()

    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 20.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(lf_mod, "plan_segments", lambda *_a, **_k: [(0.0, 10.0), (10.0, 20.0)])
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(deep_read_mod, "probe_duration", lambda _p: 20.0)

    class TwoPhaseProvider:
        provider_name = "omlx"
        model_id = "same-model-r11b04"

        def __init__(self, fail_second: bool) -> None:
            self.fail_second = fail_second
            self.calls = 0

        def resolve_model(self):
            return self.model_id

        def transcribe(self, audio_p: Path, *, language: str = "zh", timeout_s: float = 600):
            del audio_p, language, timeout_s
            self.calls += 1
            if self.calls == 1:
                return TranscriptResult(
                    segments=(TranscriptSegment(start_ms=0, end_ms=9000, text="前半段内容"),),
                    raw_text="前半段内容",
                    time_alignment="segment",
                    coverage_status="complete",
                    model_revision="same-model-r11b04",
                    error_category=None,
                )
            if self.fail_second:
                raise AsrError("upstream_error", "segment 2 failed")
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=9000, text="后半段补齐内容"),),
                raw_text="后半段补齐内容",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="same-model-r11b04",
                error_category=None,
            )

    def _enqueue_and_run(fail_second: bool):
        with service.catalog_connection() as conn:
            q = JobQueue(conn, PolicyEngine(service.policy))
            jid = q.new_job(rid, kind="asr")
            q.set_permissions(jid, {"asr": True})
            conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (cid, jid))
            conn.commit()
            out = deep_read_mod.run_deep_read(
                conn,
                q,
                jid,
                library_root=root,
                policy=service.policy,
                provider=TwoPhaseProvider(fail_second=fail_second),
                resource_id=rid,
                capture_id=cid,
            )
            return out

    out1 = _enqueue_and_run(fail_second=True)
    assert out1.state == "completed" and len(out1.transcript_artifacts) == 2
    old_raw = root / "objects" / rid / out1.transcript_artifacts[0]
    old_md = root / "objects" / rid / out1.transcript_artifacts[1]
    old_raw_bytes = old_raw.read_bytes()
    old_md_bytes = old_md.read_bytes()
    assert json.loads(old_raw_bytes)["coverage_status"] == "partial"

    # Simulate user clearing cache/asr and rerunning with identical audio/model/params.
    shutil.rmtree(root / "cache" / "asr", ignore_errors=True)
    out2 = _enqueue_and_run(fail_second=False)
    assert out2.state == "completed" and len(out2.transcript_artifacts) == 2
    assert out2.transcript_artifacts != out1.transcript_artifacts
    new_raw = root / "objects" / rid / out2.transcript_artifacts[0]
    new_md = root / "objects" / rid / out2.transcript_artifacts[1]
    # Old partial files preserved untouched (Iron Rule #4), new versioned files hold complete text.
    assert old_raw.read_bytes() == old_raw_bytes
    assert old_md.read_bytes() == old_md_bytes
    new_raw_doc = json.loads(new_raw.read_text(encoding="utf-8"))
    assert new_raw_doc["coverage_status"] == "complete"
    assert len(new_raw_doc["segments"]) == 2
    assert "后半段补齐内容" in new_md.read_text(encoding="utf-8")

    manifest = json.loads((root / "objects" / rid / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {a["path"] for a in manifest["artifacts"]}
    assert set(out1.transcript_artifacts).issubset(manifest_paths)
    assert set(out2.transcript_artifacts).issubset(manifest_paths)

    # R11-S03: resolve_resource with video_only=True filters explicit non-video Bilibili article.
    art_rid = new_ulid()
    art_cid = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'bilibili', 'cv99887766', 'article', 'B站专栏')",
            (art_rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://www.bilibili.com/read/cv99887766', "
            "'2026-12-30T00:00:00.000Z', 'public', 'full', 1, '[]', ?)",
            (art_cid, art_rid, f"objects/{art_rid}/captures/{art_cid}"),
        )
        conn.commit()
        res_art = resolve_resource(
            conn,
            InteractionContext(caller="agent", scope_kind="library"),
            resource_id=art_rid,
            video_only=True,
        )
    assert res_art["status"] == "not_found"


def test_r12_b01_fullwidth_parens_cross_doc_split_and_web_search_redaction(
    monkeypatch, tmp_path: Path
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    from siftark.agent.network import PublicNetwork
    from siftark.agent.runtime import run_agent
    from siftark.extract.result import BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.search.scope import SearchScope
    from siftark.service.indexing import write_blocks

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()
    # Construct a paragraph > BLOCK_CHAR_LIMIT so finalize_blocks splits right inside the URL query.
    signed_url = "https://example.com/讲义（上）.pdf?sig=SPLIT_DOC_SECRET&exp=999"
    prefix_len = BLOCK_CHAR_LIMIT - len("https://example.com/讲义（上）.pdf?sig=SPLIT_")
    long_text = "正" * prefix_len + signed_url + " 末尾核心结论。"
    blocks, _dropped = finalize_blocks([RawBlock(text=long_text, kind="paragraph")])
    assert len(blocks) >= 2 and "SPLIT_" in blocks[0].text and "DOC_SECRET" in blocks[1].text

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/doc', 'article', "
            "'标题（https://example.com/讲义（上）.pdf?sig=TITLE_FW_SECRET）')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/doc', '2026-12-30T00:00:00.000Z', "
            "'public', 'full', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r12b01", origins={"source"})
        conn.commit()

    async def fake_web_search(self, query: str, *, limit: int = 5):
        del self, query, limit
        return [
            {
                "url": "https://web.example.com/item（一）?sig=WEB_SEARCH_SECRET",
                "title": "外网结果 https://web.example.com/t（二）?sig=WEB_TITLE_SECRET",
                "snippet": "摘要 https://web.example.com/s?sig=WEB_SNIP_SECRET",
                "notice": "搜索摘要仅用于定位。",
            }
        ]

    monkeypatch.setattr(PublicNetwork, "search", fake_web_search)

    seen_payloads: list[str] = []
    seen_tools_unscoped: list[set[str]] = []

    async def scripted(messages, info):
        seen_payloads.append(str(messages))
        if not info.output_tools or "valid" in info.output_tools[0].parameters_json_schema.get(
            "properties", {}
        ):
            payload = {"valid": True, "issues": []}
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(json.dumps(payload))])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if not returns:
            return ModelResponse(parts=[ToolCallPart("search_public_web", {"query": "核心结论"})])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "answer_md": "原文给出了末尾核心结论。[来源1]",
                        "overview": "",
                        "points": [],
                        "takeaway": "",
                        "missing": [],
                    },
                )
            ]
        )

    async def probe_unscoped(messages, info):
        del messages
        if not info.output_tools or "valid" in info.output_tools[0].parameters_json_schema.get(
            "properties", {}
        ):
            payload = {"valid": True, "issues": []}
            if not info.output_tools:
                return ModelResponse(parts=[TextPart(json.dumps(payload))])
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, payload)])
        seen_tools_unscoped.append({t.name for t in info.function_tools})
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {
                        "answer_md": "未在资料中发现更多内容。",
                        "overview": "",
                        "points": [],
                        "takeaway": "",
                        "missing": ["未限定单篇范围。"],
                    },
                )
            ]
        )

    with service.catalog_connection() as conn:
        run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="请总结 https://example.com/讲义（上）.pdf?sig=Q_FW_SECRET&exp=999 的结论",
            scope=SearchScope(capture_id=cid),
            web_research=True,
            notes=False,
            model=FunctionModel(scripted),
        )
        # R11-S01: unscoped question mentioning box.com must NOT expose x_vault_query.
        run_agent(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            provider=None,
            question="请总结 box.com 上的文档观点",
            scope=SearchScope(),
            x_vault=True,
            check_access=lambda: None,
            web_research=False,
            notes=False,
            model=FunctionModel(probe_unscoped),
        )

    combined = "\n".join(seen_payloads)
    assert "https://example.com/讲义（上）.pdf" in combined
    assert "https://web.example.com/item（一）" in combined
    for secret in (
        "SPLIT_DOC_SECRET",
        "DOC_SECRET",
        "TITLE_FW_SECRET",
        "WEB_SEARCH_SECRET",
        "WEB_TITLE_SECRET",
        "WEB_SNIP_SECRET",
        "Q_FW_SECRET",
        "exp=999",
    ):
        assert secret not in combined
    assert seen_tools_unscoped and "x_vault_query" not in seen_tools_unscoped[0]


def test_r12_b02_valid_dest_recovery_preserves_modified_cache_source_with_schema_mismatch(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.media.retention import (
        MediaRetentionError,
        complete_pending_retention_for_job,
        reconcile_pending_retention,
    )

    service = _make_service(tmp_path)
    payload_a = b"original-audio-A-copied-to-dest-r12b02"
    sha_a = hashlib.sha256(payload_a).hexdigest()
    payload_b = b"mutated-cache-source-B-must-not-be-deleted-r12b02"

    rid, cid, job_id, aid, _tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R12B02001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    root = service.cfg.library_root
    src_rel = f"cache/media/{rid}/lecture.m4a"
    src_file = root / src_rel
    src_file.parent.mkdir(parents=True, exist_ok=True)
    # Cache source mutated to payload_b AFTER dest received valid payload_a!
    src_file.write_bytes(payload_b)

    rel = f"captures/{cid}/lecture.m4a"
    dest_file = root / "objects" / rid / rel
    dest_file.write_bytes(payload_a)

    marker_dir = root / "cache" / "media" / ".pending-retention"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_path = marker_dir / f"{rid}__{cid}__{sha_a[:16]}.json"
    marker_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "resource_id": rid,
                "capture_id": cid,
                "name": "lecture.m4a",
                "rel": rel,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": src_rel,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, src_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": [],
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "lecture.m4a",
                            "source_in_objects": False,
                            "source_rel": src_rel,
                        },
                    }
                ),
                aid,
            ),
        )
        conn.commit()

        # 1) Valid dest + no DB conflict on rel, but mutated cache src_file -> schema_mismatch!
        with pytest.raises(MediaRetentionError) as exc_info:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_a,
                expected_bytes=len(payload_a),
                expected_source_rel=src_rel,
            )
        assert exc_info.value.category == "schema_mismatch"
        assert src_file.is_file() and src_file.read_bytes() == payload_b
        assert marker_path.is_file()
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, src_rel)
            ).fetchone()
            is not None
        )

        # 2) Same guard on reconcile_pending_retention when manifest ALREADY declares rel.
        manifest_path = root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc["artifacts"].append(
            {
                "kind": "audio",
                "path": rel,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        assert reconcile_pending_retention(conn, root) == 0
        assert src_file.is_file() and src_file.read_bytes() == payload_b
        assert marker_path.is_file()
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, src_rel)
            ).fetchone()
            is not None
        )


def test_r12_b03_first_settlement_checks_expected_digest_and_rejects_vanished_cache_source(
    monkeypatch, tmp_path: Path
) -> None:
    from siftark.asr import deep_read as deep_read_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import TranscriptResult, TranscriptSegment
    from siftark.jobs import JobQueue, new_ulid
    from siftark.media.retention import persist_media_choice
    from siftark.policy import PolicyEngine

    service = _make_service(tmp_path)
    root = service.cfg.library_root
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(deep_read_mod, "probe_duration", lambda _p: 5.0)

    class SimpleProvider:
        provider_name = "omlx"
        model_id = "fake-r12b03"

        def resolve_model(self):
            return self.model_id

        def transcribe(self, audio_p: Path, *, language: str = "zh", timeout_s: float = 600):
            del audio_p, language, timeout_s
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="首轮保留校验"),),
                raw_text="首轮保留校验",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="fake-r12b03",
                error_category=None,
            )

    def _run_with_tamper(native_id: str, action: str):
        rid = new_ulid()
        cid = new_ulid()
        _seed_bilibili_video(service, rid=rid, cid=cid, native_id=native_id)
        audio_rel = f"cache/media/{rid}/clip.m4a"
        audio_file = root / audio_rel
        audio_file.parent.mkdir(parents=True, exist_ok=True)
        audio_file.write_bytes(b"original-audio-A-r12b03")
        import hashlib as _hl

        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'audio', ?, 'audio/mp4', 23, ?)",
                (new_ulid(), cid, audio_rel, _hl.sha256(b"original-audio-A-r12b03").hexdigest()),
            )
            conn.commit()
            q = JobQueue(conn, PolicyEngine(service.policy))
            jid = q.new_job(rid, kind="asr")
            q.set_permissions(jid, {"asr": True})
            persist_media_choice(conn, jid, keep_audio=True, keep_video=False)
            conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (cid, jid))
            conn.commit()

            def tamper_in_tx(*_args):
                if action == "mutate":
                    audio_file.write_bytes(b"mutated-audio-B-different-content")
                else:
                    audio_file.unlink()

            out = deep_read_mod.run_deep_read(
                conn,
                q,
                jid,
                library_root=root,
                policy=service.policy,
                provider=SimpleProvider(),
                resource_id=rid,
                capture_id=cid,
                finalize_in_tx=tamper_in_tx,
            )
            retained = conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                "AND path LIKE 'captures/%'",
                (cid,),
            ).fetchone()
            return out, retained

    out_mut, retained_mut = _run_with_tamper("BV1R12B03001", "mutate")
    assert out_mut.state == "retryable_failure"
    assert out_mut.error_category == "schema_mismatch"
    assert retained_mut is None

    out_gone, retained_gone = _run_with_tamper("BV1R12B03002", "unlink")
    assert out_gone.state == "retryable_failure"
    assert out_gone.error_category == "internal_error"
    assert retained_gone is None


def test_r12_b04_mcp_decision_log_tail_and_worker_settled_cache(
    monkeypatch, tmp_path: Path
) -> None:
    import asyncio
    import hashlib

    from siftark.decision import DECISION_LOG_DIR_NAME
    from siftark.jobs import asr_worker as asr_worker_mod
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.service import ClipService, default_config, init_library

    lib_a = tmp_path / "lib_a"
    lib_b = tmp_path / "lib_b"
    cfg_a = default_config(lib_a)
    cfg_b = default_config(lib_b)
    init_library(cfg_a)
    init_library(cfg_b)
    # Point default env root to lib_b so any unisolated default_config() leaks lib_b!
    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(lib_b))

    (lib_a / "jobs" / DECISION_LOG_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (lib_b / "jobs" / DECISION_LOG_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (lib_a / "jobs" / DECISION_LOG_DIR_NAME / "2026-12-30.jsonl").write_text(
        json.dumps({"marker": "ONLY_IN_LIB_A", "decision": "ok"}) + "\n", encoding="utf-8"
    )
    (lib_b / "jobs" / DECISION_LOG_DIR_NAME / "2026-12-30.jsonl").write_text(
        json.dumps({"marker": "ONLY_IN_LIB_B", "decision": "leak"}) + "\n", encoding="utf-8"
    )

    server = build_server(ClipService(cfg_a))
    raw_res = asyncio.run(server.call_tool("decision_log_tail", {"n": 10}))
    assert not raw_res.is_error
    structured = json.loads(raw_res.content[0].text)
    assert structured["count"] == 1
    assert structured["entries"][0]["marker"] == "ONLY_IN_LIB_A"
    assert "ONLY_IN_LIB_B" not in json.dumps(structured)

    # R11-S02: same AsrWorker instance skips redundant file hashing for settled partial actions.
    service = _make_service(tmp_path / "s02")
    payload = b"settled-partial-audio-s02"
    sha = hashlib.sha256(payload).hexdigest()
    rid, cid, _jid, _aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R11S02001",
        job_state="completed",
        action_state="partial",
        action_error=None,
        payload=payload,
    )
    rel = f"captures/{cid}/audio-{cid}.m4a"
    (service.cfg.library_root / "objects" / rid / rel).write_bytes(payload)
    manifest_path = service.cfg.library_root / "objects" / rid / "manifest.json"
    mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdoc["artifacts"].append(
        {
            "kind": "audio",
            "path": rel,
            "mime": "audio/mp4",
            "bytes": len(payload),
            "sha256": sha,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
    import shutil

    shutil.rmtree(tmp_dir)
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, rel, len(payload), sha),
        )
        conn.commit()

    calls = 0
    real_check = asr_worker_mod._has_verified_retained_audio

    def counting_check(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_check(*args, **kwargs)

    monkeypatch.setattr(asr_worker_mod, "_has_verified_retained_audio", counting_check)
    worker = AsrWorker(service)
    assert worker.recover_interrupted() == 0
    assert calls == 1
    assert worker.recover_interrupted() == 0
    assert calls == 1


def test_r13_b01_and_s01_cross_doc_redaction_in_qa_mcp_search_nonzero_offset_and_independent_para(
    tmp_path: Path,
) -> None:
    import asyncio

    from siftark.agent.tools import AgentTools
    from siftark.extract.result import BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.qa.answer import ask_library
    from siftark.search.scope import SearchScope
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()

    # 1) Same real finalize_blocks split right inside query string.
    signed_url = "https://example.com/讲义（上）.pdf?sig=SPLIT_DOC_SECRET&exp=999"
    p1_prefix_len = BLOCK_CHAR_LIMIT - len("https://example.com/讲义（上）.pdf?sig=SPLIT_")
    raw_split_query = "正" * p1_prefix_len + signed_url + " 末尾核心结论。"

    # 2) >1024-char URL split across chunks (must walk past 1024 chars).
    long_url_head = "https://example.com/" + ("p" * 1500) + "?sig=LONG_HEAD_"
    long_url_tail = "LONG_TAIL_SECRET&exp=888 长链接核心结论。"
    p2_prefix_len = BLOCK_CHAR_LIMIT - len(long_url_head)
    raw_long_url = "文" * p2_prefix_len + long_url_head + long_url_tail

    # 3) Scheme split right between "https:" and "//example.com/...".
    p3_prefix_len = BLOCK_CHAR_LIMIT - len("https:")
    raw_scheme_split = (
        "章" * p3_prefix_len + "https://example.com/doc?sig=SCHEME_SPLIT_SECRET&exp=777 协议结论。"
    )

    # 4) R13-S01: Two independent paragraphs where para A ends with a signed URL
    #    and para B starts with normal Chinese prose (must NOT be eaten!).
    para_url_end = "参考资料 https://example.com/ref?sig=PARA_END_SECRET"
    para_next_prose = "这是独立下一段的正常中文正文，包含完整结论。"

    blocks, _dropped = finalize_blocks(
        [
            RawBlock(text=raw_split_query, kind="paragraph"),
            RawBlock(text=raw_long_url, kind="paragraph"),
            RawBlock(text=raw_scheme_split, kind="paragraph"),
            RawBlock(text=para_url_end, kind="paragraph"),
            RawBlock(text=para_next_prose, kind="paragraph"),
        ]
    )
    assert any("DOC_SECRET&exp=999" in b.text for b in blocks)
    assert any("LONG_TAIL_SECRET&exp=888" in b.text for b in blocks)
    assert any(b.text.startswith("//example.com/doc?sig=SCHEME_SPLIT_SECRET") for b in blocks)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r13b01', 'article', '跨块脱敏验证')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r13b01', '2026-12-30T00:00:00.000Z', "
            "'public', 'full', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r13b01", origins={"source"})
        conn.commit()
        doc_rows = conn.execute(
            "SELECT doc_id, ord, text FROM documents WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()

    doc_split_tail = next(r["doc_id"] for r in doc_rows if "DOC_SECRET&exp=999" in r["text"])
    doc_long_tail = next(r["doc_id"] for r in doc_rows if "LONG_TAIL_SECRET&exp=888" in r["text"])
    doc_scheme_tail = next(
        r["doc_id"] for r in doc_rows if r["text"].startswith("//example.com/doc?sig=SCHEME_")
    )
    doc_para_next = next(
        r["doc_id"] for r in doc_rows if "这是独立下一段的正常中文正文" in r["text"]
    )

    secrets = (
        "SPLIT_DOC_SECRET",
        "DOC_SECRET",
        "exp=999",
        "LONG_HEAD_",
        "LONG_TAIL_SECRET",
        "exp=888",
        "SCHEME_SPLIT_SECRET",
        "exp=777",
        "PARA_END_SECRET",
    )

    # 1) MCP search_library (exercises search_scoped -> search_keyword).
    mcp_srv = build_server(service)
    expected_hits = {
        "末尾核心结论": "末尾核心结论",
        "长链接核心结论": "长链接核心结论",
        "协议结论": "协议结论",
        "独立下一段的正常中文正文": "这是独立下一段的正常中文正文，包含完整结论。",
    }
    for query, expected_phrase in expected_hits.items():
        res = asyncio.run(mcp_srv.call_tool("search_library", {"query": query}))
        assert not res.is_error
        payload_text = res.content[0].text
        assert expected_phrase in payload_text, f"MCP search missed target for query={query}"
        for secret in secrets:
            assert secret not in payload_text, f"MCP search leaked {secret} for query={query}"

    # 2) Traditional QA ask_library (assert actual LLM user prompt + returned evidence).
    seen_qa_prompts: list[str] = []

    class CaptureLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-qa-r13"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_qa_prompts.append(user)
            return "依据资料给出了对应结论。[来源1]"

    with service.catalog_connection() as conn:
        for query in ("末尾核心结论", "长链接核心结论", "协议结论", "独立下一段的正常中文正文"):
            outcome = ask_library(conn, query, llm=CaptureLlm(), scope=SearchScope(capture_id=cid))
            assert outcome.evidence, f"expected QA evidence for {query}"
            for span in outcome.evidence:
                for secret in secrets:
                    assert secret not in span.text, f"QA span leaked {secret}"
        qa_combined = "\n".join(seen_qa_prompts)
        assert "末尾核心结论" in qa_combined
        assert "长链接核心结论" in qa_combined
        assert "协议结论" in qa_combined
        assert "这是独立下一段的正常中文正文，包含完整结论。" in qa_combined
        for secret in secrets:
            assert secret not in qa_combined, f"QA model prompt leaked {secret}"

        # 3) AgentTools non-zero offset read_source + >1024 URL + scheme split + R13-S01 para.
        toolkit = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(capture_id=cid),
            resource_id=rid,
            web_research=False,
            workdir=tmp_path / "work",
        )
        # Non-zero offset inside "DOC_SECRET&exp=999 末尾核心结论。" (starts at "SECRET...").
        r_nonzero = asyncio.run(toolkit.read_source(doc_split_tail, offset=4))
        text_nonzero = json.dumps(r_nonzero, ensure_ascii=False)
        assert "末尾核心结论" in text_nonzero
        for secret in (*secrets, "SECRET", "exp=999"):
            assert secret not in text_nonzero, f"non-zero offset leaked {secret}"

        # >1024-char split URL (both offset=0 and offset=5 inside LONG_TAIL_SECRET).
        r_long_0 = asyncio.run(toolkit.read_source(doc_long_tail, neighbors=0, offset=0))
        r_long_nz = asyncio.run(toolkit.read_source(doc_long_tail, offset=5))
        for blob in (
            json.dumps(r_long_0, ensure_ascii=False),
            json.dumps(r_long_nz, ensure_ascii=False),
        ):
            assert "长链接核心结论" in blob
            for secret in (*secrets, "TAIL_SECRET", "exp=888"):
                assert secret not in blob

        # Scheme split ("https:" | "//example.com/doc?sig=SCHEME_SPLIT_SECRET...").
        r_scheme = asyncio.run(toolkit.read_source(doc_scheme_tail, neighbors=0, offset=0))
        scheme_blob = json.dumps(r_scheme, ensure_ascii=False)
        assert "协议结论" in scheme_blob
        for secret in secrets:
            assert secret not in scheme_blob

        # R13-S01: independent Chinese paragraph right after URL-ending paragraph is preserved!
        r_para = asyncio.run(toolkit.read_source(doc_para_next, neighbors=1, offset=0))
        para_blob = json.dumps(r_para, ensure_ascii=False)
        assert "https://example.com/ref" in para_blob
        assert "这是独立下一段的正常中文正文，包含完整结论。" in para_blob
        for secret in secrets:
            assert secret not in para_blob


def test_r13_b02_existing_target_db_row_still_verifies_cache_and_temp_source_before_cleanup(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import (
        MediaRetentionError,
        complete_pending_retention_for_job,
        reconcile_pending_retention,
    )

    service = _make_service(tmp_path)
    root = service.cfg.library_root
    payload_a = b"retained-audio-A-already-in-db-and-manifest-r13b02"
    sha_a = hashlib.sha256(payload_a).hexdigest()
    payload_b = b"mutated-temp-source-B-must-not-be-wiped-r13b02"

    # Case 1: target A ALREADY exists in objects + manifest + artifacts DB row,
    # while pending marker's src_rel inside tmp-asr-<job_id> was mutated to B.
    # Also set job=completed + action=running (orphan path!) to verify worker
    # neither completes the action nor deletes tmp-asr-<job_id> or marker.
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R13B02001",
        job_state="completed",
        action_state="running",
        action_error=None,
        payload=payload_a,
    )
    src_rel = f"cache/media/{rid}/tmp-asr-{job_id}/audio.m4a"
    src_file = root / src_rel
    src_file.write_bytes(payload_b)

    rel = f"captures/{cid}/audio.m4a"
    dest_file = root / "objects" / rid / rel
    dest_file.write_bytes(payload_a)

    manifest_path = root / "objects" / rid / "manifest.json"
    mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdoc["artifacts"].append(
        {
            "kind": "audio",
            "path": rel,
            "mime": "audio/mp4",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")

    marker_dir = root / "cache" / "media" / ".pending-retention"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_path = marker_dir / f"{rid}__{cid}__{sha_a[:16]}.json"
    marker_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "resource_id": rid,
                "capture_id": cid,
                "name": "audio.m4a",
                "rel": rel,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": src_rel,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        # Target DB row for A ALREADY exists (triggers verified_existing / db_rows branches!).
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, rel, len(payload_a), sha_a),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, src_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": [],
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "audio.m4a",
                            "source_in_objects": False,
                            "source_rel": src_rel,
                        },
                    }
                ),
                aid,
            ),
        )
        conn.commit()

        # 1) complete_pending_retention_for_job must fail with schema_mismatch & keep marker/B.
        with pytest.raises(MediaRetentionError) as exc_info:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_a,
                expected_bytes=len(payload_a),
                expected_source_rel=src_rel,
            )
        assert exc_info.value.category == "schema_mismatch"
        assert marker_path.is_file()
        assert src_file.is_file() and src_file.read_bytes() == payload_b

        # 2) reconcile_pending_retention hits db_rows and must still skip & keep marker/B.
        assert reconcile_pending_retention(conn, root) == 0
        assert marker_path.is_file()
        assert src_file.is_file() and src_file.read_bytes() == payload_b

    # 3) AsrWorker.recover_interrupted() must NOT finalize action or wipe tmp-asr-<job_id>!
    worker = AsrWorker(service)
    assert worker.recover_interrupted() == 0
    assert tmp_dir.is_dir()
    assert src_file.is_file() and src_file.read_bytes() == payload_b
    assert marker_path.is_file()
    with service.catalog_connection() as conn:
        arow = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()
        assert arow is not None and arow["state"] == "running"
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, src_rel)
            ).fetchone()
            is not None
        )


def test_r13_b03_translation_redacts_signed_url_in_title_and_split_block_preserving_basis(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from siftark.extract.result import BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )

    rid = new_ulid()
    cid = new_ulid()
    original_title = (
        "Systems Design Notes（https://example.com/讲义（上）.pdf?sig=TRANS_TITLE_SECRET&exp=999）"
    )
    signed_body = "https://example.com/paper.pdf?sig=TRANS_SPLIT_BODY_SECRET&exp=555"
    p_prefix = "English technical overview " + (
        "a"
        * (
            BLOCK_CHAR_LIMIT
            - len("English technical overview ")
            - len("https://example.com/paper.pdf?sig=TRANS_SPLIT_")
        )
    )
    long_en = p_prefix + signed_body + " This architecture improves throughput by 10x."
    blocks, _dropped = finalize_blocks([RawBlock(text=long_en, kind="paragraph")])
    assert len(blocks) >= 2 and "BODY_SECRET&exp=555" in blocks[1].text

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r13b03', 'article', ?)",
            (rid, original_title),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r13b03', '2026-12-30T00:00:00.000Z', "
            "'public', 'full', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r13b03", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r13b03",
                    "resolved_page_url": "https://example.com/r13b03",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r13b03",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r13"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                if key == "title":
                    out[key] = text.replace("Systems Design Notes", "系统设计笔记")
                else:
                    translated = text.replace("English technical overview", "英文技术概览").replace(
                        "This architecture improves throughput by 10x.",
                        "该架构将吞吐量提升了 10x。",
                    )
                    if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                        translated = "中文译文：" + translated
                    out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    outcome = tr_mod.generate(
        service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm()
    )
    assert outcome == "completed"
    assert seen_users

    all_sent = "\n".join(seen_users)
    for secret in (
        "TRANS_TITLE_SECRET",
        "TRANS_SPLIT_",
        "BODY_SECRET",
        "exp=999",
        "exp=555",
    ):
        assert secret not in all_sent, f"Translation request leaked {secret}"

    first_req = json.loads(seen_users[0])
    assert first_req["文章标题"] == "Systems Design Notes（https://example.com/讲义（上）.pdf）"

    # Local version basis must still match original stored title!
    with service.catalog_connection() as conn:
        src_blocks = tr_mod.source_blocks(conn, cid)
        saved = tr_mod.read_translation(
            conn, service.cfg.library_root, rid, cid, original_title, src_blocks
        )
        assert saved is not None
        assert "系统设计笔记" in saved["title"]
        assert "该架构将吞吐量提升了 10x。" in saved["blocks"][1]["text"]


def test_r14_b01_and_s01_over_16_chunk_url_hybrid_vector_and_equal_len_long_paragraphs(
    monkeypatch, tmp_path: Path
) -> None:
    import asyncio

    from siftark.agent.tools import AgentTools
    from siftark.extract.result import BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.qa.answer import ask_library
    from siftark.search import hybrid as hybrid_mod
    from siftark.search.scope import SearchScope
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()

    # 1) 18-chunk (>16 chunks!) continuous URL: scheme in chunk 0, query secret in chunk 17.
    over16_url = (
        "https://example.com/"
        + ("a" * (BLOCK_CHAR_LIMIT * 17))
        + "?sig=OVER16_PRIVATE_VALUE&exp=999 超长十八块结论。"
    )
    # 2) 18-chunk pure Chinese paragraph (no URL anywhere; must NOT be deleted).
    over16_cn = ("正常长文段落内容" * ((BLOCK_CHAR_LIMIT * 17) // 8 + 20)) + "超长纯中文保留结论。"
    # 3) R14-S01: Two equal-length 4200-char independent paragraphs (both truncated_chars=200).
    eq_url = "https://example.com/eq?sig=EQ_PARA_SECRET"
    eq_para_1 = "甲" * (BLOCK_CHAR_LIMIT + 200 - len(eq_url) - 1) + " " + eq_url
    eq_para_2_head = "等长独立第二段正常中文开头"
    eq_para_2 = eq_para_2_head + ("乙" * (BLOCK_CHAR_LIMIT + 200 - len(eq_para_2_head)))
    assert len(eq_para_1) == len(eq_para_2) == BLOCK_CHAR_LIMIT + 200

    blocks, _dropped = finalize_blocks(
        [
            RawBlock(text=over16_url, kind="paragraph"),
            RawBlock(text=over16_cn, kind="paragraph"),
            RawBlock(text=eq_para_1, kind="paragraph"),
            RawBlock(text=eq_para_2, kind="paragraph"),
        ]
    )
    assert any("OVER16_PRIVATE_VALUE&exp=999" in b.text for b in blocks)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r14b01', 'article', '超长跨块验证')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r14b01', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r14b01", origins={"source"})
        conn.commit()
        doc_rows = conn.execute(
            "SELECT doc_id, ord, text FROM documents WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()

    doc_over16_tail = next(
        r["doc_id"] for r in doc_rows if "OVER16_PRIVATE_VALUE&exp=999" in r["text"]
    )
    doc_eq_para2 = next(r["doc_id"] for r in doc_rows if eq_para_2_head in r["text"])
    secrets = ("OVER16_PRIVATE_VALUE", "PRIVATE_VALUE", "exp=999", "EQ_PARA_SECRET")

    # 1) MCP search_library across all targets.
    mcp_srv = build_server(service)
    for query, must_contain in (
        ("超长十八块结论", "超长十八块结论"),
        ("超长纯中文保留结论", "超长纯中文保留结论"),
        (eq_para_2_head, eq_para_2_head),
    ):
        res = asyncio.run(mcp_srv.call_tool("search_library", {"query": query}))
        assert not res.is_error
        body = res.content[0].text
        assert must_contain in body
        for s in secrets:
            assert s not in body

    # 2) Vector-only hit via search_hybrid supplement path (R14-S02).
    monkeypatch.setattr(
        hybrid_mod, "query_vec", lambda _conn, _emb, _q, *, top_k=40: [(doc_over16_tail, 0.12)]
    )

    class DummyEmbedder:
        pass

    with service.catalog_connection() as conn:
        hyb = hybrid_mod.search_hybrid(
            conn,
            "语义补充查询词",
            embedder=DummyEmbedder(),  # type: ignore[arg-type]
            scope=SearchScope(capture_id=cid),
        )
        assert hyb.hits and hyb.hits[0].doc_id == doc_over16_tail
        assert "超长十八块结论" in hyb.hits[0].snippet
        for s in secrets:
            assert s not in hyb.hits[0].snippet

        # 3) Traditional QA ask_library model prompt.
        seen_prompts: list[str] = []

        class CaptureLlm:
            def caps(self) -> LlmCaps:
                return LlmCaps(
                    provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-qa-r14"
                )

            def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
                del system, timeout_s
                seen_prompts.append(user)
                return "根据原文给出结论。[来源1]"

        for q in ("超长十八块结论", "超长纯中文保留结论", eq_para_2_head):
            out = ask_library(conn, q, llm=CaptureLlm(), scope=SearchScope(capture_id=cid))
            assert out.evidence
        qa_all = "\n".join(seen_prompts)
        assert "超长十八块结论" in qa_all
        assert "超长纯中文保留结论" in qa_all
        assert eq_para_2_head in qa_all
        for s in secrets:
            assert s not in qa_all

        # 4) AgentTools read_source (offset=0 and non-zero offset inside OVER16_PRIVATE_VALUE).
        toolkit = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(capture_id=cid),
            resource_id=rid,
            web_research=False,
            workdir=tmp_path / "work",
        )
        tail_text = next(r["text"] for r in doc_rows if r["doc_id"] == doc_over16_tail)
        secret_offset = tail_text.index("OVER16_PRIVATE_VALUE") + 6
        r0 = json.dumps(
            asyncio.run(toolkit.read_source(doc_over16_tail, neighbors=0, offset=0)),
            ensure_ascii=False,
        )
        r_nz = json.dumps(
            asyncio.run(toolkit.read_source(doc_over16_tail, offset=secret_offset)),
            ensure_ascii=False,
        )
        for blob in (r0, r_nz):
            assert "超长十八块结论" in blob
            for s in (*secrets, "PRIVATE_VALUE", "VALUE", "exp=999"):
                assert s not in blob
        r_eq = json.dumps(
            asyncio.run(toolkit.read_source(doc_eq_para2, neighbors=1, offset=0)),
            ensure_ascii=False,
        )
        assert eq_para_2_head in r_eq
        assert "EQ_PARA_SECRET" not in r_eq


def test_r14_b02_markerless_fallback_source_in_objects_and_multi_marker_conflict(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import (
        MediaRetentionError,
        complete_pending_retention_for_job,
    )

    service = _make_service(tmp_path)
    root = service.cfg.library_root
    payload_a = b"expected-audio-A-r14b02"
    sha_a = hashlib.sha256(payload_a).hexdigest()
    payload_b = b"mutated-audio-B-must-never-be-wiped-r14b02"

    # Case A (R14-B02): NO marker, NO target DB row, expected_source_rel mutated to B,
    # while an alternate file in tmp-asr-<job_id> still holds matching A.
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R14B02001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    src_rel = f"cache/media/{rid}/tmp-asr-{job_id}/audio.m4a"
    src_file = root / src_rel
    src_file.write_bytes(payload_b)
    alt_file = tmp_dir / "alternate.m4a"
    alt_file.write_bytes(payload_a)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, src_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "missing": [],
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "audio.m4a",
                            "source_in_objects": False,
                            "source_rel": src_rel,
                        },
                    }
                ),
                aid,
            ),
        )
        conn.commit()

        with pytest.raises(MediaRetentionError) as exc_info:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id,
                resource_id=rid,
                capture_id=cid,
                expected_sha=sha_a,
                expected_bytes=len(payload_a),
                expected_source_rel=src_rel,
            )
        assert exc_info.value.category == "schema_mismatch"

    worker = AsrWorker(service)
    assert worker.recover_interrupted() == 0
    assert tmp_dir.is_dir()
    assert src_file.is_file() and src_file.read_bytes() == payload_b
    assert alt_file.is_file() and alt_file.read_bytes() == payload_a
    with service.catalog_connection() as conn:
        arow = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()
        assert arow is not None and arow["state"] == "partial"
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, src_rel)
            ).fetchone()
            is not None
        )

    # Case B (R14-S02): source_in_objects=True with 2 matching markers where marker 2 has
    # a mutated cache source -> raises schema_mismatch and preserves BOTH markers.
    rid2, cid2, job_id2, _aid2, tmp_dir2 = _seed_committed_asr_job(
        service,
        native_id="BV1R14B02002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    rel2 = f"captures/{cid2}/audio.m4a"
    (root / "objects" / rid2 / rel2).write_bytes(payload_a)
    good_src = tmp_dir2 / "good.m4a"
    good_src.write_bytes(payload_a)
    bad_src = tmp_dir2 / "bad.m4a"
    bad_src.write_bytes(payload_b)
    marker_dir = root / "cache" / "media" / ".pending-retention"
    marker_dir.mkdir(parents=True, exist_ok=True)
    m1 = marker_dir / f"{rid2}__{cid2}__1.json"
    m2 = marker_dir / f"{rid2}__{cid2}__2.json"
    m1.write_text(
        json.dumps(
            {
                "job_id": job_id2,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "audio.m4a",
                "rel": rel2,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": f"cache/media/{rid2}/tmp-asr-{job_id2}/good.m4a",
                "created_dest": False,
            }
        ),
        encoding="utf-8",
    )
    m2.write_text(
        json.dumps(
            {
                "job_id": job_id2,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "audio.m4a",
                "rel": rel2,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": f"cache/media/{rid2}/tmp-asr-{job_id2}/bad.m4a",
                "created_dest": False,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid2, rel2, len(payload_a), sha_a),
        )
        conn.commit()
        with pytest.raises(MediaRetentionError) as exc2:
            complete_pending_retention_for_job(
                conn,
                root,
                job_id=job_id2,
                resource_id=rid2,
                capture_id=cid2,
                expected_sha=sha_a,
                expected_bytes=len(payload_a),
                source_in_objects=True,
            )
        assert exc2.value.category == "schema_mismatch"
    assert m1.is_file() and m2.is_file()
    assert bad_src.is_file() and bad_src.read_bytes() == payload_b


def test_r14_b03_translation_redacts_scheme_split_table_cell_over16_url_and_title_credentials(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from siftark.extract.result import BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )

    rid = new_ulid()
    cid = new_ulid()
    # 1) English title with signed URL AND bare credentials (signature=..., api_key=...).
    original_title = (
        "Systems Architecture signature=R14_TITLE_SIG_VALUE api_key=R14_API_KEY_VALUE "
        "https://example.com/guide.pdf?sig=R14_TITLE_URL_SECRET"
    )
    # 2) Scheme-split paragraph ("https:" | "//example.com/doc?sig=R14_SCHEME_PRIVATE&exp=666").
    scheme_prefix = "Overview text " + (
        "x" * (BLOCK_CHAR_LIMIT - len("Overview text ") - len("https:"))
    )
    scheme_para = (
        scheme_prefix
        + "https://example.com/doc?sig=R14_SCHEME_PRIVATE&exp=666 "
        + "This protocol runs 2x faster."
    )
    # 3) Split table_row cell with signed URL cut mid-query across parts.
    cell0 = "MetricName"
    cell1_url = "https://example.com/cell?sig=R14_CELL_HEAD_R14_CELL_TAIL_SECRET&exp=444"
    cell1_pad = (
        BLOCK_CHAR_LIMIT - len(cell0) - 3 - len("https://example.com/cell?sig=R14_CELL_HEAD_")
    )
    cell1 = ("b" * cell1_pad) + cell1_url + " Cell metric improves by 5x."
    table_text = f"{cell0} | {cell1}"
    # 4) 18-chunk (>16-chunk) split URL in paragraph.
    over16_para = (
        "https://example.com/"
        + ("c" * (BLOCK_CHAR_LIMIT * 17))
        + "?sig=R14_OVER16_SECRET&exp=333 Final paragraph confirms 3x gain."
    )

    blocks, _dropped = finalize_blocks(
        [
            RawBlock(text=scheme_para, kind="paragraph"),
            RawBlock(text=table_text, kind="table_row", meta={"cells": [cell0, cell1]}),
            RawBlock(text=over16_para, kind="paragraph"),
        ]
    )
    assert any(b.text.startswith("//example.com/doc?sig=R14_SCHEME_PRIVATE") for b in blocks)
    assert any(
        b.kind == "table_row" and "R14_CELL_TAIL_SECRET" in (b.meta.get("cells") or ["", ""])[1]
        for b in blocks
    )
    assert any("R14_OVER16_SECRET&exp=333" in b.text for b in blocks)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r14b03', 'article', ?)",
            (rid, original_title),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r14b03', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r14b03", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r14b03",
                    "resolved_page_url": "https://example.com/r14b03",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r14b03",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r14"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r14"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Systems Architecture", "系统架构")
                    .replace("Overview text", "概览文本")
                    .replace("This protocol runs 2x faster.", "该协议运行速度提升 2x。")
                    .replace("MetricName", "指标名称")
                    .replace("Cell metric improves by 5x.", "单元格指标提升了 5x。")
                    .replace("Final paragraph confirms 3x gain.", "末段确认了 3x 增益。")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文内容：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    outcome = tr_mod.generate(
        service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm()
    )
    assert outcome == "completed"
    assert seen_users

    all_sent = "\n".join(seen_users)
    for secret in (
        "R14_TITLE_SIG_VALUE",
        "R14_API_KEY_VALUE",
        "R14_TITLE_URL_SECRET",
        "R14_SCHEME_PRIVATE",
        "exp=666",
        "R14_CELL_HEAD_",
        "R14_CELL_TAIL_SECRET",
        "exp=444",
        "R14_OVER16_SECRET",
        "exp=333",
    ):
        assert secret not in all_sent, f"Translation payload leaked {secret}"

    with service.catalog_connection() as conn:
        src_blocks = tr_mod.source_blocks(conn, cid)
        saved = tr_mod.read_translation(
            conn, service.cfg.library_root, rid, cid, original_title, src_blocks
        )
        assert saved is not None
        assert "系统架构" in saved["title"]


def test_r15_b01_code_block_8000_partial_64kb_truncation_and_exact_secret_offset(
    tmp_path: Path,
) -> None:
    import asyncio

    from siftark.agent.tools import AgentTools
    from siftark.extract.result import CODE_BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.qa.answer import ask_library
    from siftark.search.scope import SearchScope
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()

    # 10 x 8,000-char code block:
    # Chunks 1..8 back from chunk 9 consume 64,000 chars, leaving 1,536 chars in the 65,536 buffer,
    # so chunk 0 (the 9th chunk back) has its first 6,464 chars truncated into partial_head!
    # Put https:// right inside those first 6,464 chars of chunk 0, and query secret in chunk 9.
    url_in_partial_head = (
        "prefix_text "
        + "https://example.com/"
        + ("z" * (CODE_BLOCK_CHAR_LIMIT * 9 - len("prefix_text https://example.com/")))
        + "?sig=CODE_64K_SECRET&exp=919 代码块六十四K结论。"
    )
    # Also test a scheme sitting RIGHT on the 65,536-byte truncation seam!
    seam_pad = CODE_BLOCK_CHAR_LIMIT * 9 - 65_536 - 4  # puts "http" in partial_head, "s://" in buf
    url_on_seam = (
        ("p" * (seam_pad - 1))
        + " "
        + "https://example.com/"
        + ("q" * (65_536 - len("s://example.com/")))
        + "?sig=SEAM_64K_SECRET&exp=929 接缝边界结论。"
    )

    blocks, _dropped = finalize_blocks(
        [
            RawBlock(text=url_in_partial_head, kind="code_block", is_code=True),
            RawBlock(text=url_on_seam, kind="code_block", is_code=True),
        ]
    )
    assert any("CODE_64K_SECRET&exp=919" in b.text for b in blocks)
    assert any("SEAM_64K_SECRET&exp=929" in b.text for b in blocks)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r15b01', 'article', '代码块64K脱敏验证')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r15b01', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r15b01", origins={"source"})
        conn.commit()
        doc_rows = conn.execute(
            "SELECT doc_id, ord, text FROM documents WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()

    doc_code_tail = next(r for r in doc_rows if "CODE_64K_SECRET&exp=919" in r["text"])
    doc_seam_tail = next(r for r in doc_rows if "SEAM_64K_SECRET&exp=929" in r["text"])
    secrets = ("CODE_64K_SECRET", "64K_SECRET", "exp=919", "SEAM_64K_SECRET", "exp=929")

    mcp_srv = build_server(service)
    for query in ("代码块六十四K结论", "接缝边界结论"):
        res = asyncio.run(mcp_srv.call_tool("search_library", {"query": query}))
        assert not res.is_error
        txt = res.content[0].text
        assert query in txt
        for s in secrets:
            assert s not in txt

    seen_prompts: list[str] = []

    class CaptureLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-qa-r15"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_prompts.append(user)
            return "依据代码块结论。[来源1]"

    with service.catalog_connection() as conn:
        for query, expected_doc_id in (
            ("代码块六十四K结论", doc_code_tail["doc_id"]),
            ("接缝边界结论", doc_seam_tail["doc_id"]),
        ):
            out = ask_library(conn, query, llm=CaptureLlm(), scope=SearchScope(capture_id=cid))
            assert any(
                span.doc_id == expected_doc_id and query in span.text for span in out.evidence
            ), f"QA evidence missed target doc/prose for {query}"
            for span in out.evidence:
                for s in secrets:
                    assert s not in span.text
        qa_text = "\n".join(seen_prompts)
        assert "代码块六十四K结论" in qa_text and "接缝边界结论" in qa_text
        for s in secrets:
            assert s not in qa_text

        toolkit = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(capture_id=cid),
            resource_id=rid,
            web_research=False,
            workdir=tmp_path / "work",
        )
        for row_item, marker_tok, expected_phrase in (
            (doc_code_tail, "CODE_64K_SECRET", "代码块六十四K结论"),
            (doc_seam_tail, "SEAM_64K_SECRET", "接缝边界结论"),
        ):
            off = row_item["text"].index(marker_tok) + 5
            blob0 = json.dumps(
                asyncio.run(toolkit.read_source(row_item["doc_id"], neighbors=0, offset=0)),
                ensure_ascii=False,
            )
            blob_nz = json.dumps(
                asyncio.run(toolkit.read_source(row_item["doc_id"], offset=off)),
                ensure_ascii=False,
            )
            for blob in (blob0, blob_nz):
                assert expected_phrase in blob
                for s in secrets:
                    assert s not in blob


def test_r15_b02_worker_reconcile_preserves_multi_marker_group_and_legacy_none_job_marker(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import reconcile_pending_retention

    service = _make_service(tmp_path)
    root = service.cfg.library_root
    payload_a = b"retained-audio-A-r15b02"
    sha_a = hashlib.sha256(payload_a).hexdigest()
    payload_b = b"mutated-audio-B-r15b02-must-survive"

    # Case 1: Full AsrWorker.recover_interrupted() with 2 markers for the same job:
    # m1 points to intact good.m4a (manifest already declares rel, NO target DB row yet),
    # m2 points to mutated bad.m4a (payload_b). Neither m1 nor m2 may be reconciled or deleted!
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R15B02001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    rel = f"captures/{cid}/audio.m4a"
    dest_file = root / "objects" / rid / rel
    dest_file.write_bytes(payload_a)
    manifest_path = root / "objects" / rid / "manifest.json"
    mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
    mdoc["artifacts"].append(
        {
            "kind": "audio",
            "path": rel,
            "mime": "audio/mp4",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")

    good_rel = f"cache/media/{rid}/tmp-asr-{job_id}/good.m4a"
    bad_rel = f"cache/media/{rid}/tmp-asr-{job_id}/bad.m4a"
    (root / good_rel).write_bytes(payload_a)
    (root / bad_rel).write_bytes(payload_b)

    marker_dir = root / "cache" / "media" / ".pending-retention"
    marker_dir.mkdir(parents=True, exist_ok=True)
    m1 = marker_dir / f"{rid}__{cid}__1.json"
    m2 = marker_dir / f"{rid}__{cid}__2.json"
    for mp, srel in ((m1, good_rel), (m2, bad_rel)):
        mp.write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "resource_id": rid,
                    "capture_id": cid,
                    "name": "audio.m4a",
                    "rel": rel,
                    "kind": "audio",
                    "mime": "audio/mp4",
                    "bytes": len(payload_a),
                    "sha256": sha_a,
                    "src_rel": srel,
                    "created_dest": True,
                }
            ),
            encoding="utf-8",
        )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, good_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid, bad_rel, len(payload_a), sha_a),
        )
        conn.commit()

    # Run FULL AsrWorker.recover_interrupted() (exercises complete_pending_retention_for_job
    # AND _sweep_orphan_asr_media -> reconcile_pending_retention!).
    worker = AsrWorker(service)
    assert worker.recover_interrupted() == 0
    assert m1.is_file() and m2.is_file()
    assert tmp_dir.is_dir()
    assert (root / good_rel).is_file() and (root / good_rel).read_bytes() == payload_a
    assert (root / bad_rel).is_file() and (root / bad_rel).read_bytes() == payload_b
    with service.catalog_connection() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, rel)
            ).fetchone()
            is None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, good_rel)
            ).fetchone()
            is not None
        )
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path=?", (cid, bad_rel)
            ).fetchone()
            is not None
        )
        arow = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid,)
        ).fetchone()
        assert arow is not None and arow["state"] == "partial"

    # Case 2 (R16-B01): Legacy transcript_committed event WITHOUT expected_audio, legacy marker
    # with job_id=None and created_dest=True, dest holds the ONLY surviving copy of audio A,
    # and the fixture's ORIGINAL temp audio file was mutated in-place to payload_b!
    rid2, cid2, job_id2, aid2, tmp_dir2 = _seed_committed_asr_job(
        service,
        native_id="BV1R15B02002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    rel2 = f"captures/{cid2}/legacy.m4a"
    dest2 = root / "objects" / rid2 / rel2
    dest2.write_bytes(payload_a)
    # Mutate the fixture's actual seeded temp file (no extra copy of A in tmp_dir2!).
    seeded_files = list(tmp_dir2.iterdir())
    assert len(seeded_files) == 1
    seeded_src = seeded_files[0]
    seeded_src.write_bytes(payload_b)
    legacy_src_rel = seeded_src.relative_to(root).as_posix()
    m_legacy = marker_dir / f"{rid2}__{cid2}__legacy.json"
    m_legacy.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "legacy.m4a",
                "rel": rel2,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": legacy_src_rel,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        # Remove expected_audio from transcript_committed to match legacy v0.11/pre-digest events!
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root) == 0
    assert dest2.is_file() and dest2.read_bytes() == payload_a
    assert m_legacy.is_file()
    assert tmp_dir2.is_dir() and seeded_src.read_bytes() == payload_b
    assert worker.recover_interrupted() == 0
    assert dest2.is_file() and dest2.read_bytes() == payload_a
    assert m_legacy.is_file()
    assert tmp_dir2.is_dir() and seeded_src.read_bytes() == payload_b
    with service.catalog_connection() as conn:
        # Must NOT have registered mutated B as retained audio or completed the action!
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'", (cid2,)
            ).fetchone()
            is None
        )
        arow2 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
        ).fetchone()
        assert arow2 is not None and arow2["state"] == "partial"


def test_r15_b03_and_b04_bare_api_token_in_title_and_cookie_url_overlap_in_translation(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from siftark.export.public_text import safe_excerpt, safe_text
    from siftark.extract.result import RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    bare_sk = "sk-liveSecretToken1234567890"
    bare_ghp = "ghp_1234567890abcdefghij123456"
    # Direct unit verification of safe_text / safe_excerpt on bare API tokens (R15-B03).
    assert bare_sk not in safe_text(f"Title with {bare_sk} and {bare_ghp}")
    assert bare_ghp not in safe_text(f"Title with {bare_sk} and {bare_ghp}")
    ex_src = f"prefix {bare_sk} middle {bare_ghp} suffix"
    assert bare_sk not in safe_excerpt(ex_src, 0, len(ex_src))
    assert bare_ghp not in safe_excerpt(ex_src, 0, len(ex_src))
    # Cross-boundary slice inside bare API token must not leak its tail either!
    sk_mid = ex_src.index(bare_sk) + 5
    assert "SecretToken1234567890" not in safe_excerpt(ex_src, sk_mid, len(ex_src))

    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )

    rid = new_ulid()
    cid = new_ulid()
    original_title = f"Release Guide {bare_sk} {bare_ghp}"
    body_para = (
        "When testing proxies, inspect the header below.\n"
        "Cookie: next=https://example.com/cb?sig=COOKIE_URL_SECRET; "
        "sid=COOKIE_SID_SECRET_VALUE\n"
        "Also rotate token sk-bodySecretToken1234567890 for 2x safety."
    )
    blocks, _dropped = finalize_blocks([RawBlock(text=body_para, kind="paragraph")])

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r15b03', 'article', ?)",
            (rid, original_title),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r15b03', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r15b03", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r15b03",
                    "resolved_page_url": "https://example.com/r15b03",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r15b03",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r15"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r15"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Release Guide", "发布指南")
                    .replace(
                        "When testing proxies, inspect the header below.",
                        "测试代理时请检查下方请求头。",
                    )
                    .replace("Also rotate token", "同时轮换令牌")
                    .replace("for 2x safety.", "以获得 2x 安全性。")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文译文：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    outcome = tr_mod.generate(
        service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm()
    )
    assert outcome == "completed"
    assert seen_users

    all_sent = "\n".join(seen_users)
    for secret in (
        bare_sk,
        bare_ghp,
        "COOKIE_URL_SECRET",
        "COOKIE_SID_SECRET_VALUE",
        "sk-bodySecretToken1234567890",
    ):
        assert secret not in all_sent, f"Translation payload leaked {secret}"

    with service.catalog_connection() as conn:
        src_blocks = tr_mod.source_blocks(conn, cid)
        saved = tr_mod.read_translation(
            conn, service.cfg.library_root, rid, cid, original_title, src_blocks
        )
        assert saved is not None
        assert "发布指南" in saved["title"]


def test_r16_b02_b03_b04_mcp_cli_lists_cjk_adjacent_tokens_and_full_session_id_redaction(
    capsys, tmp_path: Path
) -> None:
    import asyncio
    from dataclasses import replace

    from siftark.application.capabilities.resources import list_resources as cap_list_resources
    from siftark.export.public_text import safe_excerpt, safe_text
    from siftark.extract.result import RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    cjk_sk = "sk-cjkAdjacentToken1234567890"
    cjk_ghp = "ghp_cjkAdjacentGitHubToken123456"
    sess_val = "SESS_SECRET_VAL_9988"
    sess_dash_val = "SESS_DASH_SECRET_7766"

    # 1) R16-B03 + R16-B04 direct checks: CJK-adjacent tokens & session_id/session-id & mid-slice!
    cjk_line = f"请使用{cjk_sk}和{cjk_ghp}完成配置"
    cleaned_cjk = safe_text(cjk_line)
    assert cjk_sk not in cleaned_cjk and cjk_ghp not in cleaned_cjk
    assert "请使用" in cleaned_cjk and "完成配置" in cleaned_cjk

    sk_mid = cjk_line.index(cjk_sk) + 5
    ex_sk_mid = safe_excerpt(cjk_line, sk_mid, len(cjk_line))
    assert "AdjacentToken1234567890" not in ex_sk_mid and "完成配置" in ex_sk_mid

    sess_line = f"Config session_id={sess_val} and session-id={sess_dash_val} end."
    assert sess_val not in safe_text(sess_line)
    assert sess_dash_val not in safe_text(sess_line)
    sess_mid = sess_line.index(sess_val) + 4
    assert "SECRET_VAL_9988" not in safe_excerpt(sess_line, sess_mid, len(sess_line))

    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )

    rid = new_ulid()
    cid = new_ulid()
    # Title/title_override/author with NO http:// URL, containing bare tokens + session_id!
    title_no_url = f"请使用{cjk_sk} Guide session_id={sess_val}"
    override_no_url = f"个人标题{cjk_ghp} session-id={sess_dash_val}"
    author_no_url = f"作者{cjk_sk}"
    body_en = (
        f"Run deployment with 请使用{cjk_sk} and {cjk_ghp}.\n"
        f"Keep session_id={sess_val} and session-id={sess_dash_val} private for 2x security."
    )
    blocks, _dropped = finalize_blocks([RawBlock(text=body_en, kind="paragraph")])

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title, author) "
            "VALUES (?, 'web', 'https://example.com/r16b02', 'article', ?, ?)",
            (rid, title_no_url, author_no_url),
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, title_override) VALUES (?, ?)",
            (rid, override_no_url),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r16b02', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r16b02", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r16b02",
                    "resolved_page_url": "https://example.com/r16b02",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r16b02",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r16"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    secrets = (cjk_sk, cjk_ghp, sess_val, sess_dash_val)

    # 2) R16-B02: MCP list_resources, MCP get_resource_details, and CLI/capability list_resources!
    mcp_srv = build_server(service)
    r_list = asyncio.run(mcp_srv.call_tool("list_resources", {}))
    assert not r_list.is_error
    r_det = asyncio.run(mcp_srv.call_tool("get_resource_details", {"resource_id": rid}))
    assert not r_det.is_error
    from siftark.cli.app import main as cli_main

    with service.catalog_connection() as conn:
        cap_list = cap_list_resources(conn, library_root=service.cfg.library_root)
    capsys.readouterr()
    cli_rc = cli_main(["resources", "list", "--json", "--root", str(service.cfg.library_root)])
    assert cli_rc == 0
    cli_out = capsys.readouterr().out
    for label, payload in (
        ("mcp.list_resources", r_list.content[0].text),
        ("mcp.get_resource_details", r_det.content[0].text),
        ("cap.list_resources", json.dumps(cap_list, ensure_ascii=False)),
        ("cli.resources.list", cli_out),
    ):
        assert rid in payload, f"{label} did not include test resource"
        for s in secrets:
            assert s not in payload, f"{label} leaked {s}"

    # 3) R16-B03 + R16-B04: Translation payload redacts CJK-adjacent tokens & session_id/session-id!
    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r16"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Guide", "指南")
                    .replace("Run deployment with", "运行部署，使用")
                    .replace("Keep", "保持")
                    .replace("private for 2x security.", "私密以获得 2x 安全性。")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文译文：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    outcome = tr_mod.generate(
        service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm()
    )
    assert outcome == "completed" and seen_users
    sent_all = "\n".join(seen_users)
    for s in secrets:
        assert s not in sent_all, f"Translation payload leaked {s}"
    with service.catalog_connection() as conn:
        src_blocks = tr_mod.source_blocks(conn, cid)
        saved = tr_mod.read_translation(
            conn, service.cfg.library_root, rid, cid, title_no_url, src_blocks
        )
        assert saved is not None


def test_r16_b05_nested_url_in_64kb_lookback_preserves_outer_query_state(
    tmp_path: Path,
) -> None:
    import asyncio

    from siftark.agent.tools import AgentTools
    from siftark.extract.result import CODE_BLOCK_CHAR_LIMIT, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.qa.answer import ask_library
    from siftark.search.scope import SearchScope
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    service = _make_service(tmp_path)
    rid = new_ulid()
    cid = new_ulid()

    # Case 1: Both outer ?next= and inner https:// sit inside partial_head (>65,536 chars back),
    # followed by >65,536 chars of continuous path and &sig=NESTED_64K_SECRET&exp=919!
    nested_partial = (
        "prefix "
        "https://outer.example/?next=https://inner.example/"
        + (
            "z"
            * (
                CODE_BLOCK_CHAR_LIMIT * 9
                - len("prefix https://outer.example/?next=https://inner.example/")
            )
        )
        + "&sig=NESTED_64K_SECRET&exp=919 嵌套外层查询结论。"
    )
    # Case 2: Outer https://outer.example/?next= is in chunk 0, inner https://inner.example/ is
    # in chunk 1 (cross-chunk nested URL!), followed by >65,536 chars and &sig=CROSS_NESTED_SECRET!
    outer_head = "https://outer.example/?next="
    cross_nested = (
        outer_head
        + ("a" * (CODE_BLOCK_CHAR_LIMIT - len(outer_head)))
        + "https://inner.example/"
        + ("b" * (CODE_BLOCK_CHAR_LIMIT * 9 - len("https://inner.example/")))
        + "&sig=CROSS_NESTED_SECRET&exp=939 跨块嵌套结论。"
    )

    blocks, _dropped = finalize_blocks(
        [
            RawBlock(text=nested_partial, kind="code_block", is_code=True),
            RawBlock(text=cross_nested, kind="code_block", is_code=True),
        ]
    )
    assert any("NESTED_64K_SECRET&exp=919" in b.text for b in blocks)
    assert any("CROSS_NESTED_SECRET&exp=939" in b.text for b in blocks)

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r16b05', 'article', '嵌套URL回溯验证')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r16b05', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r16b05", origins={"source"})
        conn.commit()
        doc_rows = conn.execute(
            "SELECT doc_id, ord, text FROM documents WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()

    doc_nested = next(r for r in doc_rows if "NESTED_64K_SECRET&exp=919" in r["text"])
    doc_cross = next(r for r in doc_rows if "CROSS_NESTED_SECRET&exp=939" in r["text"])
    secrets = (
        "NESTED_64K_SECRET",
        "64K_SECRET",
        "exp=919",
        "CROSS_NESTED_SECRET",
        "NESTED_SECRET",
        "exp=939",
    )

    mcp_srv = build_server(service)
    for query in ("嵌套外层查询结论", "跨块嵌套结论"):
        res = asyncio.run(mcp_srv.call_tool("search_library", {"query": query}))
        assert not res.is_error
        body = res.content[0].text
        assert query in body
        for s in secrets:
            assert s not in body

    seen_prompts: list[str] = []

    class CaptureLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-qa-r16"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_prompts.append(user)
            return "依据证据得出结论。[来源1]"

    with service.catalog_connection() as conn:
        for query, expected_doc in (
            ("嵌套外层查询结论", doc_nested["doc_id"]),
            ("跨块嵌套结论", doc_cross["doc_id"]),
        ):
            out = ask_library(conn, query, llm=CaptureLlm(), scope=SearchScope(capture_id=cid))
            assert any(span.doc_id == expected_doc and query in span.text for span in out.evidence)
            for span in out.evidence:
                for s in secrets:
                    assert s not in span.text
        qa_all = "\n".join(seen_prompts)
        for s in secrets:
            assert s not in qa_all

        toolkit = AgentTools(
            conn,
            library_root=service.cfg.library_root,
            policy=service.policy,
            scope=SearchScope(capture_id=cid),
            resource_id=rid,
            web_research=False,
            workdir=tmp_path / "work",
        )
        for row_item, tok, expected_phrase in (
            (doc_nested, "NESTED_64K_SECRET", "嵌套外层查询结论"),
            (doc_cross, "CROSS_NESTED_SECRET", "跨块嵌套结论"),
        ):
            off = row_item["text"].index(tok) + 6
            for blob in (
                json.dumps(
                    asyncio.run(toolkit.read_source(row_item["doc_id"], neighbors=0, offset=0)),
                    ensure_ascii=False,
                ),
                json.dumps(
                    asyncio.run(toolkit.read_source(row_item["doc_id"], offset=off)),
                    ensure_ascii=False,
                ),
            ):
                assert expected_phrase in blob
                for s in secrets:
                    assert s not in blob


def test_r17_b01_s01_multiple_legacy_markers_ambiguous_digests_both_orderings(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import (
        _PENDING_RETENTION_DIR,
        has_pending_retention_marker_for_job,
        reconcile_pending_retention,
    )

    # R17-S01: Directly lock has_pending_retention_marker_for_job(expected_sha=None)
    # on legacy job_id=None markers so removing that branch fails explicitly.
    probe_root = tmp_path / "probe_s01"
    probe_dir = probe_root / _PENDING_RETENTION_DIR
    probe_dir.mkdir(parents=True, exist_ok=True)
    probe_marker = probe_dir / "legacy_probe.json"
    probe_marker.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": "res_s01",
                "capture_id": "cap_s01",
                "name": "legacy.m4a",
                "rel": "captures/cap_s01/legacy.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": 12,
                "sha256": "a" * 64,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    assert (
        has_pending_retention_marker_for_job(
            probe_root, resource_id="res_s01", job_id="job_other", capture_id="cap_s01"
        )
        is True
    )
    probe_marker.unlink()
    assert (
        has_pending_retention_marker_for_job(
            probe_root, resource_id="res_s01", job_id="job_other", capture_id="cap_s01"
        )
        is False
    )

    # R17-B01: Two legacy job_id=None markers with different digests A & B and no
    # expected_audio in transcript_committed must NEVER settle A and delete B's temp dir,
    # regardless of marker filename sort order (A-before-B or B-before-A).
    payload_a = b"legacy-audio-digest-A-payload-bytes" * 4
    payload_b = b"legacy-audio-digest-B-different-bytes" * 5
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()
    assert sha_a != sha_b

    for tag, (name_a, name_b) in (
        ("a_first", ("01_legacy_a.json", "02_legacy_b.json")),
        ("b_first", ("99_legacy_a.json", "00_legacy_b.json")),
    ):
        case_dir = tmp_path / tag
        case_dir.mkdir(parents=True, exist_ok=True)
        service = _make_service(case_dir)
        root = service.cfg.library_root
        worker = AsrWorker(service)
        rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
            service,
            native_id=f"BV1R17B01{tag[:3].upper()}",
            job_state="retryable_failure",
            action_state="partial",
            action_error="internal_error",
            payload=payload_b,
        )
        cap_dir = root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        dest_a = cap_dir / "legacy_a.m4a"
        dest_a.write_bytes(payload_a)

        seeded_files = sorted(p for p in tmp_dir.iterdir() if p.is_file())
        assert len(seeded_files) == 1
        src_b = seeded_files[0]
        assert src_b.read_bytes() == payload_b
        src_b_rel = src_b.relative_to(root).as_posix()

        marker_dir = root / _PENDING_RETENTION_DIR
        marker_dir.mkdir(parents=True, exist_ok=True)
        marker_a = marker_dir / name_a
        marker_b = marker_dir / name_b
        marker_a.write_text(
            json.dumps(
                {
                    "job_id": None,
                    "resource_id": rid,
                    "capture_id": cid,
                    "name": "legacy_a.m4a",
                    "rel": f"captures/{cid}/legacy_a.m4a",
                    "kind": "audio",
                    "mime": "audio/mp4",
                    "bytes": len(payload_a),
                    "sha256": sha_a,
                    "src_rel": None,
                    "created_dest": True,
                }
            ),
            encoding="utf-8",
        )
        marker_b.write_text(
            json.dumps(
                {
                    "job_id": None,
                    "resource_id": rid,
                    "capture_id": cid,
                    "name": "legacy_b.m4a",
                    "rel": f"captures/{cid}/legacy_b.m4a",
                    "kind": "audio",
                    "mime": "audio/mp4",
                    "bytes": len(payload_b),
                    "sha256": sha_b,
                    "src_rel": src_b_rel,
                    "created_dest": True,
                }
            ),
            encoding="utf-8",
        )
        with service.catalog_connection() as conn:
            conn.execute(
                "UPDATE action_events SET detail_json=? "
                "WHERE action_id=? AND event_type='transcript_committed'",
                (json.dumps({"documents_n": 1, "keep_audio": True}), aid),
            )
            conn.commit()
            assert reconcile_pending_retention(conn, root) == 0

        assert worker.recover_interrupted() == 0
        assert marker_a.is_file() and marker_b.is_file()
        assert dest_a.is_file() and dest_a.read_bytes() == payload_a
        assert tmp_dir.is_dir() and src_b.is_file() and src_b.read_bytes() == payload_b
        with service.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                    (cid,),
                ).fetchone()
                is None
            )
            arow = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid,)
            ).fetchone()
            assert arow is not None and arow["state"] == "partial"


def test_r17_b02_encoded_bare_api_secrets_and_cjk_punctuation_adjacent_encoded_credentials(
    tmp_path: Path,
) -> None:
    import asyncio
    from dataclasses import replace

    from siftark.export.public_text import credential_spans, safe_excerpt, safe_text
    from siftark.export.redact import encoded_credential_spans, find_leaks, redact_string
    from siftark.extract.result import RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    enc_sk = "sk%2DencodedLiveSecret1234567890"
    enc_ghp = "ghp%5FencodedGitHubSecret1234567890"
    enc_dbl_sk = "sk%252DdoubleEncodedSecret1234567890"
    enc_sess = "session%5Fid=ENC_SESS_SECRET_8844"
    enc_sess_q = 'session%5Fid="ENC_QUOTED_SECRET 7733"'
    sample = f"配置，{enc_sess}，请用{enc_sk}与{enc_ghp}以及{enc_dbl_sk}，另附，{enc_sess_q}。"

    leaks = (
        "encodedLiveSecret1234567890",
        "encodedGitHubSecret1234567890",
        "doubleEncodedSecret1234567890",
        "ENC_SESS_SECRET_8844",
        "ENC_QUOTED_SECRET",
        "7733",
    )

    assert len(encoded_credential_spans(sample)) == 5
    assert len(credential_spans(sample)) >= 5
    assert find_leaks(sample) != []
    red = redact_string(sample)
    assert find_leaks(red) == []
    cleaned = safe_text(sample)
    assert "配置，" in cleaned and "请用" in cleaned and cleaned.endswith("。")
    for leak in leaks:
        assert leak not in red
        assert leak not in cleaned

    # Non-zero offset slices starting inside each encoded secret must never leak the tail.
    for tok, tail in (
        (enc_sk, "LiveSecret1234567890"),
        (enc_ghp, "GitHubSecret1234567890"),
        (enc_dbl_sk, "EncodedSecret1234567890"),
        (enc_sess, "SESS_SECRET_8844"),
        (enc_sess_q, "QUOTED_SECRET"),
    ):
        off = sample.index(tok) + 6
        sliced = safe_excerpt(sample, off, len(sample))
        assert tail not in sliced, f"safe_excerpt leaked {tail!r}: {sliced!r}"

    # Verify across MCP resource title, search excerpt, and translation model payload.
    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    rid = new_ulid()
    cid = new_ulid()
    title_raw = f"指南，{enc_sess}，请用{enc_sk}完成"
    body_raw = (
        f"Configure the proxy cleanly. 配置，{enc_sess}，请用{enc_sk}与{enc_ghp}检索锚点短语。\n"
        f"Keep {enc_sess_q} private for 2x safety."
    )
    blocks, _dropped = finalize_blocks([RawBlock(text=body_raw, kind="paragraph")])
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r17b02', 'article', ?)",
            (rid, title_raw),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r17b02', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r17b02", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r17b02",
                    "resolved_page_url": "https://example.com/r17b02",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r17b02",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r17b02"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    mcp_srv = build_server(service)
    r_list = asyncio.run(mcp_srv.call_tool("list_resources", {}))
    r_det = asyncio.run(mcp_srv.call_tool("get_resource_details", {"resource_id": rid}))
    r_search = asyncio.run(mcp_srv.call_tool("search_library", {"query": "检索锚点短语"}))
    assert not r_list.is_error and not r_det.is_error and not r_search.is_error
    for label, blob in (
        ("mcp.list_resources", r_list.content[0].text),
        ("mcp.get_resource_details", r_det.content[0].text),
        ("mcp.search_library", r_search.content[0].text),
    ):
        for leak in leaks:
            assert leak not in blob, f"{label} leaked {leak}"
    assert "检索锚点短语" in r_search.content[0].text

    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r17b02"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Configure the proxy cleanly.", "清晰配置代理。")
                    .replace("Keep", "保持")
                    .replace("private for 2x safety.", "私密以获得 2x 安全性。")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文译文：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    assert (
        tr_mod.generate(service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm())
        == "completed"
    )
    assert seen_users
    sent_all = "\n".join(seen_users)
    for leak in leaks:
        assert leak not in sent_all, f"Translation payload leaked {leak}"


def test_r17_b03_split_group_quoted_credential_in_translation_and_evidence(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from siftark.catalog.evidence import safe_document_excerpt, safe_document_text
    from siftark.extract.result import RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    # Build a long English paragraph (>4000 chars) whose quoted session_id splits across chunks
    # at a space (chunk 0 holds key + opening quote + PART_ONE, chunk 1 holds PART_TWO + quote),
    # plus a hard-cut quoted session_id whose closing quote lands at index 0 of chunk 1,
    # plus a split table_row cell with a cross-chunk quoted session_id!
    para_secret_1 = "SPLIT_PARA_SECRET_ONE"
    para_secret_2 = "SPLIT_PARA_SECRET_TWO"
    para_cred = f'session_id="{para_secret_1} {para_secret_2}"'
    para_head_len = 4000 - len(f' Use session_id="{para_secret_1} ')
    para_prefix = ("Alpha beta gamma delta sentence for translation testing. " * 80)[:para_head_len]
    # Ensure boundary falls strictly between para_secret_1 and para_secret_2!
    para_text = (
        f"{para_prefix} Use {para_cred} before calling the remote API endpoint. "
        "Always verify signatures and preserve audit logs."
    )

    hard_secret = "HARDCUT_QUOTE_SECRET_VALUE"
    hard_cred = f'session_id="{hard_secret}"'
    hard_prefix = "A" * (4000 - len(hard_cred) + 1)
    # Chunk 0 ends right before closing quote '"'; chunk 1 starts with '"' + English text.
    hard_text = f"{hard_prefix}{hard_cred} Verify audit trail after rotation."

    tbl_secret_1 = "SPLIT_TBL_SECRET_ONE"
    tbl_secret_2 = "SPLIT_TBL_SECRET_TWO"
    tbl_cred = f'session_id="{tbl_secret_1} {tbl_secret_2}"'
    tbl_cell0 = "AuthHeader"
    tbl_head_len = 4000 - len(f"{tbl_cell0} | ") - len(f' Set session_id="{tbl_secret_1} ')
    tbl_cell1_prefix = ("Table column documentation prose for proxy rotation. " * 85)[:tbl_head_len]
    tbl_cell1 = f"{tbl_cell1_prefix} Set {tbl_cred} in staging environment."
    tbl_text = f"{tbl_cell0} | {tbl_cell1}"

    blocks, dropped = finalize_blocks(
        [
            RawBlock(text=para_text, kind="paragraph"),
            RawBlock(text=hard_text, kind="paragraph"),
            RawBlock(text=tbl_text, kind="table_row", meta={"cells": [tbl_cell0, tbl_cell1]}),
        ]
    )
    assert dropped == 0

    para_chunks = [b for b in blocks if b.meta.get("split_group") == 0]
    hard_chunks = [b for b in blocks if b.meta.get("split_group") == 1]
    tbl_chunks = [b for b in blocks if b.meta.get("split_group") == 2]
    assert len(para_chunks) == 2
    assert para_secret_1 in para_chunks[0].text and para_secret_2 not in para_chunks[0].text
    assert para_secret_2 in para_chunks[1].text
    assert len(hard_chunks) == 2
    assert hard_chunks[0].text.endswith(hard_secret)
    assert hard_chunks[1].text.startswith('"')
    assert len(tbl_chunks) == 2
    assert tbl_secret_1 in tbl_chunks[0].meta["cells"][1]
    assert tbl_secret_2 not in tbl_chunks[0].meta["cells"][1]
    assert tbl_secret_2 in tbl_chunks[1].meta["cells"][1]

    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    rid = new_ulid()
    cid = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r17b03', 'article', 'Split Cred Guide')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r17b03', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r17b03", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r17b03",
                    "resolved_page_url": "https://example.com/r17b03",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r17b03",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        # Also verify cross-chunk DB evidence sanitization catches split quoted secrets.
        doc_rows = conn.execute(
            "SELECT doc_id, capture_id, ord, kind, origin, derivation_id, text, meta "
            "FROM documents WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()
        all_secrets = (
            para_secret_1,
            para_secret_2,
            hard_secret,
            tbl_secret_1,
            tbl_secret_2,
        )
        for row_item in doc_rows:
            sanitized_full = safe_document_text(conn, row_item, service.cfg.library_root)
            sanitized_mid = safe_document_excerpt(
                conn, row_item, 0, len(row_item["text"]), service.cfg.library_root
            )
            for secret in all_secrets:
                assert secret not in sanitized_full
                assert secret not in sanitized_mid

        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r17b03"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    seen_requests: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r17b03"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_requests.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Split Cred Guide", "分块凭证指南")
                    .replace(
                        "Alpha beta gamma delta sentence for translation testing.",
                        "用于翻译测试的示例语句。",
                    )
                    .replace(
                        "before calling the remote API endpoint.",
                        "在调用远端接口前。",
                    )
                    .replace(
                        "Always verify signatures and preserve audit logs.",
                        "务必核验签名并保留审计日志。",
                    )
                    .replace(
                        "Verify audit trail after rotation.",
                        "轮换后核验审计记录。",
                    )
                    .replace(
                        "Table column documentation prose for proxy rotation.",
                        "表格列代理轮换说明文字。",
                    )
                    .replace("in staging environment.", "在预发环境中。")
                    .replace("AuthHeader", "鉴权头")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文译文：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    assert (
        tr_mod.generate(service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm())
        == "completed"
    )
    assert seen_requests
    for req_payload in seen_requests:
        for secret in all_secrets:
            assert secret not in req_payload, f"Translation request leaked {secret}"

    # Verify local translation completely restores original quoted credentials across split chunks!
    with service.catalog_connection() as conn:
        src_blocks = tr_mod.source_blocks(conn, cid)
        saved = tr_mod.read_translation(
            conn, service.cfg.library_root, rid, cid, "Split Cred Guide", src_blocks
        )
        assert saved is not None
        assert "分块凭证指南" in saved["title"]
        by_doc = {entry["doc_id"]: entry for entry in saved["blocks"]}
        para_restored = "".join(
            by_doc[b["doc_id"]]["text"] for b in src_blocks if b["meta"].get("split_group") == 0
        )
        hard_restored = "".join(
            by_doc[b["doc_id"]]["text"] for b in src_blocks if b["meta"].get("split_group") == 1
        )
        tbl_cell1_restored = "".join(
            by_doc[b["doc_id"]]["meta"]["cells"][1]
            for b in src_blocks
            if b["meta"].get("split_group") == 2
        )
        tbl_text_restored = "".join(
            by_doc[b["doc_id"]]["text"] for b in src_blocks if b["meta"].get("split_group") == 2
        )
        assert para_cred in para_restored
        assert hard_cred in hard_restored
        assert tbl_cred in tbl_cell1_restored
        assert tbl_cred in tbl_text_restored


def test_r18_b01_single_legacy_marker_conflicts_with_unmarked_temp_audio_b(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import (
        _PENDING_RETENTION_DIR,
        reconcile_pending_retention,
    )

    payload_a = b"legacy-single-marker-audio-A-bytes" * 4
    payload_b = b"current-job-unmarked-temp-audio-B-bytes" * 5
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()
    assert sha_a != sha_b

    service = _make_service(tmp_path)
    root = service.cfg.library_root
    worker = AsrWorker(service)
    rid, cid, job_id, aid, tmp_dir = _seed_committed_asr_job(
        service,
        native_id="BV1R18B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    cap_dir = root / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True, exist_ok=True)
    dest_a = cap_dir / "legacy_a.m4a"
    dest_a.write_bytes(payload_a)

    seeded_files = sorted(p for p in tmp_dir.iterdir() if p.is_file())
    assert len(seeded_files) == 1
    src_b = seeded_files[0]
    assert src_b.read_bytes() == payload_b

    # Only legacy marker A exists (no marker for B); transcript_committed has no expected_audio.
    marker_dir = root / _PENDING_RETENTION_DIR
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_a = marker_dir / "01_legacy_a.json"
    marker_a.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid,
                "capture_id": cid,
                "name": "legacy_a.m4a",
                "rel": f"captures/{cid}/legacy_a.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": None,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root) == 0

    # Two consecutive full worker recoveries must remain idempotent and never lose B!
    for _ in range(2):
        assert worker.recover_interrupted() == 0
        assert marker_a.is_file()
        assert dest_a.is_file() and dest_a.read_bytes() == payload_a
        assert tmp_dir.is_dir() and src_b.is_file() and src_b.read_bytes() == payload_b
        with service.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                    (cid,),
                ).fetchone()
                is None
            )
            arow = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid,)
            ).fetchone()
            assert arow is not None and arow["state"] == "partial"


def test_r18_b02_encoded_assignments_with_whitespace_and_unquoted_values(
    tmp_path: Path,
) -> None:
    import asyncio
    from dataclasses import replace

    from siftark.export.public_text import credential_spans, safe_excerpt, safe_text
    from siftark.export.redact import encoded_credential_spans, find_leaks, redact_string
    from siftark.extract.result import RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.mcp_server.server import build_server
    from siftark.service import translation as tr_mod
    from siftark.service.indexing import write_blocks
    from siftark.summarize.llm import LlmCaps

    variants = (
        ("session%5Fid = SPACE_EQ_SECRET_11", ("SPACE_EQ_SECRET_11",)),
        ("session%5Fid: SPACE_COLON_SECRET_22", ("SPACE_COLON_SECRET_22",)),
        ("session%5Fid%3D SPACE_ENC_EQ_SECRET_33", ("SPACE_ENC_EQ_SECRET_33",)),
        ("session%5Fid %3D BOTH_SPACE_ENC_SECRET_44", ("BOTH_SPACE_ENC_SECRET_44",)),
        ("session_id %3D PLAIN_KEY_ENC_EQ_SECRET_55", ("PLAIN_KEY_ENC_EQ_SECRET_55",)),
        ("session%5Fid = Bearer BEARER_ENC_SECRET_66", ("BEARER_ENC_SECRET_66",)),
        ("session%5Fid=Bearer ab%2BTIGHT_BEARER_77", ("TIGHT_BEARER_77",)),
        ("session%5Fid%3DBearer cd%2BENC_SEP_BEARER_88", ("ENC_SEP_BEARER_88",)),
        ("session%5Fid:Bearer ef%2BCOLON_BEARER_99", ("COLON_BEARER_99",)),
        ("Basic dXNlcjpwYXNz%3D%3D", ("dXNlcjpwYXNz",)),
        ("Basic%20YWRtaW46c2VjcmV0MTIz", ("YWRtaW46c2VjcmV0MTIz",)),
        ("Basic dTpwMQ%3D%3D", ("dTpwMQ",)),
        ("Basic%20YWI6Y2Q%3D", ("YWI6Y2Q",)),
        ("Basic%20YToxMjM%3D.", ("YToxMjM",)),
        ("Basic%20Yjpi.", ("Yjpi",)),
        ("Basic Yj%70i.", ("Yj%70i",)),
        (
            "session%5Fid=QMARK_HEAD_1?QMARK_TAIL_2#HASH_TAIL_3",
            ("QMARK_HEAD_1", "QMARK_TAIL_2", "HASH_TAIL_3"),
        ),
        (
            "session%5Fid = SPACE_QMARK_4?SPACE_TAIL_5#SPACE_HASH_6",
            ("SPACE_QMARK_4", "SPACE_TAIL_5", "SPACE_HASH_6"),
        ),
        (
            "Cookie%3A session_id=ENC_HDR_COOKIE_77; extra=ENC_HDR_EXTRA_88",
            ("ENC_HDR_COOKIE_77", "ENC_HDR_EXTRA_88"),
        ),
    )
    inline_variants = variants[:-1]
    header_variant = variants[-1][0]
    plain_basic_expr = (
        "Basic cGxhaW5Vc2VyOnBsYWluUGFzcw==，Use Basic dTpwMQ==. Also Basic YTpi. "
        "And Title Basic Yjpi. Lower Basic ajph. And encoded Basic Ym86cA%3D%3D."
    )
    plain_basic_secrets = (
        "cGxhaW5Vc2VyOnBsYWluUGFzcw",
        "dTpwMQ==",
        "YTpi",
        "Yjpi",
        "ajph",
        "Ym86cA",
    )
    sample = (
        "配置，"
        + "，".join(expr for expr, _ in inline_variants)
        + f"，{plain_basic_expr}，正常保留尾巴。\n"
        + header_variant
        + "\n下一行安全正文。"
    )
    leaks = [sec for _, secs in variants for sec in secs] + list(plain_basic_secrets)

    # Direct punctuation-preservation & Title-Case/lowercase Base64 assertions (R23-B02, R23-S01).
    for direct_in in (
        "Use Basic%20YToxMjM%3D.",
        "Use Basic Yjpi.",
        "Use Basic%20Yjpi.",
        "Use Basic Yj%70i.",
        "Use Basic ajph.",
    ):
        assert safe_text(direct_in) == "Use <redacted>."
        assert redact_string(direct_in) == "Use <redacted>."

    assert len(encoded_credential_spans(sample)) == len(variants) + 1
    assert len(credential_spans(sample)) >= len(variants) + 6
    assert find_leaks(sample) != []
    red = redact_string(sample)
    cleaned = safe_text(sample)
    assert find_leaks(red) == []
    assert "，<redacted>.，<redacted>.，<redacted>.，" in cleaned
    assert (
        "Use <redacted>. Also <redacted>. And Title <redacted>. "
        "Lower <redacted>. And encoded <redacted>."
    ) in cleaned
    assert "正常保留尾巴。" in cleaned and "下一行安全正文。" in cleaned
    for leak in leaks:
        assert leak not in red
        assert leak not in cleaned

    # Non-zero offset slices starting inside EVERY secret (Basic, ?/# tails, BOTH Cookie values).
    for secret in leaks:
        cut = min(4, len(secret) - 2)
        off = sample.index(secret) + cut
        sliced = safe_excerpt(sample, off, len(sample))
        assert secret[cut:] not in sliced, f"safe_excerpt leaked tail of {secret!r}: {sliced!r}"

    # Benign encoded text with whitespace around '=' and ordinary English "Basic ..." prose.
    benign = (
        "参考 title%20name = hello_world，https://example.org/?q=%E4%B8%AD%E6%96%87，"
        "basic auth, basic code, basic internationalization, Basic Responsibilities, "
        "BASIC AUTHENTICATION, Basic Cross-Platform"
    )
    assert redact_string(benign) == benign
    assert find_leaks(benign) == []

    # End-to-end across MCP list/details/search and translation model request payloads:
    # construct BOTH title and body directly from variants so EVERY variant (including Cookie%3A,
    # Basic, ?/# values, and tight =Bearer) genuinely enters title & body pipelines (R20-S01)!
    service = _make_service(tmp_path)
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    rid = new_ulid()
    cid = new_ulid()
    title_raw = (
        "指南标题锚点，"
        + "，".join(expr for expr, _ in inline_variants)
        + f"，{plain_basic_expr}\n{header_variant}"
    )
    body_raw = (
        "Deploy the service carefully. 配置，"
        + "，".join(expr for expr, _ in inline_variants)
        + f"，{plain_basic_expr}，空白编码检索锚点。\n"
        + header_variant
        + "\nAlso keep credentials private for 2x security."
    )
    for leak in leaks:
        assert leak in title_raw
        assert leak in body_raw
    blocks, _dropped = finalize_blocks([RawBlock(text=body_raw, kind="paragraph")])
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'https://example.com/r18b02', 'article', ?)",
            (rid, title_raw),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://example.com/r18b02', '2026-12-30T00:00:00.000Z', "
            "'public', 'full_text', 1, '[]', ?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        write_blocks(conn, cid, blocks, basis="r18b02", origins={"source"})
        cap_dir = service.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        (service.cfg.library_root / "objects" / rid / "manifest.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "resource_id": rid,
                    "capture_id": cid,
                    "submitted_url": "https://example.com/r18b02",
                    "resolved_page_url": "https://example.com/r18b02",
                    "canonical_identity": {
                        "platform": "web",
                        "native_id": "https://example.com/r18b02",
                        "part_id": None,
                    },
                    "content_type": "article",
                    "access_state": "public",
                    "captured_at": "2026-12-30T00:00:00.000Z",
                    "published_at": None,
                    "provenance": {
                        "adapter": "web",
                        "adapter_revision": None,
                        "method": "http",
                    },
                    "coverage": {"mode": "full_text", "complete": True, "missing": []},
                    "permissions": {"asr": False, "vision": False, "cloud_processing": True},
                    "artifacts": [],
                    "relations": [],
                }
            ),
            encoding="utf-8",
        )
        req = tr_mod.request(conn, service.cfg.library_root, cid)
        assert req["ok"] and req["queued"]
        job_id = req["job_id"]
        owner = "test-owner-r18b02"
        conn.execute("UPDATE jobs SET owner=? WHERE job_id=?", (owner, job_id))
        conn.commit()

    mcp_srv = build_server(service)
    r_list = asyncio.run(mcp_srv.call_tool("list_resources", {}))
    r_det = asyncio.run(mcp_srv.call_tool("get_resource_details", {"resource_id": rid}))
    r_search = asyncio.run(mcp_srv.call_tool("search_library", {"query": "空白编码检索锚点"}))
    assert not r_list.is_error and not r_det.is_error and not r_search.is_error
    for label, blob in (
        ("mcp.list_resources", r_list.content[0].text),
        ("mcp.get_resource_details", r_det.content[0].text),
        ("mcp.search_library", r_search.content[0].text),
    ):
        assert rid in blob, f"{label} did not include test resource {rid}"
        for leak in leaks:
            assert leak not in blob, f"{label} leaked {leak}"
    assert "指南标题锚点" in r_list.content[0].text
    assert "指南标题锚点" in r_det.content[0].text
    assert "空白编码检索锚点" in r_search.content[0].text

    seen_users: list[str] = []

    class FakeTranslationLlm:
        def caps(self) -> LlmCaps:
            return LlmCaps(
                provider_name="fake", endpoint="http://127.0.0.1:0", model_id="fake-trans-r18b02"
            )

        def complete(self, system: str, user: str, *, timeout_s: float = 60.0) -> str:
            del system, timeout_s
            seen_users.append(user)
            payload = json.loads(user)
            out: dict[str, str] = {}
            for key, text in payload["待翻译"].items():
                translated = (
                    text.replace("Deploy the service carefully.", "请谨慎部署服务。")
                    .replace("Also keep credentials private", "同时保持凭证私密")
                    .replace("for 2x security.", "以获得 2x 安全性。")
                )
                if not any("\u4e00" <= ch <= "\u9fff" for ch in translated):
                    translated = "中文译文：" + translated
                out[key] = translated
            return json.dumps(out, ensure_ascii=False)

    assert (
        tr_mod.generate(service, cid, job_id=job_id, owner=owner, provider=FakeTranslationLlm())
        == "completed"
    )
    assert seen_users
    sent_all = "\n".join(seen_users)
    for leak in leaks:
        assert leak not in sent_all, f"Translation payload leaked {leak}"
    assert "请谨慎部署服务" not in sent_all and "Deploy the service carefully." in sent_all


def test_r19_b01_multi_temp_originals_no_marker_dir_and_marker_a_with_a_plus_b(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import (
        _PENDING_RETENTION_DIR,
        reconcile_pending_retention,
    )

    payload_a = b"r19-original-audio-A-payload" * 4
    payload_b = b"r19-original-audio-B-different-payload" * 5
    sha_a = hashlib.sha256(payload_a).hexdigest()
    assert sha_a != hashlib.sha256(payload_b).hexdigest()

    # Scenario 1: .pending-retention does NOT exist at all; tmp-asr-<job_id> has BOTH
    # non-wav originals A and B; transcript_committed has no expected_audio.
    s1_dir = tmp_path / "no_marker_dir"
    s1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(s1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, job_id1, aid1, tmp_dir1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R19B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    assert not (root1 / _PENDING_RETENTION_DIR).exists()
    extra_b1 = tmp_dir1 / "second_orig_b.m4a"
    extra_b1.write_bytes(payload_b)
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid1),
        )
        conn.commit()
    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert tmp_dir1.is_dir() and extra_b1.is_file() and extra_b1.read_bytes() == payload_b
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Scenario 2: Single legacy marker A exists AND tmp-asr-<job_id> holds BOTH A and B;
    # both reconcile_pending_retention and full AsrWorker.recover_interrupted() must hold off!
    s2_dir = tmp_path / "marker_a_with_ab"
    s2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(s2_dir)
    root2 = svc2.cfg.library_root
    worker2 = AsrWorker(svc2)
    rid2, cid2, job_id2, aid2, tmp_dir2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R19B01002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    extra_b2 = tmp_dir2 / "second_orig_b.m4a"
    extra_b2.write_bytes(payload_b)
    cap_dir2 = root2 / "objects" / rid2 / "captures" / cid2
    cap_dir2.mkdir(parents=True, exist_ok=True)
    dest_a2 = cap_dir2 / "legacy_a.m4a"
    dest_a2.write_bytes(payload_a)
    marker_dir2 = root2 / _PENDING_RETENTION_DIR
    marker_dir2.mkdir(parents=True, exist_ok=True)
    marker_a2 = marker_dir2 / "01_legacy_a.json"
    marker_a2.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "legacy_a.m4a",
                "rel": f"captures/{cid2}/legacy_a.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": None,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc2.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root2) == 0
    for _ in range(2):
        assert worker2.recover_interrupted() == 0
        assert marker_a2.is_file()
        assert dest_a2.is_file() and dest_a2.read_bytes() == payload_a
        assert tmp_dir2.is_dir() and extra_b2.is_file() and extra_b2.read_bytes() == payload_b
        with svc2.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                    (cid2,),
                ).fetchone()
                is None
            )
            arow2 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
            ).fetchone()
            assert arow2 is not None and arow2["state"] == "partial"

    # Scenario 3 (R20-B01): job_state='completed' with action_state='partial'/'interrupted',
    # verified audio A ALREADY registered in artifacts, NO pending markers, and tmp-asr-<job_id>
    # contains BOTH 01_orig_a.m4a (alphabetically first!) and 02_orig_b.m4a (unregistered B).
    # _sweep_orphan_asr_media -> _has_unsettled_retained_audio MUST NOT delete tmp-asr-<job_id>!
    s3_dir = tmp_path / "completed_job_with_ab_and_registered_a"
    s3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(s3_dir)
    root3 = svc3.cfg.library_root
    worker3 = AsrWorker(svc3)
    rid3, cid3, job_id3, aid3, tmp_dir3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R20B01003",
        job_state="completed",
        action_state="partial",
        action_error="interrupted",
        payload=payload_a,
    )
    for old_f in list(tmp_dir3.iterdir()):
        old_f.unlink()
    temp_a3 = tmp_dir3 / "01_orig_a.m4a"
    temp_b3 = tmp_dir3 / "02_orig_b.m4a"
    temp_a3.write_bytes(payload_a)
    temp_b3.write_bytes(payload_b)
    cap_dir3 = root3 / "objects" / rid3 / "captures" / cid3
    cap_dir3.mkdir(parents=True, exist_ok=True)
    rel_a3 = f"captures/{cid3}/orig_a.m4a"
    dest_a3 = root3 / "objects" / rid3 / rel_a3
    dest_a3.write_bytes(payload_a)
    from siftark.jobs import new_ulid

    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid3, rel_a3, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid3),
        )
        conn.commit()
    for _ in range(2):
        assert worker3.recover_interrupted() == 0
        assert tmp_dir3.is_dir()
        assert temp_a3.is_file() and temp_a3.read_bytes() == payload_a
        assert temp_b3.is_file() and temp_b3.read_bytes() == payload_b
        with svc3.catalog_connection() as conn:
            arow3 = conn.execute(
                "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid3,)
            ).fetchone()
            assert (
                arow3 is not None
                and arow3["state"] == "partial"
                and arow3["error_category"] == "interrupted"
            )

    # Scenario 4 (R21-B01 + R22-S01): Explicit expected_audio pointing to registered A (with
    # BOTH DB row AND manifest.json artifact entry so _has_verified_retained_audio returns True!),
    # while unregistered original B in tmp-asr-<job_id> fails to read (OSError), PLUS a dead ASR
    # job on the same capture with shared cache/media/<rid>/audio-<cid>.wav. Both the tmp-asr dir
    # sweep AND the shared-WAV _capture_has_unsettled_retained_audio sweep must preserve files,
    # whereas a clean control fixture without unreadable B sweeps BOTH cleanly!
    def _seed_scenario4(case_root: Path, native_id: str, *, include_unreadable_b: bool):
        case_root.mkdir(parents=True, exist_ok=True)
        svc = _make_service(case_root)
        root = svc.cfg.library_root
        worker = AsrWorker(svc)
        rid, cid, jid, aid, tmp_dir = _seed_committed_asr_job(
            svc,
            native_id=native_id,
            job_state="completed",
            action_state="partial",
            action_error="interrupted",
            payload=payload_a,
        )
        for old_f in list(tmp_dir.iterdir()):
            old_f.unlink()
        temp_a = tmp_dir / "01_orig_a.m4a"
        temp_a.write_bytes(payload_a)
        temp_b = tmp_dir / "02_unreadable_b.m4a"
        if include_unreadable_b:
            temp_b.write_bytes(payload_b)
        shared_wav = root / "cache" / "media" / rid / f"audio-{cid}.wav"
        shared_wav.write_bytes(b"RIFFshared-wav-payload")
        cap_dir = root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        rel_a = f"captures/{cid}/orig_a.m4a"
        dest_a = root / "objects" / rid / rel_a
        dest_a.write_bytes(payload_a)
        manifest_path = root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
                (new_ulid(), cid, rel_a, len(payload_a), sha_a),
            )
            conn.execute(
                "UPDATE action_events SET detail_json=? "
                "WHERE action_id=? AND event_type='transcript_committed'",
                (
                    json.dumps(
                        {
                            "documents_n": 1,
                            "keep_audio": True,
                            "expected_audio": {
                                "sha256": sha_a,
                                "bytes": len(payload_a),
                                "source_rel": temp_a.relative_to(root).as_posix(),
                            },
                        }
                    ),
                    aid,
                ),
            )
            conn.execute(
                "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
                "VALUES (?, ?, ?, 'asr', 'unavailable', '{}')",
                (new_ulid(), rid, cid),
            )
            conn.commit()
        return svc, worker, rid, cid, jid, aid, tmp_dir, temp_a, temp_b, shared_wav

    svc4, worker4, _rid4, _cid4, _jid4, aid4, tmp_dir4, temp_a4, temp_b4, shared_wav4 = (
        _seed_scenario4(
            tmp_path / "explicit_expected_audio_with_unreadable_b_and_shared_wav",
            "BV1R21B01004",
            include_unreadable_b=True,
        )
    )
    import siftark.media.retention as ret_mod

    orig_sha256_and_size = ret_mod.sha256_and_size

    def _fail_on_b(path: Path):
        if Path(path).resolve() == temp_b4.resolve():
            raise OSError("simulated unreadable temp audio B")
        return orig_sha256_and_size(path)

    monkeypatch.setattr(ret_mod, "sha256_and_size", _fail_on_b)
    for _ in range(2):
        assert worker4.recover_interrupted() == 0
        assert tmp_dir4.is_dir()
        assert temp_a4.is_file() and temp_a4.read_bytes() == payload_a
        assert temp_b4.is_file() and temp_b4.read_bytes() == payload_b
        assert shared_wav4.is_file()
        with svc4.catalog_connection() as conn:
            arow4 = conn.execute(
                "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid4,)
            ).fetchone()
            assert (
                arow4 is not None
                and arow4["state"] == "partial"
                and arow4["error_category"] == "interrupted"
            )

    # Control fixture (R22-S01): same manifest/DB/dead-job setup WITHOUT unreadable B MUST clean up
    # both tmp_dir and shared_wav, proving our guards alone kept them alive in Scenario 4!
    svc4c, worker4c, _rid4c, _cid4c, _jid4c, _aid4c, tmp_dir4c, _ta4c, _tb4c, shared_wav4c = (
        _seed_scenario4(
            tmp_path / "explicit_expected_audio_clean_control",
            "BV1R22S01004",
            include_unreadable_b=False,
        )
    )
    assert worker4c.recover_interrupted() == 1
    assert not tmp_dir4c.exists()
    assert not shared_wav4c.exists()

    # Scenario 5 (R22-B01): Explicit job_id marker for A, manifest ALREADY declares A, DB artifacts
    # row MISSING, expected_audio points to A, and tmp-asr-<job_id> holds BOTH orig A and orig B.
    # Reconcile MUST NOT register A and delete temp A on pass 1 (which would let pass 2 lose B)!
    s5_dir = tmp_path / "explicit_job_marker_manifest_declared_with_temp_ab"
    s5_dir.mkdir(parents=True, exist_ok=True)
    svc5 = _make_service(s5_dir)
    root5 = svc5.cfg.library_root
    worker5 = AsrWorker(svc5)
    rid5, cid5, job_id5, aid5, tmp_dir5 = _seed_committed_asr_job(
        svc5,
        native_id="BV1R22B01005",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for old_f in list(tmp_dir5.iterdir()):
        old_f.unlink()
    temp_a5 = tmp_dir5 / "01_orig_a.m4a"
    temp_b5 = tmp_dir5 / "02_orig_b.m4a"
    temp_a5.write_bytes(payload_a)
    temp_b5.write_bytes(payload_b)
    rel_a5 = f"captures/{cid5}/orig_a.m4a"
    dest_a5 = root5 / "objects" / rid5 / rel_a5
    dest_a5.parent.mkdir(parents=True, exist_ok=True)
    dest_a5.write_bytes(payload_a)
    manifest_path5 = root5 / "objects" / rid5 / "manifest.json"
    mdoc5 = json.loads(manifest_path5.read_text(encoding="utf-8"))
    mdoc5.setdefault("artifacts", []).append(
        {
            "kind": "audio",
            "path": rel_a5,
            "mime": "audio/mp4",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    manifest_path5.write_text(json.dumps(mdoc5, ensure_ascii=False), encoding="utf-8")
    marker_dir5 = root5 / _PENDING_RETENTION_DIR
    marker_dir5.mkdir(parents=True, exist_ok=True)
    marker_a5 = marker_dir5 / f"{rid5}__{cid5}__explicit.json"
    marker_a5.write_text(
        json.dumps(
            {
                "job_id": job_id5,
                "resource_id": rid5,
                "capture_id": cid5,
                "name": "orig_a.m4a",
                "rel": rel_a5,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": temp_a5.relative_to(root5).as_posix(),
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc5.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "source_rel": temp_a5.relative_to(root5).as_posix(),
                        },
                    }
                ),
                aid5,
            ),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root5) == 0

    for _ in range(2):
        assert worker5.recover_interrupted() == 0
        assert marker_a5.is_file()
        assert tmp_dir5.is_dir()
        assert temp_a5.is_file() and temp_a5.read_bytes() == payload_a
        assert temp_b5.is_file() and temp_b5.read_bytes() == payload_b
        with svc5.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                    (cid5,),
                ).fetchone()
                is None
            )
            arow5 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid5,)
            ).fetchone()
            assert arow5 is not None and arow5["state"] == "partial"

    # Scenario 6 (R23-B01): Two committed jobs J1 and J2 on the SAME capture both expect A;
    # J1's tmp-asr-<J1> holds BOTH A and B; legacy job_id=None marker has src_rel pointing to
    # J1's temp A; manifest already declares A while DB artifacts row is missing.
    # Test BOTH job orderings (J1 before J2 and J2 before J1) AND both J2 with own A vs empty J2
    # across 2 consecutive worker.recover_interrupted() passes: J1's temp A, B, and legacy marker
    # MUST survive untouched on every pass!
    for case_idx, (j2_first, j2_has_own_a) in enumerate(
        ((False, True), (True, True), (False, False), (True, False))
    ):
        s6_dir = tmp_path / f"r23_b01_case_{case_idx}"
        s6_dir.mkdir(parents=True, exist_ok=True)
        svc6 = _make_service(s6_dir)
        root6 = svc6.cfg.library_root
        worker6 = AsrWorker(svc6)
        rid6, cid6, j_first, aid_first, tmp_first = _seed_committed_asr_job(
            svc6,
            native_id=f"BV1R23B0100{case_idx}",
            job_state="retryable_failure",
            action_state="partial",
            action_error="internal_error",
            payload=payload_a,
        )
        j_second = new_ulid()
        aid_second = new_ulid()
        tmp_second = root6 / "cache" / "media" / rid6 / f"tmp-asr-{j_second}"
        tmp_second.mkdir(parents=True, exist_ok=True)
        with svc6.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
                "VALUES (?, ?, ?, 'asr', 'retryable_failure', ?)",
                (j_second, rid6, cid6, json.dumps({"keep_media": {"keep_audio": True}})),
            )
            conn.execute(
                "INSERT INTO action_requests("
                "action_id, action_kind, resource_id, capture_id, caller, state, error_category, "
                "params_json, summary_text, execution_job_id"
                ") VALUES (?, 'video.transcription.request', ?, ?, 'desktop_human', 'partial', "
                "'internal_error', '{}', 'R23-B01 并发恢复用例', ?)",
                (aid_second, rid6, cid6, j_second),
            )
            conn.execute(
                "INSERT INTO action_grants("
                "grant_id, action_id, grant_type, action_kind, resource_id, capture_id, "
                "destination_mode, endpoint_fingerprint, keep_audio, allow_audio_fetch, "
                "policy_revision, decided_by, state"
                ") VALUES (?, ?, 'single_action', 'video.transcription.request', ?, ?, "
                "'local_only', 'fp', 1, 1, 'rev1', 'desktop_human', 'consumed')",
                (new_ulid(), aid_second, rid6, cid6),
            )
            conn.execute(
                "INSERT INTO action_events(event_id, action_id, event_type, actor, detail_json) "
                "VALUES (?, ?, 'transcript_committed', 'asr_worker', ?)",
                (new_ulid(), aid_second, json.dumps({"documents_n": 1, "keep_audio": True})),
            )
            conn.commit()

        if j2_first:
            aid2, tmp2 = aid_first, tmp_first
            aid1, tmp1 = aid_second, tmp_second
        else:
            aid1, tmp1 = aid_first, tmp_first
            aid2, tmp2 = aid_second, tmp_second

        for d in (tmp1, tmp2):
            for old_f in list(d.iterdir()):
                old_f.unlink()
        j1_temp_a = tmp1 / "01_orig_a.m4a"
        j1_temp_b = tmp1 / "02_orig_b.m4a"
        j1_temp_a.write_bytes(payload_a)
        j1_temp_b.write_bytes(payload_b)
        j2_temp_a = tmp2 / "01_orig_a.m4a"
        if j2_has_own_a:
            j2_temp_a.write_bytes(payload_a)

        rel_a6 = f"captures/{cid6}/orig_a.m4a"
        dest_a6 = root6 / "objects" / rid6 / rel_a6
        dest_a6.parent.mkdir(parents=True, exist_ok=True)
        dest_a6.write_bytes(payload_a)
        manifest_path6 = root6 / "objects" / rid6 / "manifest.json"
        mdoc6 = json.loads(manifest_path6.read_text(encoding="utf-8"))
        mdoc6.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a6,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        manifest_path6.write_text(json.dumps(mdoc6, ensure_ascii=False), encoding="utf-8")

        marker_dir6 = root6 / _PENDING_RETENTION_DIR
        marker_dir6.mkdir(parents=True, exist_ok=True)
        # Use the exact real legacy marker filename ({rid}__{cid}__{sha[:16]}.json)!
        legacy_marker6 = marker_dir6 / f"{rid6}__{cid6}__{sha_a[:16]}.json"
        legacy_marker6.write_text(
            json.dumps(
                {
                    "job_id": None,
                    "resource_id": rid6,
                    "capture_id": cid6,
                    "name": "orig_a.m4a",
                    "rel": rel_a6,
                    "kind": "audio",
                    "mime": "audio/mp4",
                    "bytes": len(payload_a),
                    "sha256": sha_a,
                    "src_rel": j1_temp_a.relative_to(root6).as_posix(),
                    "created_dest": True,
                }
            ),
            encoding="utf-8",
        )

        with svc6.catalog_connection() as conn:
            conn.execute(
                "UPDATE action_events SET detail_json=? "
                "WHERE action_id=? AND event_type='transcript_committed'",
                (
                    json.dumps(
                        {
                            "documents_n": 1,
                            "keep_audio": True,
                            "expected_audio": {
                                "sha256": sha_a,
                                "bytes": len(payload_a),
                                "source_rel": j1_temp_a.relative_to(root6).as_posix(),
                            },
                        }
                    ),
                    aid1,
                ),
            )
            conn.execute(
                "UPDATE action_events SET detail_json=? "
                "WHERE action_id=? AND event_type='transcript_committed'",
                (
                    json.dumps(
                        {
                            "documents_n": 1,
                            "keep_audio": True,
                            "expected_audio": {
                                "sha256": sha_a,
                                "bytes": len(payload_a),
                                "source_rel": (
                                    j2_temp_a.relative_to(root6).as_posix()
                                    if j2_has_own_a
                                    else None
                                ),
                            },
                        }
                    ),
                    aid2,
                ),
            )
            conn.commit()
            assert reconcile_pending_retention(conn, root6) == 0

        for pass_idx in range(2):
            rec_count = worker6.recover_interrupted()
            if j2_has_own_a:
                assert rec_count == (1 if pass_idx == 0 else 0)
            else:
                assert rec_count == 0
            assert legacy_marker6.is_file()
            assert tmp1.is_dir()
            assert j1_temp_a.is_file() and j1_temp_a.read_bytes() == payload_a
            assert j1_temp_b.is_file() and j1_temp_b.read_bytes() == payload_b
            with svc6.catalog_connection() as conn:
                arow1 = conn.execute(
                    "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
                ).fetchone()
                assert arow1 is not None and arow1["state"] == "partial"
                if not j2_has_own_a:
                    assert (
                        conn.execute(
                            "SELECT 1 FROM artifacts WHERE capture_id=? AND path LIKE 'captures/%'",
                            (cid6,),
                        ).fetchone()
                        is None
                    )
                    arow2 = conn.execute(
                        "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
                    ).fetchone()
                    assert arow2 is not None and arow2["state"] == "partial"


def test_r24_b01_and_b02_legacy_digestless_cache_mutation_and_video_not_retained_as_audio(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker

    payload_a = b"r24-original-audio-A" * 5
    payload_b = b"r24-mutated-payload-B-different" * 6
    payload_mp4 = b"\x00\x00\x00\x18ftypmp42r24-video-container" * 8
    payload_wav = b"RIFF\x24\x00\x00\x00WAVEfmt r24-extracted-wav" * 6
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_mp4 = hashlib.sha256(payload_mp4).hexdigest()
    sha_wav = hashlib.sha256(payload_wav).hexdigest()

    def _attach_transcript_raw(svc, rid: str, cid: str, source_audio_sha: str) -> None:
        cap_dir = svc.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        tr_rel = f"captures/{cid}/transcript-r24test1.raw.json"
        tr_path = svc.cfg.library_root / "objects" / rid / tr_rel
        tr_bytes = json.dumps(
            {
                "source_audio_sha256": source_audio_sha,
                "engine": "omlx",
                "model_revision": "test",
                "language": "zh",
                "segments": [],
                "coverage_status": "complete",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tr_path.write_bytes(tr_bytes)
        tr_sha = hashlib.sha256(tr_bytes).hexdigest()
        manifest_path = svc.cfg.library_root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc.setdefault("artifacts", []).append(
            {
                "kind": "transcript_raw",
                "path": tr_rel,
                "mime": "application/json",
                "bytes": len(tr_bytes),
                "sha256": tr_sha,
                "model_revision": "test",
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
                (new_ulid(), cid, tr_rel, len(tr_bytes), tr_sha),
            )
            conn.commit()

    # Case 1 (R24-B01): Legacy digest-less event, NO marker, registered video_cache audio A
    # mutated in-place to non-empty B. Must NOT adopt B as retained audio or drop cache row!
    c1_dir = tmp_path / "r24_b01_mutated_cache_row"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, _jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R24B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    cache_rel1 = f"cache/media/{rid1}/cached_a.m4a"
    cache_file1 = root1 / cache_rel1
    cache_file1.parent.mkdir(parents=True, exist_ok=True)
    cache_file1.write_bytes(payload_b)  # mutated in-place after registration as payload_a!
    with svc1.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, cache_rel1, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid1),
        )
        conn.commit()
    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert cache_file1.is_file() and cache_file1.read_bytes() == payload_b
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            assert (
                conn.execute(
                    "SELECT sha256, bytes FROM artifacts WHERE capture_id=? AND path=?",
                    (cid1, cache_rel1),
                ).fetchone()["sha256"]
                == sha_a
            )
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Case 2 (R24-B01 via transcript_raw.source_audio_sha256): Legacy digest-less event, NO
    # marker, NO video_cache row, temp audio mutated to B while transcript_raw records sha_a.
    c2_dir = tmp_path / "r24_b01_transcript_raw_sha"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    worker2 = AsrWorker(svc2)
    rid2, cid2, _jid2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R24B01002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    _attach_transcript_raw(svc2, rid2, cid2, sha_a)
    with svc2.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()
    seeded_tmp2 = list(tmp2.iterdir())[0]
    for _ in range(2):
        assert worker2.recover_interrupted() == 0
        assert tmp2.is_dir() and seeded_tmp2.is_file() and seeded_tmp2.read_bytes() == payload_b
        with svc2.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid2,),
                ).fetchone()
                is None
            )
            arow2 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
            ).fetchone()
            assert arow2 is not None and arow2["state"] == "partial"

    # Case 3 (R24-B02): Imported MP4 video with keep_audio=True, keep_video=False, legacy event
    # without expected_audio/marker, extracted WAV missing. Must NEVER retain MP4 as kind='audio'!
    c3_dir = tmp_path / "r24_b02_mp4_never_retained_as_audio"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    worker3 = AsrWorker(svc3)
    rid3, cid3, _jid3, aid3, tmp3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R24B02003",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp3.iterdir()):
        f.unlink()
    tmp_mp4 = tmp3 / "fetched_video.mp4"
    tmp_mp4.write_bytes(payload_mp4)
    cache_mp4_rel = f"cache/media/{rid3}/imported_clip.mp4"
    cache_mp4 = root3 / cache_mp4_rel
    cache_mp4.parent.mkdir(parents=True, exist_ok=True)
    cache_mp4.write_bytes(payload_mp4)
    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid3, cache_mp4_rel, len(payload_mp4), sha_mp4),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid3),
        )
        conn.commit()
    for _ in range(2):
        assert worker3.recover_interrupted() == 0
        assert cache_mp4.is_file() and cache_mp4.read_bytes() == payload_mp4
        assert tmp_mp4.is_file() and tmp_mp4.read_bytes() == payload_mp4
        with svc3.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid3,),
                ).fetchone()
                is None
            )
            assert (
                conn.execute(
                    "SELECT kind FROM artifacts WHERE capture_id=? AND path=?",
                    (cid3, cache_mp4_rel),
                ).fetchone()["kind"]
                == "video_cache"
            )
            arow3 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid3,)
            ).fetchone()
            assert arow3 is not None and arow3["state"] == "partial"

    # Case 4 (R24-B02 clean control): Same MP4 video_cache PLUS extracted audio-<cid>.wav matching
    # transcript_raw.source_audio_sha256 -> retains ONLY the WAV as kind='audio' and keeps MP4!
    c4_dir = tmp_path / "r24_b02_mp4_with_matching_wav_control"
    c4_dir.mkdir(parents=True, exist_ok=True)
    svc4 = _make_service(c4_dir)
    root4 = svc4.cfg.library_root
    worker4 = AsrWorker(svc4)
    rid4, cid4, _jid4, aid4, tmp4 = _seed_committed_asr_job(
        svc4,
        native_id="BV1R24B02004",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp4.iterdir()):
        f.unlink()
    extracted_wav4 = tmp4 / f"audio-{cid4}.wav"
    extracted_wav4.write_bytes(payload_wav)
    cache_mp4_rel4 = f"cache/media/{rid4}/imported_clip.mp4"
    cache_mp4_4 = root4 / cache_mp4_rel4
    cache_mp4_4.parent.mkdir(parents=True, exist_ok=True)
    cache_mp4_4.write_bytes(payload_mp4)
    _attach_transcript_raw(svc4, rid4, cid4, sha_wav)
    with svc4.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid4, cache_mp4_rel4, len(payload_mp4), sha_mp4),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid4),
        )
        conn.commit()
    assert worker4.recover_interrupted() == 1
    assert worker4.recover_interrupted() == 0
    assert cache_mp4_4.is_file() and cache_mp4_4.read_bytes() == payload_mp4
    with svc4.catalog_connection() as conn:
        kept_rows4 = conn.execute(
            "SELECT path, mime, sha256 FROM artifacts "
            "WHERE capture_id=? AND kind='audio' AND path LIKE 'captures/%'",
            (cid4,),
        ).fetchall()
        assert len(kept_rows4) == 1
        assert kept_rows4[0]["sha256"] == sha_wav
        assert kept_rows4[0]["mime"] == "audio/wav"
        assert (
            conn.execute(
                "SELECT kind FROM artifacts WHERE capture_id=? AND path=?",
                (cid4, cache_mp4_rel4),
            ).fetchone()["kind"]
            == "video_cache"
        )
        arow4 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid4,)
        ).fetchone()
        assert arow4 is not None and arow4["state"] == "completed"


def test_r25_b01_b02_b03_reconcile_video_marker_and_pre_transcribe_media_integrity(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.asr.deep_read import run_deep_read
    from siftark.jobs import JobQueue, JobState, new_ulid
    from siftark.jobs.asr_worker import AsrWorker, _has_verified_retained_audio
    from siftark.media.retention import (
        _PENDING_RETENTION_DIR,
        persist_media_choice,
        reconcile_pending_retention,
    )
    from siftark.policy import PolicyEngine

    payload_a = b"r25-original-audio-A" * 6
    payload_b = b"r25-mutated-audio-B-different" * 7
    payload_mp4 = b"\x00\x00\x00\x18ftypmp42r25-video-container" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()
    sha_mp4 = hashlib.sha256(payload_mp4).hexdigest()

    def _attach_transcript_raw(svc, rid: str, cid: str, source_audio_sha: str) -> None:
        cap_dir = svc.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        tr_rel = f"captures/{cid}/transcript-r25test1.raw.json"
        tr_path = svc.cfg.library_root / "objects" / rid / tr_rel
        tr_bytes = json.dumps(
            {
                "source_audio_sha256": source_audio_sha,
                "engine": "omlx",
                "model_revision": "test",
                "language": "zh",
                "segments": [],
                "coverage_status": "complete",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tr_path.write_bytes(tr_bytes)
        tr_sha = hashlib.sha256(tr_bytes).hexdigest()
        manifest_path = svc.cfg.library_root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc.setdefault("artifacts", []).append(
            {
                "kind": "transcript_raw",
                "path": tr_rel,
                "mime": "application/json",
                "bytes": len(tr_bytes),
                "sha256": tr_sha,
                "model_revision": "test",
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
                (new_ulid(), cid, tr_rel, len(tr_bytes), tr_sha),
            )
            conn.commit()

    # Case 1 (R25-B01 + R25-S01 + R26-S02): Single-cause cache-mutation conflict ONLY (NO
    # transcript_raw attached!): stale pending marker for mutated B (created_dest=True, dest_b
    # already copied), registered video_cache row has sha_a with bytes=NULL. Both reconcile and 2
    # consecutive worker.recover_interrupted() runs MUST hold off and preserve cache/DB/marker!
    c1_dir = tmp_path / "r25_b01_reconcile_mutated_marker"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, _jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R25B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    cache_rel1 = f"cache/media/{rid1}/orig_a.m4a"
    cache_file1 = root1 / cache_rel1
    cache_file1.parent.mkdir(parents=True, exist_ok=True)
    cache_file1.write_bytes(payload_b)
    dest_rel1 = f"captures/{cid1}/orig_a.m4a"
    dest_file1 = root1 / "objects" / rid1 / dest_rel1
    dest_file1.parent.mkdir(parents=True, exist_ok=True)
    dest_file1.write_bytes(payload_b)
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_b[:16]}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "orig_a.m4a",
                "rel": dest_rel1,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": cache_rel1,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc1.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', NULL, ?)",
            (new_ulid(), cid1, cache_rel1, sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid1),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root1) == 0

    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert marker1.is_file()
        assert cache_file1.is_file() and cache_file1.read_bytes() == payload_b
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            crow1 = conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND path=?",
                (cid1, cache_rel1),
            ).fetchone()
            assert crow1 is not None and crow1["sha256"] == sha_a
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Case 2 (R25-B02): Legacy pending marker erroneously targets MP4 video as kind='audio'
    # (mime='video/mp4', name='clip.mp4', src_rel=cache_mp4_rel). Both reconcile and 2 consecutive
    # worker.recover_interrupted() runs MUST refuse to move/register MP4 as audio!
    c2_dir = tmp_path / "r25_b02_video_marker_never_retained_as_audio"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    worker2 = AsrWorker(svc2)
    rid2, cid2, _jid2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R25B02002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    cache_mp4_rel2 = f"cache/media/{rid2}/clip.mp4"
    cache_mp4_2 = root2 / cache_mp4_rel2
    cache_mp4_2.parent.mkdir(parents=True, exist_ok=True)
    cache_mp4_2.write_bytes(payload_mp4)
    marker_dir2 = root2 / _PENDING_RETENTION_DIR
    marker_dir2.mkdir(parents=True, exist_ok=True)
    marker2 = marker_dir2 / f"{rid2}__{cid2}__{sha_mp4[:16]}.json"
    marker2.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "clip.mp4",
                "rel": f"captures/{cid2}/clip.mp4",
                "kind": "audio",
                "mime": "video/mp4",
                "bytes": len(payload_mp4),
                "sha256": sha_mp4,
                "src_rel": cache_mp4_rel2,
                "created_dest": False,
            }
        ),
        encoding="utf-8",
    )
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid2, cache_mp4_rel2, len(payload_mp4), sha_mp4),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root2) == 0

    for _ in range(2):
        assert worker2.recover_interrupted() == 0
        assert marker2.is_file()
        assert cache_mp4_2.is_file() and cache_mp4_2.read_bytes() == payload_mp4
        with svc2.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid2,),
                ).fetchone()
                is None
            )
            crow2 = conn.execute(
                "SELECT kind FROM artifacts WHERE capture_id=? AND path=?",
                (cid2, cache_mp4_rel2),
            ).fetchone()
            assert crow2 is not None and crow2["kind"] == "video_cache"
            arow2 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
            ).fetchone()
            assert arow2 is not None and arow2["state"] == "partial"

    # Also verify existing-asset reuse rejects any video container registered as kind='audio'.
    bad_obj_rel = f"captures/{cid2}/bogus_video.mp4"
    bad_obj_path = root2 / "objects" / rid2 / bad_obj_rel
    bad_obj_path.parent.mkdir(parents=True, exist_ok=True)
    bad_obj_path.write_bytes(payload_mp4)
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid2, bad_obj_rel, len(payload_mp4), sha_mp4),
        )
        conn.commit()
        assert not _has_verified_retained_audio(conn, root2, rid2, cid2)

    # Case 3 (R25-B03): Registered cache audio A is replaced on disk with B BEFORE first
    # transcription starts. deep_read MUST reject with schema_mismatch BEFORE calling ASR!
    c3_dir = tmp_path / "r25_b03_pre_transcribe_media_replaced"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(
        svc3,
        rid=rid3,
        cid=cid3,
        native_id="BV1R25B03003",
        coverage_mode="metadata_only",
        coverage_complete=0,
        missing=["transcript"],
        job_state="awaiting_deep_read",
    )
    cache_audio_rel3 = f"cache/media/{rid3}/imported_a.m4a"
    cache_audio_3 = root3 / cache_audio_rel3
    cache_audio_3.parent.mkdir(parents=True, exist_ok=True)
    cache_audio_3.write_bytes(payload_b)  # replaced with B before worker reads it!
    with svc3.catalog_connection() as conn:
        job_row3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert job_row3 is not None
        job_id3 = str(job_row3["job_id"])
        conn.execute("UPDATE jobs SET kind='asr' WHERE job_id=?", (job_id3,))
        conn.commit()
        queue3 = JobQueue(conn, PolicyEngine(svc3.policy))
        queue3.set_permissions(job_id3, {"asr": True})
        persist_media_choice(conn, job_id3, keep_audio=True, keep_video=False)
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid3, cache_audio_rel3, len(payload_a), sha_a),
        )
        conn.commit()

        transcribe_calls = 0

        class SpyAsrProvider:
            provider_name = "spy"
            model_id = "spy-model"

            def transcribe(self, audio_path: Path, *, language: str = "zh"):
                nonlocal transcribe_calls
                del audio_path, language
                transcribe_calls += 1
                raise AssertionError("ASR provider must not be called on mutated media")

        outcome3 = run_deep_read(
            conn,
            queue3,
            job_id3,
            policy=svc3.policy,
            library_root=root3,
            provider=SpyAsrProvider(),
            resource_id=rid3,
            capture_id=cid3,
            commit_guard=lambda _c: None,
        )
        assert outcome3.state == JobState.UNAVAILABLE.value
        assert outcome3.error_category == "schema_mismatch"
        assert transcribe_calls == 0
        assert cache_audio_3.is_file() and cache_audio_3.read_bytes() == payload_b
        crow3 = conn.execute(
            "SELECT sha256 FROM artifacts WHERE capture_id=? AND path=?",
            (cid3, cache_audio_rel3),
        ).fetchone()
        assert crow3 is not None and crow3["sha256"] == sha_a
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='transcript_raw'", (cid3,)
            ).fetchone()
            is None
        )


def test_r26_b01_b02_b03_b04_transcript_conflict_mime_conflict_fallback_and_vision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.asr.deep_read import MediaFetchError, run_deep_read
    from siftark.jobs import JobQueue, JobState, new_ulid
    from siftark.jobs.asr_worker import AsrWorker, _has_verified_retained_audio
    from siftark.media.retention import (
        _PENDING_RETENTION_DIR,
        KIND_AUDIO,
        MediaChoice,
        MediaRetentionError,
        persist_media_choice,
        reconcile_pending_retention,
        settle_media_retention,
    )
    from siftark.policy import PolicyEngine
    from siftark.vision import sample as vision_sample_mod
    from siftark.vision.sample import UniformStrategy, run_vision_sampling

    payload_a = b"r26-audio-A-original" * 6
    payload_b = b"r26-audio-B-different" * 7
    payload_vid_a = b"\x00\x00\x00\x18ftypmp42r26-video-A" * 8
    payload_vid_b = b"\x00\x00\x00\x18ftypmp42r26-video-B-replaced" * 9
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()
    sha_vid_a = hashlib.sha256(payload_vid_a).hexdigest()

    def _attach_transcript_raw(svc, rid: str, cid: str, source_audio_sha: str) -> None:
        cap_dir = svc.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        tr_rel = f"captures/{cid}/transcript-r26test1.raw.json"
        tr_path = svc.cfg.library_root / "objects" / rid / tr_rel
        tr_bytes = json.dumps(
            {
                "source_audio_sha256": source_audio_sha,
                "engine": "omlx",
                "model_revision": "test",
                "language": "zh",
                "segments": [],
                "coverage_status": "complete",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tr_path.write_bytes(tr_bytes)
        tr_sha = hashlib.sha256(tr_bytes).hexdigest()
        manifest_path = svc.cfg.library_root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc.setdefault("artifacts", []).append(
            {
                "kind": "transcript_raw",
                "path": tr_rel,
                "mime": "application/json",
                "bytes": len(tr_bytes),
                "sha256": tr_sha,
                "model_revision": "test",
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
                (new_ulid(), cid, tr_rel, len(tr_bytes), tr_sha),
            )
            conn.commit()

    # Case 1 (R26-B01 + R26-S02): Single-cause transcript_raw conflict ONLY!
    # Cache row, cache file, pending marker, AND event expected_audio ALL consistently match B,
    # while capture's unique valid transcript_raw records sha_a != sha_b.
    # Both complete_pending_retention_for_job (via worker) and reconcile_pending_retention MUST
    # reject across 2 consecutive passes and preserve cache file, DB row, marker, & partial state!
    c1_dir = tmp_path / "r26_b01_transcript_raw_conflict_with_expected_audio"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, job_id1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R26B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    cache_rel1 = f"cache/media/{rid1}/orig_b.m4a"
    cache_file1 = root1 / cache_rel1
    cache_file1.parent.mkdir(parents=True, exist_ok=True)
    cache_file1.write_bytes(payload_b)
    _attach_transcript_raw(svc1, rid1, cid1, sha_a)
    dest_rel1 = f"captures/{cid1}/orig_b.m4a"
    dest_file1 = root1 / "objects" / rid1 / dest_rel1
    dest_file1.write_bytes(payload_b)
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_b[:16]}__{job_id1}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": job_id1,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "orig_b.m4a",
                "rel": dest_rel1,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": cache_rel1,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc1.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, cache_rel1, len(payload_b), sha_b),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "expected_audio": {
                            "sha256": sha_b,
                            "bytes": len(payload_b),
                            "source_rel": cache_rel1,
                        },
                    }
                ),
                aid1,
            ),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root1) == 0

    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert marker1.is_file()
        assert cache_file1.is_file() and cache_file1.read_bytes() == payload_b
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            crow1 = conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND path=?",
                (cid1, cache_rel1),
            ).fetchone()
            assert crow1 is not None and crow1["sha256"] == sha_b
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Case 2 (R26-B02): MIME-only conflict! Cache file has audio suffix '.m4a' AND valid real
    # matching sha256/bytes, BUT registered video_cache row has explicit mime='video/mp4'.
    # Neither markerless recovery nor direct settle_media_retention(KIND_AUDIO) may retain it!
    c2_dir = tmp_path / "r26_b02_m4a_with_video_mime"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    worker2 = AsrWorker(svc2)
    rid2, cid2, job_id2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R26B02002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    cache_rel2 = f"cache/media/{rid2}/stream.m4a"
    cache_file2 = root2 / cache_rel2
    cache_file2.parent.mkdir(parents=True, exist_ok=True)
    cache_file2.write_bytes(payload_a)
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid2, cache_rel2, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()

    for _ in range(2):
        assert worker2.recover_interrupted() == 0
        assert cache_file2.is_file() and cache_file2.read_bytes() == payload_a
        with svc2.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid2,),
                ).fetchone()
                is None
            )
            crow2 = conn.execute(
                "SELECT kind, mime FROM artifacts WHERE capture_id=? AND path=?",
                (cid2, cache_rel2),
            ).fetchone()
            assert crow2 is not None and crow2["kind"] == "video_cache"
            arow2 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
            ).fetchone()
            assert arow2 is not None and arow2["state"] == "partial"

    with svc2.catalog_connection() as conn:
        with pytest.raises(MediaRetentionError) as exc_mime:
            settle_media_retention(
                conn,
                library_root=root2,
                resource_id=rid2,
                capture_id=cid2,
                media_path=cache_file2,
                media_kind=KIND_AUDIO,
                extracted_wav=None,
                choice=MediaChoice(keep_audio=True, keep_video=False),
                job_id=job_id2,
                expected_audio_sha=sha_a,
                expected_audio_bytes=len(payload_a),
            )
        assert exc_mime.value.category == "schema_mismatch"
        assert cache_file2.is_file() and cache_file2.read_bytes() == payload_a

    # Case 3 (R26-B03): Missing higher-priority 'video' artifact + mutated lower-priority 'audio'
    # artifact. run_deep_read MUST reject with schema_mismatch and 0 ASR / 0 fetcher calls!
    c3_dir = tmp_path / "r26_b03_missing_video_mutated_audio_fallback"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(
        svc3,
        rid=rid3,
        cid=cid3,
        native_id="BV1R26B03003",
        coverage_mode="metadata_only",
        coverage_complete=0,
        missing=["transcript"],
        job_state="awaiting_deep_read",
    )
    missing_vid_rel = f"cache/media/{rid3}/gone_video.mp4"
    mutated_aud_rel = f"cache/media/{rid3}/cached_audio.m4a"
    mutated_aud = root3 / mutated_aud_rel
    mutated_aud.parent.mkdir(parents=True, exist_ok=True)
    mutated_aud.write_bytes(payload_b)  # replaced before run!
    with svc3.catalog_connection() as conn:
        job_row3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert job_row3 is not None
        job_id3 = str(job_row3["job_id"])
        conn.execute("UPDATE jobs SET kind='asr' WHERE job_id=?", (job_id3,))
        conn.commit()
        queue3 = JobQueue(conn, PolicyEngine(svc3.policy))
        queue3.set_permissions(job_id3, {"asr": True})
        persist_media_choice(conn, job_id3, keep_audio=True, keep_video=False)
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid3, missing_vid_rel, len(payload_vid_a), sha_vid_a),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid3, mutated_aud_rel, len(payload_a), sha_a),
        )
        conn.commit()

        fetcher_calls = 0
        asr_calls = 0

        class SpyAsr:
            provider_name = "spy"
            model_id = "spy-model"

            def transcribe(self, audio_path: Path, *, language: str = "zh"):
                nonlocal asr_calls
                del audio_path, language
                asr_calls += 1
                raise AssertionError("ASR must not run on mutated audio")

        def _fetcher(_c, _rid):
            nonlocal fetcher_calls
            fetcher_calls += 1
            raise MediaFetchError("schema_mismatch")

        outcome3 = run_deep_read(
            conn,
            queue3,
            job_id3,
            policy=svc3.policy,
            library_root=root3,
            provider=SpyAsr(),
            resource_id=rid3,
            capture_id=cid3,
            media_fetcher=_fetcher,
        )
        assert outcome3.state == JobState.UNAVAILABLE.value
        assert outcome3.error_category == "schema_mismatch"
        assert asr_calls == 0 and fetcher_calls == 0
        assert mutated_aud.is_file() and mutated_aud.read_bytes() == payload_b

    # Case 4 (R26-B04): Vision sampling rejects replaced registered video BEFORE ffmpeg / cloud!
    c4_dir = tmp_path / "r26_b04_vision_replaced_video"
    c4_dir.mkdir(parents=True, exist_ok=True)
    svc4 = _make_service(c4_dir)
    root4 = svc4.cfg.library_root
    rid4 = new_ulid()
    cid4 = new_ulid()
    _seed_bilibili_video(
        svc4,
        rid=rid4,
        cid=cid4,
        native_id="BV1R26B04004",
        coverage_mode="metadata_only",
        coverage_complete=0,
        missing=["transcript"],
        job_state="queued",
    )
    vid_rel4 = f"cache/media/{rid4}/clip.mp4"
    vid_file4 = root4 / vid_rel4
    vid_file4.parent.mkdir(parents=True, exist_ok=True)
    vid_file4.write_bytes(payload_vid_b)  # replaced before vision sampling!
    with svc4.catalog_connection() as conn:
        job_row4 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid4,)).fetchone()
        assert job_row4 is not None
        job_id4 = str(job_row4["job_id"])
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid4, vid_rel4, len(payload_vid_a), sha_vid_a),
        )
        conn.commit()
        queue4 = JobQueue(conn, PolicyEngine(svc4.policy))
        queue4.set_permissions(job_id4, {"vision": True, "cloud_processing": True})

        probe_calls = 0
        vision_calls = 0

        def _spy_probe(_path):
            nonlocal probe_calls
            probe_calls += 1
            raise AssertionError("ffmpeg probe must not run on replaced video")

        class SpyVisionProvider:
            def caps(self):
                return {"model": "spy-vision"}

            def ocr_image(self, *args, **kwargs):
                nonlocal vision_calls
                vision_calls += 1
                raise AssertionError("cloud vision must not run on replaced video")

        monkeypatch.setattr(vision_sample_mod, "probe_duration", _spy_probe)
        res4 = run_vision_sampling(
            conn,
            queue4,
            job_id4,
            library_root=root4,
            policy=svc4.policy,
            provider=SpyVisionProvider(),
            strategy=UniformStrategy(n_frames=2),
            resource_id=rid4,
        )
        assert res4.state == JobState.UNAVAILABLE.value
        assert res4.error_category == "schema_mismatch"
        assert probe_calls == 0 and vision_calls == 0
        assert vid_file4.is_file() and vid_file4.read_bytes() == payload_vid_b
        vrow4 = conn.execute(
            "SELECT sha256 FROM artifacts WHERE capture_id=? AND path=?",
            (cid4, vid_rel4),
        ).fetchone()
        assert vrow4 is not None and vrow4["sha256"] == sha_vid_a

    # Case 5 (R26-S01): Long-term retained audio row with bytes=NULL does NOT raise TypeError.
    rel_null_bytes = f"captures/{cid2}/kept_null_bytes.m4a"
    kept_path = root2 / "objects" / rid2 / rel_null_bytes
    kept_path.parent.mkdir(parents=True, exist_ok=True)
    kept_path.write_bytes(payload_a)
    mpath2 = root2 / "objects" / rid2 / "manifest.json"
    mdoc2 = json.loads(mpath2.read_text(encoding="utf-8"))
    mdoc2.setdefault("artifacts", []).append(
        {
            "kind": "audio",
            "path": rel_null_bytes,
            "mime": "audio/mp4",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    mpath2.write_text(json.dumps(mdoc2, ensure_ascii=False), encoding="utf-8")
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', NULL, ?)",
            (new_ulid(), cid2, rel_null_bytes, sha_a),
        )
        conn.commit()
        assert _has_verified_retained_audio(
            conn, root2, rid2, cid2, expected_sha=sha_a, expected_bytes=len(payload_a)
        )
        assert _has_verified_retained_audio(
            conn, None, None, cid2, expected_sha=sha_a, expected_bytes=len(payload_a)
        )


def test_r27_b01_b02_b03_b04_reconcile_job_digest_manifest_rollback_redownload_and_capture_scope(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.asr.deep_read import run_deep_read
    from siftark.jobs import JobQueue, JobState, new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import _PENDING_RETENTION_DIR, reconcile_pending_retention
    from siftark.policy import PolicyEngine
    from siftark.vision import sample as vision_sample_mod
    from siftark.vision.sample import UniformStrategy, run_vision_sampling

    # Equal-length, different-content payloads independently prove SHA verification (R27-S02)!
    payload_a = b"r27-equal-len-payload-AAAA" * 6
    payload_b = b"r27-equal-len-payload-BBBB" * 6
    assert len(payload_a) == len(payload_b) and payload_a != payload_b
    vid_a = b"\x00\x00\x00\x18ftypmp42r27-eq-vid-AAAA" * 6
    vid_b = b"\x00\x00\x00\x18ftypmp42r27-eq-vid-BBBB" * 6
    assert len(vid_a) == len(vid_b) and vid_a != vid_b
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()
    sha_vid_a = hashlib.sha256(vid_a).hexdigest()

    def _attach_transcript_raw(svc, rid: str, cid: str, source_audio_sha: str) -> None:
        cap_dir = svc.cfg.library_root / "objects" / rid / "captures" / cid
        cap_dir.mkdir(parents=True, exist_ok=True)
        tr_rel = f"captures/{cid}/transcript-r27test1.raw.json"
        tr_path = svc.cfg.library_root / "objects" / rid / tr_rel
        tr_bytes = json.dumps(
            {
                "source_audio_sha256": source_audio_sha,
                "engine": "omlx",
                "model_revision": "test",
                "language": "zh",
                "segments": [],
                "coverage_status": "complete",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        tr_path.write_bytes(tr_bytes)
        tr_sha = hashlib.sha256(tr_bytes).hexdigest()
        manifest_path = svc.cfg.library_root / "objects" / rid / "manifest.json"
        mdoc = json.loads(manifest_path.read_text(encoding="utf-8"))
        mdoc.setdefault("artifacts", []).append(
            {
                "kind": "transcript_raw",
                "path": tr_rel,
                "mime": "application/json",
                "bytes": len(tr_bytes),
                "sha256": tr_sha,
                "model_revision": "test",
                "prompt_version": None,
            }
        )
        manifest_path.write_text(json.dumps(mdoc, ensure_ascii=False), encoding="utf-8")
        with svc.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
                "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
                (new_ulid(), cid, tr_rel, len(tr_bytes), tr_sha),
            )
            conn.commit()

    # Case 1 (R27-B01): Job event expects A (temp source gone), while marker for SAME job_id,
    # dest_b, AND transcript_raw all point to equal-length B. Reconcile & worker MUST reject B!
    c1_dir = tmp_path / "r27_b01_reconcile_job_event_digest_mismatch"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, job_id1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R27B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    _attach_transcript_raw(svc1, rid1, cid1, sha_b)
    dest_rel1 = f"captures/{cid1}/wrong_b.m4a"
    dest_file1 = root1 / "objects" / rid1 / dest_rel1
    dest_file1.write_bytes(payload_b)
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_b[:16]}__{job_id1}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": job_id1,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "wrong_b.m4a",
                "rel": dest_rel1,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": None,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "source_rel": None,
                        },
                    }
                ),
                aid1,
            ),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root1) == 0

    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert marker1.is_file()
        assert dest_file1.is_file() and dest_file1.read_bytes() == payload_b
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Case 2 (R27-B02): Registered video_cache '.m4a' has explicit mime='video/mp4'; legacy marker
    # claims audio/mp4 with dest already copied and created_dest=True. Rejection MUST NOT mutate
    # manifest.json before failing!
    c2_dir = tmp_path / "r27_b02_video_mime_does_not_dirty_manifest"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    worker2 = AsrWorker(svc2)
    rid2, cid2, _jid2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R27B02002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    cache_rel2 = f"cache/media/{rid2}/stream.m4a"
    cache_file2 = root2 / cache_rel2
    cache_file2.parent.mkdir(parents=True, exist_ok=True)
    cache_file2.write_bytes(payload_a)
    dest_rel2 = f"captures/{cid2}/stream.m4a"
    dest_file2 = root2 / "objects" / rid2 / dest_rel2
    dest_file2.parent.mkdir(parents=True, exist_ok=True)
    dest_file2.write_bytes(payload_a)
    marker_dir2 = root2 / _PENDING_RETENTION_DIR
    marker_dir2.mkdir(parents=True, exist_ok=True)
    marker2 = marker_dir2 / f"{rid2}__{cid2}__{sha_a[:16]}.json"
    marker2.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid2,
                "capture_id": cid2,
                "name": "stream.m4a",
                "rel": dest_rel2,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": cache_rel2,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    manifest_path2 = root2 / "objects" / rid2 / "manifest.json"
    orig_manifest_bytes2 = manifest_path2.read_bytes()
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid2, cache_rel2, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"documents_n": 1, "keep_audio": True}), aid2),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root2) == 0

    for _ in range(2):
        assert worker2.recover_interrupted() == 0
        assert manifest_path2.read_bytes() == orig_manifest_bytes2
        assert marker2.is_file()
        assert cache_file2.is_file() and cache_file2.read_bytes() == payload_a
        with svc2.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid2,),
                ).fetchone()
                is None
            )
            arow2 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid2,)
            ).fetchone()
            assert arow2 is not None and arow2["state"] == "partial"

    # Case 3 (R27-B03 + R27-S01 + R27-S02): Missing registered media re-downloaded at the EXACT
    # same path with equal-length different bytes MUST raise schema_mismatch in _register_media
    # and propagate through _vision_media_fetcher -> run_vision_sampling UNAVAILABLE!
    c3_dir = tmp_path / "r27_b03_redownload_same_path_equal_len_diff_sha"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(
        svc3,
        rid=rid3,
        cid=cid3,
        native_id="BV1R27B03003",
        coverage_mode="metadata_only",
        coverage_complete=0,
        missing=["transcript"],
        job_state="queued",
    )
    same_aud_rel = f"cache/media/{rid3}/{cid3}/audio-{cid3}.m4a"
    same_vid_rel = f"cache/media/{rid3}/video-{cid3}.mp4"
    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid3, same_aud_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid3, same_vid_rel, len(vid_a), sha_vid_a),
        )
        conn.commit()

        class _SchemaMismatchError(RuntimeError):
            category = "schema_mismatch"

        def _mismatch_vision_media(_conn, _rid, *, library_root, policy, capture_id=None):
            del library_root, policy, capture_id
            raise _SchemaMismatchError("re-downloaded media sha mismatch")

        # Vision re-download via _vision_media_fetcher propagates schema_mismatch (R27-S01)!
        monkeypatch.setattr(_TEST_MEDIA_HOOKS, "ensure_vision_media", _mismatch_vision_media)
        with pytest.raises(_SchemaMismatchError) as exc_vid:
            svc3._vision_media_fetcher(conn, rid3, capture_id=cid3)
        assert exc_vid.value.category == "schema_mismatch"
        assert (
            conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND path=?",
                (cid3, same_vid_rel),
            ).fetchone()["sha256"]
            == sha_vid_a
        )

        # End-to-end run_vision_sampling with that fetcher -> UNAVAILABLE(schema_mismatch), 0 OCR!
        (root3 / same_vid_rel).unlink(missing_ok=True)
        job_row3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert job_row3 is not None
        job_id3 = str(job_row3["job_id"])
        queue3 = JobQueue(conn, PolicyEngine(svc3.policy))
        queue3.set_permissions(job_id3, {"vision": True, "cloud_processing": True})
        ocr_calls = 0

        class SpyVision:
            def caps(self):
                return {"model": "spy"}

            def ocr_image(self, *args, **kwargs):
                nonlocal ocr_calls
                ocr_calls += 1
                raise AssertionError("cloud vision must not run on re-downloaded mismatched video")

        monkeypatch.setattr(
            vision_sample_mod,
            "probe_duration",
            lambda _p: (_ for _ in ()).throw(AssertionError("ffmpeg probe must not run")),
        )
        vres = run_vision_sampling(
            conn,
            queue3,
            job_id3,
            library_root=root3,
            policy=svc3.policy,
            provider=SpyVision(),
            resource_id=rid3,
            strategy=UniformStrategy(n_frames=2),
            media_fetcher=lambda c, r: svc3._vision_media_fetcher(c, r, capture_id=cid3),
        )
        assert vres.state == JobState.UNAVAILABLE.value
        assert vres.error_category == "schema_mismatch"
        assert ocr_calls == 0

    # Case 4 (R27-B04): Unbound legacy job (capture_id=NULL) on a multi-capture resource where
    # old capture A has valid audio and latest capture B has NO media (and is authorized for B).
    # run_deep_read MUST locate media strictly on resolved capture B -> needs_file, 0 ASR calls!
    c4_dir = tmp_path / "r27_b04_unbound_job_never_reads_old_capture_media"
    c4_dir.mkdir(parents=True, exist_ok=True)
    svc4 = _make_service(c4_dir)
    root4 = svc4.cfg.library_root
    rid4 = new_ulid()
    cid_old = new_ulid()
    cid_new = new_ulid()
    _seed_bilibili_video(
        svc4,
        rid=rid4,
        cid=cid_old,
        native_id="BV1R27B04004",
        coverage_mode="metadata_only",
        coverage_complete=0,
        missing=["transcript"],
        job_state="awaiting_deep_read",
    )
    old_aud_rel = f"cache/media/{rid4}/old_capture_a.m4a"
    old_aud = root4 / old_aud_rel
    old_aud.parent.mkdir(parents=True, exist_ok=True)
    old_aud.write_bytes(payload_a)
    cap_new_dir = root4 / "objects" / rid4 / "captures" / cid_new
    cap_new_dir.mkdir(parents=True, exist_ok=True)
    with svc4.catalog_connection() as conn:
        conn.execute(
            "UPDATE captures SET captured_at='2026-12-29T00:00:00.000Z' WHERE capture_id=?",
            (cid_old,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, coverage_mode, coverage_complete, missing, dir) "
            "VALUES (?, ?, 'https://www.bilibili.com/video/BV1R27B04004', "
            "'2026-12-30T00:00:00.000Z', 'public', 'metadata_only', 0, '[\"transcript\"]', ?)",
            (cid_new, rid4, f"objects/{rid4}/captures/{cid_new}"),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid_old, old_aud_rel, len(payload_a), sha_a),
        )
        # Unbound legacy job (capture_id IS NULL) + approval bound to latest capture B.
        job_row4 = conn.execute("SELECT job_id FROM jobs WHERE resource_id=?", (rid4,)).fetchone()
        assert job_row4 is not None
        job_id4 = str(job_row4["job_id"])
        conn.execute("UPDATE jobs SET capture_id=NULL WHERE job_id=?", (job_id4,))
        conn.execute(
            "INSERT INTO approval_requests(request_id, resource_id, capture_id, scopes, "
            "requested_by, status, decided_by) "
            "VALUES (?, ?, ?, '[\"asr\"]', 'cli', 'approved', 'cli')",
            (new_ulid(), rid4, cid_new),
        )
        conn.commit()
        queue4 = JobQueue(conn, PolicyEngine(svc4.policy))
        queue4.set_permissions(job_id4, {"asr": True})

        asr_calls4 = 0

        class SpyAsr4:
            provider_name = "spy"
            model_id = "spy-model"

            def transcribe(self, audio_path: Path, *, language: str = "zh"):
                nonlocal asr_calls4
                del audio_path, language
                asr_calls4 += 1
                raise AssertionError("ASR must not transcribe old capture A's audio into capture B")

        out4 = run_deep_read(
            conn,
            queue4,
            job_id4,
            policy=svc4.policy,
            library_root=root4,
            provider=SpyAsr4(),
            resource_id=rid4,
            capture_id=None,
        )
        assert out4.state == JobState.NEEDS_FILE.value
        assert asr_calls4 == 0
        assert (
            conn.execute(
                "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='transcript_raw'", (cid_new,)
            ).fetchone()
            is None
        )


def test_r28_b01_b02_s02_legacy_none_marker_conflict_empty_transcript_and_vision_perm_inheritance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.asr import deep_read as deep_read_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import TranscriptResult, TranscriptSegment
    from siftark.contracts import ContentBlock
    from siftark.jobs import JobQueue, JobState, new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import _PENDING_RETENTION_DIR, reconcile_pending_retention
    from siftark.policy import PolicyEngine
    from siftark.service.indexing import write_blocks
    from siftark.service.stages import register_stage_jobs
    from siftark.vision.sample import ensure_vision_job

    payload_a = b"r28-equal-len-audio-AAAA" * 6
    payload_b = b"r28-equal-len-audio-BBBB" * 6
    assert len(payload_a) == len(payload_b) and payload_a != payload_b
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R28-B01): Legacy job_id=None marker pointing to equal-length B (created_dest=True,
    # dest_b exists, transcript_raw records B), while committed job event records explicit
    # expected_audio=A (temp audio gone). Reconcile & 2 consecutive worker passes MUST preserve
    # dest_b and marker (NEVER delete unique audio B on conflict)!
    c1_dir = tmp_path / "r28_b01_legacy_none_marker_vs_explicit_event"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    worker1 = AsrWorker(svc1)
    rid1, cid1, _jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R28B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    cap_dir1 = root1 / "objects" / rid1 / "captures" / cid1
    cap_dir1.mkdir(parents=True, exist_ok=True)
    tr_rel1 = f"captures/{cid1}/transcript-r28b01.raw.json"
    tr_bytes1 = json.dumps(
        {
            "source_audio_sha256": sha_b,
            "engine": "omlx",
            "model_revision": "test",
            "language": "zh",
            "segments": [],
            "coverage_status": "complete",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    (root1 / "objects" / rid1 / tr_rel1).write_bytes(tr_bytes1)
    tr_sha1 = hashlib.sha256(tr_bytes1).hexdigest()
    mpath1 = root1 / "objects" / rid1 / "manifest.json"
    mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
    mdoc1.setdefault("artifacts", []).append(
        {
            "kind": "transcript_raw",
            "path": tr_rel1,
            "mime": "application/json",
            "bytes": len(tr_bytes1),
            "sha256": tr_sha1,
            "model_revision": "test",
            "prompt_version": None,
        }
    )
    mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
    dest_rel1 = f"captures/{cid1}/only_copy_b.m4a"
    dest_file1 = root1 / "objects" / rid1 / dest_rel1
    dest_file1.write_bytes(payload_b)
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_b[:16]}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "only_copy_b.m4a",
                "rel": dest_rel1,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": None,
                "created_dest": True,
            }
        ),
        encoding="utf-8",
    )
    with svc1.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
            (new_ulid(), cid1, tr_rel1, len(tr_bytes1), tr_sha1),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "documents_n": 1,
                        "keep_audio": True,
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "source_rel": None,
                        },
                    }
                ),
                aid1,
            ),
        )
        conn.commit()
        assert reconcile_pending_retention(conn, root1) == 0

    for _ in range(2):
        assert worker1.recover_interrupted() == 0
        assert dest_file1.is_file() and dest_file1.read_bytes() == payload_b
        assert marker1.is_file()
        with svc1.catalog_connection() as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM artifacts WHERE capture_id=? AND kind='audio' "
                    "AND path LIKE 'captures/%'",
                    (cid1,),
                ).fetchone()
                is None
            )
            arow1 = conn.execute(
                "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
            ).fetchone()
            assert arow1 is not None and arow1["state"] == "partial"

    # Case 2 (R28-B02):
    # 2a: Re-transcribing a capture that already has searchable documents when ASR returns ONLY
    # raw text (0 timestamped segments) MUST NOT wipe existing documents or mark completed!
    # 2b: Partial untimestamped skipped segments MUST mark coverage_complete=0 and action partial!
    c2_dir = tmp_path / "r28_b02_raw_text_only_and_partial_untimestamped"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(
        svc2,
        rid=rid2,
        cid=cid2,
        native_id="BV1R28B02002",
        coverage_mode="local_transcript",
        coverage_complete=0,
        missing=["asr_missing_span:10.0-20.0s"],
        job_state="awaiting_deep_read",
    )
    aud_rel2 = f"cache/media/{rid2}/sample.wav"
    aud_file2 = root2 / aud_rel2
    aud_file2.parent.mkdir(parents=True, exist_ok=True)
    aud_file2.write_bytes(payload_a)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 15.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(lf_mod, "plan_segments", lambda *_a, **_k: [(0.0, 15.0)])
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(deep_read_mod, "probe_duration", lambda _p: 15.0)
    with svc2.catalog_connection() as conn:
        write_blocks(
            conn,
            cid2,
            [
                ContentBlock(
                    ord=0,
                    kind="paragraph",
                    origin="asr",
                    text="先前已保存的可检索转写正文。",
                    start_ms=0,
                    end_ms=5000,
                )
            ],
            basis="prev-r28b02",
            origins={"asr"},
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/wav', ?, ?)",
            (new_ulid(), cid2, aud_rel2, len(payload_a), sha_a),
        )
        job_row2 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid2,)).fetchone()
        assert job_row2 is not None
        job_id2 = str(job_row2["job_id"])
        conn.commit()
        q2 = JobQueue(conn, PolicyEngine(svc2.policy))
        q2.set_permissions(job_id2, {"asr": True})

        class RawTextOnlyAsr:
            provider_name = "omlx"
            model_id = "raw-only-r28b02"

            def transcribe(self, audio_path: Path, *, language: str = "zh") -> TranscriptResult:
                del audio_path, language
                return TranscriptResult(
                    segments=(),
                    raw_text="只有纯文本没有时间戳",
                    time_alignment="none",
                    coverage_status="complete",
                    model_revision="raw-only-r28b02",
                    error_category=None,
                )

        out2a = deep_read_mod.run_deep_read(
            conn,
            q2,
            job_id2,
            policy=svc2.policy,
            library_root=root2,
            provider=RawTextOnlyAsr(),
            resource_id=rid2,
            capture_id=cid2,
        )
        assert out2a.state == JobState.RETRYABLE_FAILURE.value
        assert out2a.error_category == "asr_failed"
        assert out2a.documents_n == 0
        # Existing searchable document & coverage MUST remain intact (and retry stays open)!
        from siftark.service.indexing import summary_input_blocks

        cur_docs = summary_input_blocks(conn, cid2)
        assert len(cur_docs) == 1 and "先前已保存的可检索转写正文" in cur_docs[0]["text"]
        cap2 = conn.execute(
            "SELECT coverage_mode, coverage_complete FROM captures WHERE capture_id=?", (cid2,)
        ).fetchone()
        assert cap2["coverage_mode"] == "local_transcript" and cap2["coverage_complete"] == 0
        from siftark.service.resource_state import inspect_resource_state

        st2a = inspect_resource_state(
            conn, root2, svc2.policy, resource_id=rid2, capture_id=cid2, probe_provider=False
        )
        assert st2a["transcription"]["state"] == "transcribed_partial"
        assert st2a["transcription"]["can_request_local"] is True

        # 2b: Partial untimestamped skipped segment -> coverage_complete=0 + worker action partial.
        jid2b = q2.new_job(rid2, kind="asr")
        q2.set_permissions(jid2b, {"asr": True})
        conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (cid2, jid2b))
        conn.commit()
        seen_final: list[tuple[tuple[str, ...], int]] = []

        class PartialUntimedAsr:
            provider_name = "omlx"
            model_id = "partial-untimed-r28b02"

            def transcribe(self, audio_path: Path, *, language: str = "zh") -> TranscriptResult:
                del audio_path, language
                return TranscriptResult(
                    segments=(
                        TranscriptSegment(start_ms=0, end_ms=5000, text="有时间戳片段"),
                        TranscriptSegment(start_ms=None, end_ms=None, text="无时间戳被跳过片段"),
                    ),
                    raw_text="有时间戳片段\n无时间戳被跳过片段",
                    time_alignment="segment",
                    coverage_status="complete",
                    model_revision="partial-untimed-r28b02",
                    error_category=None,
                )

        out2b = deep_read_mod.run_deep_read(
            conn,
            q2,
            jid2b,
            policy=svc2.policy,
            library_root=root2,
            provider=PartialUntimedAsr(),
            resource_id=rid2,
            capture_id=cid2,
            finalize_in_tx=lambda _c, miss, n, _kp, _ea=None: seen_final.append((miss, n)),
        )
        assert out2b.state == JobState.COMPLETED.value
        assert any(m.startswith("untimestamped_segments:") for m in out2b.missing)
        cap2b = conn.execute(
            "SELECT coverage_complete, missing FROM captures WHERE capture_id=?", (cid2,)
        ).fetchone()
        assert cap2b["coverage_complete"] == 0
        from siftark.jobs.asr_worker import _has_asr_partial_missing

        assert seen_final and _has_asr_partial_missing(seen_final[0][0])

    # Case 3 (R28-S02): ensure_vision_job skips empty-permissions '{}' index stage jobs so
    # approved vision permissions on the same capture are preserved!
    c3_dir = tmp_path / "r28_s02_vision_perm_inheritance_past_index_job"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(svc3, rid=rid3, cid=cid3, native_id="BV1R28S02003", job_state="completed")
    with svc3.catalog_connection() as conn:
        job_row3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert job_row3 is not None
        q3 = JobQueue(conn, PolicyEngine(svc3.policy))
        q3.set_permissions(str(job_row3["job_id"]), {"vision": True, "cloud_processing": True})
        register_stage_jobs(conn, rid3, cid3, kinds=("index",))
        vis_jid = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        vis_job = q3.get(vis_jid)
        assert vis_job is not None
        vis_perms = json.loads(vis_job.permissions)
        assert vis_perms.get("vision") is True and vis_perms.get("cloud_processing") is True


def test_r29_b01_s01_s02_keep_audio_partial_untimestamped_cache_miss_and_vision_past_asr(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.asr import deep_read as dr_mod
    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import TranscriptResult, TranscriptSegment
    from siftark.jobs import JobQueue, new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.policy import PolicyEngine
    from siftark.service.resource_state import inspect_resource_state
    from siftark.service.stages import register_stage_jobs
    from siftark.vision.sample import ensure_vision_job

    # Case 1 (R29-B01): Real AsrWorker.run_once() with keep_audio=True and mixed
    # timestamped + untimestamped segments MUST keep audio retained AND land
    # action_requests.state='partial' (consistent with coverage_complete=0), and
    # recover_interrupted() MUST preserve 'partial'.
    c1_dir = tmp_path / "r29_b01_keep_audio_partial_untimestamped"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1 = new_ulid()
    cid1 = new_ulid()
    _seed_bilibili_video(svc1, rid=rid1, cid=cid1, native_id="BV1R29B01001")
    req1 = request_transcription_action(
        svc1,
        InteractionContext(caller="agent"),
        resource_id=rid1,
        capture_id=cid1,
        keep_audio=True,
    )
    aid1 = req1["action_id"]
    conf1 = confirm_action(
        svc1, InteractionContext(caller="desktop_human"), action_id=aid1, keep_audio=True
    )
    jid1 = conf1["execution_job_id"]
    audio_bytes = b"r29-b01-kept-audio-payload" * 8
    audio_sha = hashlib.sha256(audio_bytes).hexdigest()

    def _fetch_audio(_c, _r, *, library_root, policy, work_dir, runner=None):
        del library_root, policy, runner
        work_dir.mkdir(parents=True, exist_ok=True)
        out = work_dir / "audio.m4a"
        out.write_bytes(audio_bytes)
        return out

    class _MixedUntimedAsr:
        provider_name = "omlx"
        model_id = "r29-b01-mixed"

        def transcribe(self, audio_path: Path, *, language: str = "zh") -> TranscriptResult:
            del audio_path, language
            return TranscriptResult(
                segments=(
                    TranscriptSegment(start_ms=0, end_ms=5000, text="有效带时间戳正文"),
                    TranscriptSegment(start_ms=None, end_ms=None, text="无时间戳被跳过段落"),
                ),
                raw_text="有效带时间戳正文\n无时间戳被跳过段落",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="r29-b01-mixed",
                error_category=None,
            )

    monkeypatch.setattr(_TEST_MEDIA_HOOKS, "fetch_temporary_audio", _fetch_audio)
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 15.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(lf_mod, "plan_segments", lambda *_a, **_k: [(0.0, 15.0)])
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    monkeypatch.setattr(dr_mod, "probe_duration", lambda _p: 15.0)

    worker1 = AsrWorker(svc1, provider_factory=lambda _p: _MixedUntimedAsr())
    res1 = worker1.run_once()
    assert res1 is not None and res1["state"] == "completed"
    assert not (root1 / "cache" / "media" / rid1 / f"tmp-asr-{jid1}").exists()
    with svc1.catalog_connection() as conn:
        cap1 = conn.execute(
            "SELECT coverage_complete, missing FROM captures WHERE capture_id=?", (cid1,)
        ).fetchone()
        assert cap1["coverage_complete"] == 0
        assert any(
            m.startswith("untimestamped_segments:") for m in json.loads(cap1["missing"] or "[]")
        )
        act1 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act1["state"] == "partial"
        ev1 = conn.execute(
            "SELECT event_type FROM action_events WHERE action_id=? "
            "ORDER BY created_at DESC, event_id DESC LIMIT 1",
            (aid1,),
        ).fetchone()
        assert ev1["event_type"] == "partial"
        aud1 = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
        ).fetchone()
        assert aud1 is not None and aud1["sha256"] == audio_sha
        assert (root1 / "objects" / rid1 / aud1["path"]).is_file()
        st1 = inspect_resource_state(
            conn, root1, svc1.policy, resource_id=rid1, capture_id=cid1, probe_provider=False
        )
        assert st1["transcription"]["state"] == "transcribed_partial"
        assert st1["transcription"]["can_request_local"] is True
    worker1.recover_interrupted()
    with svc1.catalog_connection() as conn:
        act1_after = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act1_after["state"] == "partial"

    # Case 2 (R29-S01): Raw-text-only ASR response MUST NOT poison AsrCache; immediate retry
    # with identical audio/model/params calls the provider again and caches valid result.
    c2_dir = tmp_path / "r29_s01_raw_text_only_cache_miss"
    c2_dir.mkdir(parents=True, exist_ok=True)
    aud2 = c2_dir / "sample.wav"
    aud2.write_bytes(b"r29-s01-audio-bytes")
    calls2: list[int] = []

    class _FlakyUntimedAsr:
        provider_name = "omlx"
        model_id = "r29-s01-model"

        def transcribe(self, audio_path: Path, *, language: str = "zh") -> TranscriptResult:
            del audio_path, language
            calls2.append(1)
            if len(calls2) == 1:
                return TranscriptResult(
                    segments=(),
                    raw_text="第一次只返回纯文本无时间戳",
                    time_alignment="none",
                    coverage_status="complete",
                    model_revision="r29-s01-model",
                    error_category=None,
                )
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="第二次正常带时间戳"),),
                raw_text="第二次正常带时间戳",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="r29-s01-model",
                error_category=None,
            )

    prov2 = _FlakyUntimedAsr()
    out_r1 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert out_r1.cache_hit is False and len(calls2) == 1
    out_r2 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert out_r2.cache_hit is False and len(calls2) == 2
    assert len(out_r2.result.result.segments) == 1
    out_r3 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert out_r3.cache_hit is True and len(calls2) == 2

    # Case 3 (R29-S02): capture (vision=True) -> asr (asr=True, vision=False) -> index ({})
    # MUST NOT shadow capture's vision approval; explicit later vision revocation IS respected.
    c3_dir = tmp_path / "r29_s02_vision_perm_past_asr_and_index"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(svc3, rid=rid3, cid=cid3, native_id="BV1R29S02003", job_state="completed")
    with svc3.catalog_connection() as conn:
        cap_job3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert cap_job3 is not None
        q3 = JobQueue(conn, PolicyEngine(svc3.policy))
        q3.set_permissions(str(cap_job3["job_id"]), {"vision": True, "cloud_processing": True})
        asr_jid3 = q3.new_job(rid3, kind="asr")
        q3.set_permissions(asr_jid3, {"asr": True, "vision": False, "cloud_processing": False})
        conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (cid3, asr_jid3))
        conn.commit()
        register_stage_jobs(conn, rid3, cid3, kinds=("index",))
        vis_jid1 = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        vis_perms1 = json.loads(q3.get(vis_jid1).permissions)
        assert vis_perms1.get("vision") is True and vis_perms1.get("cloud_processing") is True
        # Explicit revocation on latest vision job MUST still be respected on subsequent run.
        conn.execute("UPDATE jobs SET state='completed' WHERE job_id=?", (vis_jid1,))
        conn.commit()
        q3.set_permissions(vis_jid1, {"asr": False, "vision": False, "cloud_processing": False})
        vis_jid2 = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        assert vis_jid2 != vis_jid1
        vis_perms2 = json.loads(q3.get(vis_jid2).permissions)
        assert vis_perms2.get("vision") is False


def test_r30_b01_s01_s02_backup_restore_pending_retained_audio_cache_schema_and_unbound_vision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.asr import longform as lf_mod
    from siftark.asr.provider import TranscriptResult, TranscriptSegment
    from siftark.jobs import JobQueue, new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import _PENDING_RETENTION_DIR
    from siftark.policy import PolicyEngine
    from siftark.service.backup import (
        FAILURE_MARKER_NAME,
        MANIFEST_NAME,
        create_backup,
        restore_backup,
        restore_check,
    )
    from siftark.service.stages import register_stage_jobs
    from siftark.vision.sample import ensure_vision_job

    # Case 1a (R30-B01): Pending keep_audio=True job whose unique audio is still in
    # cache/media/<rid>/tmp-asr-<job_id>/ MUST be backed up with SHA verification,
    # restored cleanly to a new directory, and recovered into objects/ by AsrWorker!
    c1_dir = tmp_path / "r30_b01_pending_audio_backup_restore"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    audio_payload = b"r30-b01-unique-pending-audio" * 8
    audio_sha = hashlib.sha256(audio_payload).hexdigest()
    rid1, cid1, jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R30B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=audio_payload,
    )
    tmp_files = [p for p in tmp1.iterdir() if p.is_file()]
    assert len(tmp_files) == 1
    tmp_audio_rel = tmp_files[0].relative_to(root1).as_posix()
    assert (root1 / tmp_audio_rel).is_file()

    bk_dir = tmp_path / "r30_b01_backup"
    bk_res = create_backup(svc1, bk_dir)
    assert bk_res.ok is True and bk_res.manifest_path is not None
    assert restore_check(bk_dir).ok is True
    bk_manifest = json.loads((bk_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert tmp_audio_rel in bk_manifest["files"]
    assert bk_manifest["files"][tmp_audio_rel]["sha256"] == audio_sha

    restored_root = tmp_path / "r30_b01_restored"
    rc = restore_backup(bk_dir, restored_root)
    assert rc.ok is True
    assert (restored_root / tmp_audio_rel).is_file()
    assert hashlib.sha256((restored_root / tmp_audio_rel).read_bytes()).hexdigest() == audio_sha

    restored_svc = ClipService(LibraryConfig(library_root=restored_root))
    AsrWorker(restored_svc).recover_interrupted()
    assert not (restored_root / f"cache/media/{rid1}/tmp-asr-{jid1}").exists()
    with restored_svc.catalog_connection() as conn:
        art = conn.execute(
            "SELECT path, sha256, bytes FROM artifacts WHERE capture_id=? AND kind='audio'",
            (cid1,),
        ).fetchone()
        assert art is not None and art["sha256"] == audio_sha and art["bytes"] == len(audio_payload)
        saved_obj = restored_root / "objects" / rid1 / art["path"]
        assert saved_obj.is_file()
        assert hashlib.sha256(saved_obj.read_bytes()).hexdigest() == audio_sha
        act = conn.execute(
            "SELECT state, error_category FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act["state"] == "completed" and act["error_category"] is None
        job = conn.execute("SELECT state FROM jobs WHERE job_id=?", (jid1,)).fetchone()
        assert job["state"] == "completed"

    # Case 1b (R30-B01 fail-closed): If unique temp audio is missing before backup,
    # backup MUST fail closed (ok=False, BACKUP-FAILED.txt, no manifest.json).
    for f in list(tmp1.iterdir()):
        f.unlink()
    bk_bad_dir = tmp_path / "r30_b01_backup_missing"
    bk_bad = create_backup(svc1, bk_bad_dir)
    assert bk_bad.ok is False and bk_bad.manifest_path is None
    assert (bk_bad_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk_bad_dir / MANIFEST_NAME).exists()

    # Case 1c (R30-B01 pending marker): Pending retention marker in .pending-retention
    # MUST be backed up, restored to a new directory, and reconciled cleanly.
    c1c_dir = tmp_path / "r30_b01_pending_marker_backup"
    c1c_dir.mkdir(parents=True, exist_ok=True)
    svc1c = _make_service(c1c_dir)
    root1c = svc1c.cfg.library_root
    rid1c, cid1c, jid1c, aid1c, tmp1c = _seed_committed_asr_job(
        svc1c,
        native_id="BV1R30B01002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=audio_payload,
    )
    for f in list(tmp1c.iterdir()):
        f.unlink()
    dest_rel1c = f"captures/{cid1c}/audio.m4a"
    dest_obj1c = root1c / "objects" / rid1c / dest_rel1c
    dest_obj1c.parent.mkdir(parents=True, exist_ok=True)
    dest_obj1c.write_bytes(audio_payload)
    marker_dir1c = root1c / _PENDING_RETENTION_DIR
    marker_dir1c.mkdir(parents=True, exist_ok=True)
    marker1c = marker_dir1c / f"{rid1c}__{cid1c}__{audio_sha[:16]}__{jid1c}.json"
    marker1c.write_text(
        json.dumps(
            {
                "job_id": jid1c,
                "resource_id": rid1c,
                "capture_id": cid1c,
                "name": "audio.m4a",
                "rel": dest_rel1c,
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(audio_payload),
                "sha256": audio_sha,
                "src_rel": None,
                "created_dest": True,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bk1c_dir = tmp_path / "r30_b01_backup_marker"
    bk1c = create_backup(svc1c, bk1c_dir)
    assert bk1c.ok is True and restore_check(bk1c_dir).ok is True
    restored1c = tmp_path / "r30_b01_restored_marker"
    assert restore_backup(bk1c_dir, restored1c).ok is True
    restored1c_svc = ClipService(LibraryConfig(library_root=restored1c))
    AsrWorker(restored1c_svc).recover_interrupted()
    with restored1c_svc.catalog_connection() as conn:
        art1c = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1c,)
        ).fetchone()
        assert art1c is not None and art1c["sha256"] == audio_sha
        act1c = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1c,)
        ).fetchone()
        assert act1c["state"] == "completed"

    # Case 2 (R30-S01): Mixed valid segment + empty-string timestamped segment MUST NOT
    # poison AsrCache so retry with identical params calls provider again.
    c2_dir = tmp_path / "r30_s01_empty_segment_cache_guard"
    c2_dir.mkdir(parents=True, exist_ok=True)
    aud2 = c2_dir / "sample.wav"
    aud2.write_bytes(b"r30-s01-audio")
    monkeypatch.setattr(lf_mod, "probe_duration", lambda _p: 15.0)
    monkeypatch.setattr(lf_mod, "detect_pauses", lambda _p, **kw: ())
    monkeypatch.setattr(lf_mod, "plan_segments", lambda *_a, **_k: [(0.0, 15.0)])
    monkeypatch.setattr(
        lf_mod,
        "extract_segment",
        lambda src, _s, _e, dst: dst.write_bytes(Path(src).read_bytes()),
    )
    calls2: list[int] = []

    class _MixedEmptySegAsr:
        provider_name = "omlx"
        model_id = "r30-s01-model"

        def transcribe(self, audio_path: Path, *, language: str = "zh") -> TranscriptResult:
            del audio_path, language
            calls2.append(1)
            if len(calls2) == 1:
                return TranscriptResult(
                    segments=(
                        TranscriptSegment(start_ms=0, end_ms=5000, text="正常正文"),
                        TranscriptSegment(start_ms=5000, end_ms=6000, text=""),
                    ),
                    raw_text="正常正文",
                    time_alignment="segment",
                    coverage_status="complete",
                    model_revision="r30-s01-model",
                    error_category=None,
                )
            return TranscriptResult(
                segments=(TranscriptSegment(start_ms=0, end_ms=5000, text="正常正文"),),
                raw_text="正常正文",
                time_alignment="segment",
                coverage_status="complete",
                model_revision="r30-s01-model",
                error_category=None,
            )

    prov2 = _MixedEmptySegAsr()
    o1 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert o1.cache_hit is False and len(calls2) == 1
    o2 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert o2.cache_hit is False and len(calls2) == 2
    o3 = lf_mod.transcribe_long(prov2, aud2, cache_root=c2_dir)
    assert o3.cache_hit is True and len(calls2) == 2

    # Case 3 (R30-S02): Single-capture unbound historical capture job (vision=True) + bound
    # empty '{}' index job MUST fall through to unbound capture job rather than shadowing with {}.
    c3_dir = tmp_path / "r30_s02_unbound_capture_with_bound_index"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(svc3, rid=rid3, cid=cid3, native_id="BV1R30S02003", job_state="completed")
    with svc3.catalog_connection() as conn:
        cap_job3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert cap_job3 is not None
        q3 = JobQueue(conn, PolicyEngine(svc3.policy))
        q3.set_permissions(str(cap_job3["job_id"]), {"vision": True, "cloud_processing": True})
        conn.execute("UPDATE jobs SET capture_id=NULL WHERE job_id=?", (cap_job3["job_id"],))
        conn.commit()
        register_stage_jobs(conn, rid3, cid3, kinds=("index",))
        vis_jid = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        vis_perms = json.loads(q3.get(vis_jid).permissions)
        assert vis_perms.get("vision") is True and vis_perms.get("cloud_processing") is True


def test_r31_b01_s01_s02_legacy_audio_b_over_existing_a_marker_conflict_and_unbound_vision_past_asr(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import JobQueue, new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media.retention import _PENDING_RETENTION_DIR
    from siftark.policy import PolicyEngine
    from siftark.service.backup import (
        FAILURE_MARKER_NAME,
        MANIFEST_NAME,
        create_backup,
        restore_backup,
        restore_check,
    )
    from siftark.service.stages import register_stage_jobs
    from siftark.vision.sample import ensure_vision_job

    payload_a = b"r31-historical-retained-audio-A" * 8
    payload_b = b"r31-new-unique-temp-audio-BBBBB" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R31-B01): Legacy transcript_committed (NO expected_audio, NO transcript_raw sha),
    # capture ALREADY has verified retained audio A in objects/, while current job's tmp-asr dir
    # holds unique new audio B. Backup MUST include B (NOT be masked by A!), restore it, and
    # AsrWorker.recover_interrupted() on the restored library MUST retain B into objects/!
    c1_dir = tmp_path / "r31_b01_legacy_b_over_existing_a"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R31B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    # Strip expected_audio from transcript_committed to simulate legacy event without digest.
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        # Seed pre-existing historical retained audio A in objects/ + artifacts + manifest.
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()
    tmp_files = [p for p in tmp1.iterdir() if p.is_file()]
    assert len(tmp_files) == 1
    tmp_b_rel = tmp_files[0].relative_to(root1).as_posix()

    bk1_dir = tmp_path / "r31_b01_backup"
    bk1 = create_backup(svc1, bk1_dir)
    assert bk1.ok is True and restore_check(bk1_dir).ok is True
    bk1_manifest = json.loads((bk1_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert tmp_b_rel in bk1_manifest["files"]
    assert bk1_manifest["files"][tmp_b_rel]["sha256"] == sha_b

    restored1 = tmp_path / "r31_b01_restored"
    assert restore_backup(bk1_dir, restored1).ok is True
    restored_svc1 = ClipService(LibraryConfig(library_root=restored1))
    AsrWorker(restored_svc1).recover_interrupted()
    assert not (restored1 / f"cache/media/{rid1}/tmp-asr-{jid1}").exists()
    with restored_svc1.catalog_connection() as conn:
        arts = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
        ).fetchall()
        shas = {r["sha256"] for r in arts}
        assert sha_a in shas and sha_b in shas
        row_b = next(r for r in arts if r["sha256"] == sha_b)
        assert (
            hashlib.sha256((restored1 / "objects" / rid1 / row_b["path"]).read_bytes()).hexdigest()
            == sha_b
        )
        act1 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act1["state"] == "completed"

    # Case 2 (R31-S01): Legacy job_id=None marker pointing to A conflicts with unique temp audio B
    # on a legacy event without expected_audio -> backup MUST fail closed (matching retention.py).
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    (marker_dir1 / f"{rid1}__{cid1}__{sha_a[:16]}.json").write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "old_audio_a.m4a",
                "rel": f"captures/{cid1}/old_audio_a.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": None,
                "created_dest": False,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    bk_conflict_dir = tmp_path / "r31_s01_backup_conflict"
    bk_conflict = create_backup(svc1, bk_conflict_dir)
    assert bk_conflict.ok is False and bk_conflict.manifest_path is None
    assert (bk_conflict_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk_conflict_dir / MANIFEST_NAME).exists()

    # Case 3 (R31-S02): Single-capture unbound historical capture job (vision=True) + bound ASR
    # job (asr=True, vision=False) + bound empty '{}' index job MUST still inherit unbound
    # capture's vision=True; explicit bound vision revocation MUST still win.
    c3_dir = tmp_path / "r31_s02_unbound_capture_past_bound_asr_and_index"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    rid3 = new_ulid()
    cid3 = new_ulid()
    _seed_bilibili_video(svc3, rid=rid3, cid=cid3, native_id="BV1R31S02003", job_state="completed")
    with svc3.catalog_connection() as conn:
        cap_job3 = conn.execute("SELECT job_id FROM jobs WHERE capture_id=?", (cid3,)).fetchone()
        assert cap_job3 is not None
        q3 = JobQueue(conn, PolicyEngine(svc3.policy))
        q3.set_permissions(str(cap_job3["job_id"]), {"vision": True, "cloud_processing": True})
        conn.execute("UPDATE jobs SET capture_id=NULL WHERE job_id=?", (cap_job3["job_id"],))
        conn.commit()
        asr_jid3 = q3.new_job(rid3, kind="asr")
        q3.set_permissions(asr_jid3, {"asr": True, "vision": False, "cloud_processing": False})
        conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (cid3, asr_jid3))
        conn.commit()
        register_stage_jobs(conn, rid3, cid3, kinds=("index",))
        vis_jid1 = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        vis_perms1 = json.loads(q3.get(vis_jid1).permissions)
        assert vis_perms1.get("vision") is True and vis_perms1.get("cloud_processing") is True
        # Explicit bound vision revocation MUST override unbound capture approval.
        conn.execute("UPDATE jobs SET state='completed' WHERE job_id=?", (vis_jid1,))
        conn.commit()
        q3.set_permissions(vis_jid1, {"asr": False, "vision": False, "cloud_processing": False})
        vis_jid2 = ensure_vision_job(
            conn,
            q3,
            rid3,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
            capture_id=cid3,
        )
        assert vis_jid2 != vis_jid1
        vis_perms2 = json.loads(q3.get(vis_jid2).permissions)
        assert vis_perms2.get("vision") is False


def test_r32_b01_s01_shared_wav_over_existing_a_and_early_expected_source_check(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.service.backup import (
        FAILURE_MARKER_NAME,
        MANIFEST_NAME,
        create_backup,
        restore_backup,
        restore_check,
    )

    payload_a = b"r32-historical-retained-audio-AA" * 8
    payload_b = b"r32-shared-wav-pending-audio-BBB" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R32-B01): Legacy committed keep_audio=True event (no expected_audio, no
    # transcript_raw sha, no markers), existing retained audio A in objects/, empty
    # tmp-asr-<job_id>, unique audio B in shared cache/media/<rid>/audio-<cid>.wav.
    # Backup MUST include B, restore to new dir, and recover_interrupted() MUST retain
    # B into objects/ so BOTH A and B exist in objects/ & artifacts.
    c1_dir = tmp_path / "r32_b01_shared_wav_over_existing_a"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R32B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    shared_wav_rel = f"cache/media/{rid1}/audio-{cid1}.wav"
    shared_wav = root1 / shared_wav_rel
    shared_wav.parent.mkdir(parents=True, exist_ok=True)
    shared_wav.write_bytes(payload_b)

    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()

    bk1_dir = tmp_path / "r32_b01_backup"
    bk1 = create_backup(svc1, bk1_dir)
    assert bk1.ok is True and restore_check(bk1_dir).ok is True
    bk1_manifest = json.loads((bk1_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert shared_wav_rel in bk1_manifest["files"]
    assert bk1_manifest["files"][shared_wav_rel]["sha256"] == sha_b

    restored1 = tmp_path / "r32_b01_restored"
    assert restore_backup(bk1_dir, restored1).ok is True
    restored_svc1 = ClipService(LibraryConfig(library_root=restored1))
    AsrWorker(restored_svc1).recover_interrupted()
    with restored_svc1.catalog_connection() as conn:
        arts = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
        ).fetchall()
        shas = {r["sha256"] for r in arts}
        assert sha_a in shas and sha_b in shas
        row_a = next(r for r in arts if r["sha256"] == sha_a)
        row_b = next(r for r in arts if r["sha256"] == sha_b)
        assert (
            hashlib.sha256((restored1 / "objects" / rid1 / row_a["path"]).read_bytes()).hexdigest()
            == sha_a
        )
        assert (
            hashlib.sha256((restored1 / "objects" / rid1 / row_b["path"]).read_bytes()).hexdigest()
            == sha_b
        )
        act1 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act1["state"] == "completed"

    # Case 2 (R32-S01): Even when objects/ ALREADY has verified audio A matching expected_audio,
    # a mutated explicit expected_source_rel on disk MUST fail backup closed before early return.
    c2_dir = tmp_path / "r32_s01_mutated_explicit_source_before_early_return"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    rid2, cid2, jid2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R32S01002",
        job_state="completed",
        action_state="completed",
        action_error=None,
        payload=payload_a,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    mutated_rel = f"cache/media/{rid2}/mutated_src.m4a"
    mutated_path = root2 / mutated_rel
    mutated_path.parent.mkdir(parents=True, exist_ok=True)
    mutated_path.write_bytes(b"corrupted-different-bytes-r32s01")
    with svc2.catalog_connection() as conn:
        rel_a2 = f"captures/{cid2}/retained_a.m4a"
        obj_a2 = root2 / "objects" / rid2 / rel_a2
        obj_a2.parent.mkdir(parents=True, exist_ok=True)
        obj_a2.write_bytes(payload_a)
        mpath2 = root2 / "objects" / rid2 / "manifest.json"
        mdoc2 = json.loads(mpath2.read_text(encoding="utf-8"))
        mdoc2.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a2,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath2.write_text(json.dumps(mdoc2, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid2, rel_a2, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "keep_audio": True,
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "mutated_src.m4a",
                            "source_in_objects": False,
                            "source_rel": mutated_rel,
                        },
                    }
                ),
                aid2,
            ),
        )
        conn.commit()
    bk2_dir = tmp_path / "r32_s01_backup_mutated"
    bk2 = create_backup(svc2, bk2_dir)
    assert bk2.ok is False and bk2.manifest_path is None
    assert (bk2_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk2_dir / MANIFEST_NAME).exists()


def test_r33_b01_s01_s02_failed_retention_preserves_shared_wav_and_guards(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media import retention as ret_mod
    from siftark.service.backup import (
        FAILURE_MARKER_NAME,
        MANIFEST_NAME,
        create_backup,
    )

    payload_a = b"r33-historical-retained-audio-AA" * 8
    payload_b = b"r33-shared-wav-unique-audio-BBBB" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R33-B01): Legacy keep_audio=True event (no expected_audio), verified A in objects/,
    # unique B in shared cache/media/<rid>/audio-<cid>.wav. Inject transient OSError on first
    # copy -> orphan sweep MUST NOT delete B, and second recovery MUST retain B alongside A!
    c1_dir = tmp_path / "r33_b01_failed_retention_preserves_shared_wav"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R33B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    shared_wav = root1 / "cache" / "media" / rid1 / f"audio-{cid1}.wav"
    shared_wav.parent.mkdir(parents=True, exist_ok=True)
    shared_wav.write_bytes(payload_b)
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        conn.execute("UPDATE action_grants SET state='consumed' WHERE action_id=?", (aid1,))
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()

    orig_copy = ret_mod._atomic_stream_copy
    fail_once = {"remaining": 1}

    def _flaky_copy(src: Path, dest: Path) -> None:
        if fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise OSError("No space left on device")
        orig_copy(src, dest)

    monkeypatch.setattr(ret_mod, "_atomic_stream_copy", _flaky_copy)
    worker1 = AsrWorker(svc1)
    # Pass 1: transient disk error rolls back retention; orphan sweep MUST keep B intact!
    worker1.recover_interrupted()
    assert shared_wav.is_file() and shared_wav.read_bytes() == payload_b
    with svc1.catalog_connection() as conn:
        act_mid = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_mid["state"] == "partial"

    # Pass 2: fault cleared -> retention settles B into objects/ alongside A and completes!
    worker1.recover_interrupted()
    with svc1.catalog_connection() as conn:
        arts = conn.execute(
            "SELECT path, sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
        ).fetchall()
        shas = {r["sha256"] for r in arts}
        assert sha_a in shas and sha_b in shas
        row_b = next(r for r in arts if r["sha256"] == sha_b)
        assert (
            hashlib.sha256((root1 / "objects" / rid1 / row_b["path"]).read_bytes()).hexdigest()
            == sha_b
        )
        act_done = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_done["state"] == "completed"

    # Case 2 (R33-S01): source_in_objects=True with missing objects/ audio MUST fail backup closed
    # even if a matching file exists in cache/media.
    c2_dir = tmp_path / "r33_s01_source_in_objects_missing"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    _rid2, _cid2, _jid2, aid2, _tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R33S01002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    with svc2.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "keep_audio": True,
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "audio.m4a",
                            "source_in_objects": True,
                        },
                    }
                ),
                aid2,
            ),
        )
        conn.commit()
    bk2_dir = tmp_path / "r33_s01_backup"
    bk2 = create_backup(svc2, bk2_dir)
    assert bk2.ok is False and bk2.manifest_path is None
    assert (bk2_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk2_dir / MANIFEST_NAME).exists()

    # Case 3 (R33-S02): Zero-byte unique temp audio candidate MUST be rejected uniformly by
    # resolve_pending_retention_plan and create_backup (never producing an unrecoverable backup).
    c3_dir = tmp_path / "r33_s02_zero_byte_candidate"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    rid3, cid3, jid3, aid3, tmp3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R33S02003",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp3.iterdir()):
        f.write_bytes(b"")
    with svc3.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid3),
        )
        conn.commit()
        with pytest.raises(ret_mod.MediaRetentionError) as exc_info:
            ret_mod.resolve_pending_retention_plan(
                conn,
                svc3.cfg.library_root,
                job_id=jid3,
                resource_id=rid3,
                capture_id=cid3,
            )
        assert exc_info.value.category == "schema_mismatch"
    bk3_dir = tmp_path / "r33_s02_backup"
    bk3 = create_backup(svc3, bk3_dir)
    assert bk3.ok is False and bk3.manifest_path is None
    assert (bk3_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk3_dir / MANIFEST_NAME).exists()


def test_r34_b01_s01_s02_s03_legacy_marker_vs_shared_wav_and_guards(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker, _sweep_orphan_asr_media
    from siftark.media import retention as ret_mod
    from siftark.media.retention import _PENDING_RETENTION_DIR, reconcile_pending_retention
    from siftark.service.backup import FAILURE_MARKER_NAME, MANIFEST_NAME, create_backup

    payload_a = b"r34-historical-audio-AAAAAAAAA" * 8
    payload_b = b"r34-shared-wav-unique-audio-BB" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R34-B01): Legacy keep_audio=True event (no expected_audio, no transcript_raw sha),
    # verified audio A in objects/, legacy job_id=None/src_rel=None marker pointing to A,
    # empty tmp-asr-<job_id>, unique audio B in shared cache/media/<rid>/audio-<cid>.wav.
    # Resolver, backup, standalone reconcile, and worker recovery MUST treat A vs B as conflict,
    # refuse success backup, preserve B & marker, and NOT mark action completed via A!
    c1_dir = tmp_path / "r34_b01_legacy_marker_vs_shared_wav"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R34B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    shared_wav1 = root1 / "cache" / "media" / rid1 / f"audio-{cid1}.wav"
    shared_wav1.parent.mkdir(parents=True, exist_ok=True)
    shared_wav1.write_bytes(payload_b)
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_a[:16]}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": "old_audio_a.m4a",
                "rel": f"captures/{cid1}/old_audio_a.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": None,
                "created_dest": False,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with svc1.catalog_connection() as conn:
        with pytest.raises(ret_mod.MediaRetentionError) as exc1:
            ret_mod.resolve_pending_retention_plan(
                conn, root1, job_id=jid1, resource_id=rid1, capture_id=cid1
            )
        assert exc1.value.category == "schema_mismatch"
        assert reconcile_pending_retention(conn, root1) == 0
    bk1_dir = tmp_path / "r34_b01_backup"
    bk1 = create_backup(svc1, bk1_dir)
    assert bk1.ok is False and bk1.manifest_path is None
    assert (bk1_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk1_dir / MANIFEST_NAME).exists()
    AsrWorker(svc1).recover_interrupted()
    assert shared_wav1.is_file() and shared_wav1.read_bytes() == payload_b
    assert marker1.is_file()
    with svc1.catalog_connection() as conn:
        act1 = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act1["state"] == "partial"

    # Case 2 (R34-S01): Active legacy capture job ('processing') using shared audio-<cid>.wav
    # MUST NOT have its shared WAV deleted by _sweep_orphan_asr_media even if an old dead ASR
    # job exists on the same capture.
    c2_dir = tmp_path / "r34_s01_active_capture_protects_shared_wav"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    rid2 = new_ulid()
    cid2 = new_ulid()
    _seed_bilibili_video(svc2, rid=rid2, cid=cid2, native_id="BV1R34S01002", job_state="processing")
    shared_wav2 = root2 / "cache" / "media" / rid2 / f"audio-{cid2}.wav"
    shared_wav2.parent.mkdir(parents=True, exist_ok=True)
    shared_wav2.write_bytes(payload_b)
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES (?, ?, ?, 'asr', 'retryable_failure', '{}')",
            (new_ulid(), rid2, cid2),
        )
        conn.commit()
        _sweep_orphan_asr_media(conn, root2)
    assert shared_wav2.is_file() and shared_wav2.read_bytes() == payload_b

    # Case 3 (R34-S02): transcript_raw records sha256(b'') with target_bytes=None and a 0-byte
    # temp audio file -> resolver & backup MUST both fail closed!
    c3_dir = tmp_path / "r34_s02_transcript_raw_empty_sha"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3, cid3, jid3, aid3, tmp3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R34S02003",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    empty_sha = hashlib.sha256(b"").hexdigest()
    for f in list(tmp3.iterdir()):
        f.write_bytes(b"")
    tr_rel3 = f"captures/{cid3}/transcript-empty.raw.json"
    tr_bytes3 = json.dumps(
        {
            "source_audio_sha256": empty_sha,
            "engine": "omlx",
            "model_revision": "test",
            "language": "zh",
            "segments": [],
            "coverage_status": "complete",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    (root3 / "objects" / rid3 / tr_rel3).parent.mkdir(parents=True, exist_ok=True)
    (root3 / "objects" / rid3 / tr_rel3).write_bytes(tr_bytes3)
    mpath3 = root3 / "objects" / rid3 / "manifest.json"
    mdoc3 = json.loads(mpath3.read_text(encoding="utf-8"))
    mdoc3.setdefault("artifacts", []).append(
        {
            "kind": "transcript_raw",
            "path": tr_rel3,
            "mime": "application/json",
            "bytes": len(tr_bytes3),
            "sha256": hashlib.sha256(tr_bytes3).hexdigest(),
            "model_revision": "test",
            "prompt_version": None,
        }
    )
    mpath3.write_text(json.dumps(mdoc3, ensure_ascii=False), encoding="utf-8")
    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'transcript_raw', ?, 'application/json', ?, ?)",
            (
                new_ulid(),
                cid3,
                tr_rel3,
                len(tr_bytes3),
                hashlib.sha256(tr_bytes3).hexdigest(),
            ),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid3),
        )
        conn.commit()
        assert ret_mod.transcript_raw_source_audio_shas(conn, root3, rid3, cid3) == (
            {empty_sha},
            False,
        )
        with pytest.raises(ret_mod.MediaRetentionError) as exc3:
            ret_mod.resolve_pending_retention_plan(
                conn, root3, job_id=jid3, resource_id=rid3, capture_id=cid3
            )
        assert exc3.value.category == "schema_mismatch"
    bk3_dir = tmp_path / "r34_s02_backup"
    bk3 = create_backup(svc3, bk3_dir)
    assert bk3.ok is False and bk3.manifest_path is None
    assert (bk3_dir / FAILURE_MARKER_NAME).is_file()

    # Case 4 (R34-S03): is_settled_terminal=True (job=completed, action=partial, error=None,
    # grant=consumed) with legacy keep_audio=True event, verified A in objects/, and unique B
    # in shared audio-<cid>.wav -> Pass 1 transient OSError keeps B intact and does NOT mark
    # settled; Pass 2 retains B alongside A!
    c4_dir = tmp_path / "r34_s03_is_settled_terminal_shared_wav"
    c4_dir.mkdir(parents=True, exist_ok=True)
    svc4 = _make_service(c4_dir)
    root4 = svc4.cfg.library_root
    rid4, cid4, _jid4, aid4, tmp4 = _seed_committed_asr_job(
        svc4,
        native_id="BV1R34S03004",
        job_state="completed",
        action_state="partial",
        action_error=None,
        payload=payload_b,
    )
    for f in list(tmp4.iterdir()):
        f.unlink()
    shared_wav4 = root4 / "cache" / "media" / rid4 / f"audio-{cid4}.wav"
    shared_wav4.parent.mkdir(parents=True, exist_ok=True)
    shared_wav4.write_bytes(payload_b)
    with svc4.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "partial"}), aid4),
        )
        conn.execute("UPDATE action_grants SET state='consumed' WHERE action_id=?", (aid4,))
        rel_a4 = f"captures/{cid4}/old_audio_a.m4a"
        obj_a4 = root4 / "objects" / rid4 / rel_a4
        obj_a4.parent.mkdir(parents=True, exist_ok=True)
        obj_a4.write_bytes(payload_a)
        mpath4 = root4 / "objects" / rid4 / "manifest.json"
        mdoc4 = json.loads(mpath4.read_text(encoding="utf-8"))
        mdoc4.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a4,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath4.write_text(json.dumps(mdoc4, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid4, rel_a4, len(payload_a), sha_a),
        )
        conn.commit()
    orig_copy4 = ret_mod._atomic_stream_copy
    fail4 = {"remaining": 1}

    def _flaky_copy4(src: Path, dest: Path) -> None:
        if fail4["remaining"] > 0:
            fail4["remaining"] -= 1
            raise OSError("No space left on device")
        orig_copy4(src, dest)

    monkeypatch.setattr(ret_mod, "_atomic_stream_copy", _flaky_copy4)
    worker4 = AsrWorker(svc4)
    worker4.recover_interrupted()
    assert shared_wav4.is_file() and shared_wav4.read_bytes() == payload_b
    assert aid4 not in worker4._settled_actions
    worker4.recover_interrupted()
    with svc4.catalog_connection() as conn:
        shas4 = {
            r["sha256"]
            for r in conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid4,)
            ).fetchall()
        }
        assert sha_a in shas4 and sha_b in shas4


def test_r35_b01_s02_s03_active_capture_defers_shared_wav_and_guards(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker, _has_verified_retained_audio
    from siftark.media import retention as ret_mod
    from siftark.media.retention import _PENDING_RETENTION_DIR
    from siftark.service.backup import FAILURE_MARKER_NAME, MANIFEST_NAME, create_backup

    payload_a = b"r35-historical-retained-audio-AA" * 8
    payload_b = b"r35-active-capture-shared-wav-BB" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R35-B01): Legacy retryable_failure/partial ASR job (keep_audio=True, no
    # expected_audio, empty tmp-asr) + active capture job ('processing') using shared
    # cache/media/<rid>/audio-<cid>.wav. Full AsrWorker.recover_interrupted() MUST defer
    # settlement and preserve shared WAV while capture job is active, then settle B once
    # capture job completes!
    c1_dir = tmp_path / "r35_b01_active_capture_defers_shared_wav"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, _jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R35B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    shared_wav1 = root1 / "cache" / "media" / rid1 / f"audio-{cid1}.wav"
    shared_wav1.parent.mkdir(parents=True, exist_ok=True)
    shared_wav1.write_bytes(payload_b)
    cap_jid1 = new_ulid()
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES (?, ?, ?, 'capture', 'processing', '{}')",
            (cap_jid1, rid1, cid1),
        )
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()

    worker1 = AsrWorker(svc1)
    # Pass 1: active capture job in 'processing' -> defer settlement & keep shared WAV intact!
    worker1.recover_interrupted()
    assert shared_wav1.is_file() and shared_wav1.read_bytes() == payload_b
    with svc1.catalog_connection() as conn:
        act_mid = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_mid["state"] == "partial"
        shas_mid = {
            r["sha256"]
            for r in conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
            ).fetchall()
        }
        assert shas_mid == {sha_a}
        # Complete the capture job, then Pass 2 settles B cleanly!
        conn.execute("UPDATE jobs SET state='completed' WHERE job_id=?", (cap_jid1,))
        conn.commit()

    worker1.recover_interrupted()
    with svc1.catalog_connection() as conn:
        shas_done = {
            r["sha256"]
            for r in conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
            ).fetchall()
        }
        assert sha_a in shas_done and sha_b in shas_done
        act_done = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_done["state"] == "completed"

    # Case 2 (R35-S02): 0-byte objects/ audio file matching sha256(b'') MUST be rejected by
    # BOTH _has_verified_retained_audio and complete_pending_retention_for_job.
    c2_dir = tmp_path / "r35_s02_zero_byte_objects_audio"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    rid2, cid2, jid2, _aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R35S02002",
        job_state="completed",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    empty_sha = hashlib.sha256(b"").hexdigest()
    empty_rel = f"captures/{cid2}/empty.m4a"
    empty_obj = root2 / "objects" / rid2 / empty_rel
    empty_obj.parent.mkdir(parents=True, exist_ok=True)
    empty_obj.write_bytes(b"")
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', 0, ?)",
            (new_ulid(), cid2, empty_rel, empty_sha),
        )
        conn.commit()
        assert (
            _has_verified_retained_audio(
                conn, root2, rid2, cid2, expected_sha=empty_sha, expected_bytes=None
            )
            is False
        )
        assert (
            ret_mod.complete_pending_retention_for_job(
                conn, root2, job_id=jid2, resource_id=rid2, capture_id=cid2, expected_sha=empty_sha
            )
            is False
        )

    # Case 3 (R35-S03): Legacy marker pointing to a .m4a cache file registered with mime='video/mp4'
    # MUST be excluded by plan.matched_markers AND fail backup closed (matching retention.py).
    c3_dir = tmp_path / "r35_s03_backup_excludes_explicit_video_marker"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3, cid3, jid3, aid3, tmp3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R35S03003",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp3.iterdir()):
        f.unlink()
    vid_rel = f"cache/media/{rid3}/disguised_video.m4a"
    vid_file = root3 / vid_rel
    vid_file.parent.mkdir(parents=True, exist_ok=True)
    vid_file.write_bytes(payload_a)
    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid3, vid_rel, len(payload_a), sha_a),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "keep_audio": True,
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_a,
                            "bytes": len(payload_a),
                            "name": "disguised_video.m4a",
                            "source_in_objects": False,
                        },
                    }
                ),
                aid3,
            ),
        )
        conn.commit()
    marker_dir3 = root3 / _PENDING_RETENTION_DIR
    marker_dir3.mkdir(parents=True, exist_ok=True)
    (marker_dir3 / f"{rid3}__{cid3}__{sha_a[:16]}.json").write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid3,
                "capture_id": cid3,
                "name": "disguised_video.m4a",
                "rel": f"captures/{cid3}/disguised_video.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": vid_rel,
                "created_dest": False,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with svc3.catalog_connection() as conn:
        plan3 = ret_mod.resolve_pending_retention_plan(
            conn,
            root3,
            job_id=jid3,
            resource_id=rid3,
            capture_id=cid3,
            expected_sha=sha_a,
            expected_bytes=len(payload_a),
        )
        assert plan3.matched_markers == ()
    bk3_dir = tmp_path / "r35_s03_backup"
    bk3 = create_backup(svc3, bk3_dir)
    assert bk3.ok is False and bk3.manifest_path is None
    assert (bk3_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk3_dir / MANIFEST_NAME).exists()


def test_r36_b01_s01_s02_unbound_active_capture_defers_wav_and_video_wav_guards(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.jobs.asr_worker import AsrWorker
    from siftark.media import retention as ret_mod
    from siftark.media.retention import _PENDING_RETENTION_DIR, reconcile_pending_retention
    from siftark.service.backup import FAILURE_MARKER_NAME, MANIFEST_NAME, create_backup

    payload_a = b"r36-historical-retained-audio-AA" * 8
    payload_b = b"r36-unbound-capture-shared-wav-B" * 8
    sha_a = hashlib.sha256(payload_a).hexdigest()
    sha_b = hashlib.sha256(payload_b).hexdigest()

    # Case 1 (R36-B01): Unbound (capture_id=NULL) active capture job ('processing') on same
    # resource_id using shared audio-<cid>.wav alongside a legacy retryable_failure/partial ASR
    # job (and a pending marker). reconcile_pending_retention + full AsrWorker.recover_interrupted
    # MUST defer and keep shared WAV intact until capture job finishes, then settle B cleanly!
    c1_dir = tmp_path / "r36_b01_unbound_active_capture_defers_wav"
    c1_dir.mkdir(parents=True, exist_ok=True)
    svc1 = _make_service(c1_dir)
    root1 = svc1.cfg.library_root
    rid1, cid1, _jid1, aid1, tmp1 = _seed_committed_asr_job(
        svc1,
        native_id="BV1R36B01001",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp1.iterdir()):
        f.unlink()
    shared_wav1 = root1 / "cache" / "media" / rid1 / f"audio-{cid1}.wav"
    shared_wav1.parent.mkdir(parents=True, exist_ok=True)
    shared_wav1.write_bytes(payload_b)
    cap_jid1 = new_ulid()
    with svc1.catalog_connection() as conn:
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (json.dumps({"keep_audio": True, "final_state": "completed"}), aid1),
        )
        # Unbound historical capture job: capture_id IS NULL, resource_id = rid1!
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
            "VALUES (?, ?, NULL, 'capture', 'processing', '{}')",
            (cap_jid1, rid1),
        )
        rel_a = f"captures/{cid1}/old_audio_a.m4a"
        obj_a = root1 / "objects" / rid1 / rel_a
        obj_a.parent.mkdir(parents=True, exist_ok=True)
        obj_a.write_bytes(payload_a)
        mpath1 = root1 / "objects" / rid1 / "manifest.json"
        mdoc1 = json.loads(mpath1.read_text(encoding="utf-8"))
        mdoc1.setdefault("artifacts", []).append(
            {
                "kind": "audio",
                "path": rel_a,
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "model_revision": None,
                "prompt_version": None,
            }
        )
        mpath1.write_text(json.dumps(mdoc1, ensure_ascii=False), encoding="utf-8")
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid1, rel_a, len(payload_a), sha_a),
        )
        conn.commit()
    marker_dir1 = root1 / _PENDING_RETENTION_DIR
    marker_dir1.mkdir(parents=True, exist_ok=True)
    marker1 = marker_dir1 / f"{rid1}__{cid1}__{sha_b[:16]}.json"
    marker1.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid1,
                "capture_id": cid1,
                "name": f"audio-{cid1}.wav",
                "rel": f"captures/{cid1}/audio-{cid1}.wav",
                "kind": "audio",
                "mime": "audio/wav",
                "bytes": len(payload_b),
                "sha256": sha_b,
                "src_rel": f"cache/media/{rid1}/audio-{cid1}.wav",
                "created_dest": False,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    worker1 = AsrWorker(svc1)
    with svc1.catalog_connection() as conn:
        assert reconcile_pending_retention(conn, root1) == 0
    worker1.recover_interrupted()
    assert shared_wav1.is_file() and shared_wav1.read_bytes() == payload_b
    assert marker1.is_file()
    with svc1.catalog_connection() as conn:
        act_mid = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_mid["state"] == "partial"
        conn.execute("UPDATE jobs SET state='completed' WHERE job_id=?", (cap_jid1,))
        conn.commit()

    worker1.recover_interrupted()
    with svc1.catalog_connection() as conn:
        shas_done = {
            r["sha256"]
            for r in conn.execute(
                "SELECT sha256 FROM artifacts WHERE capture_id=? AND kind='audio'", (cid1,)
            ).fetchall()
        }
        assert sha_a in shas_done and sha_b in shas_done
        act_done = conn.execute(
            "SELECT state FROM action_requests WHERE action_id=?", (aid1,)
        ).fetchone()
        assert act_done["state"] == "completed"

    # Case 2 (R36-S01): Shared audio-<cid>.wav registered with mime='video/mp4' MUST be
    # filtered out by explicit_video_rels in resolve_pending_retention_plan and fail backup closed.
    c2_dir = tmp_path / "r36_s01_shared_wav_registered_as_video"
    c2_dir.mkdir(parents=True, exist_ok=True)
    svc2 = _make_service(c2_dir)
    root2 = svc2.cfg.library_root
    rid2, cid2, jid2, aid2, tmp2 = _seed_committed_asr_job(
        svc2,
        native_id="BV1R36S01002",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_b,
    )
    for f in list(tmp2.iterdir()):
        f.unlink()
    shared_vid_rel = f"cache/media/{rid2}/audio-{cid2}.wav"
    shared_vid = root2 / shared_vid_rel
    shared_vid.parent.mkdir(parents=True, exist_ok=True)
    shared_vid.write_bytes(payload_b)
    with svc2.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid2, shared_vid_rel, len(payload_b), sha_b),
        )
        conn.execute(
            "UPDATE action_events SET detail_json=? "
            "WHERE action_id=? AND event_type='transcript_committed'",
            (
                json.dumps(
                    {
                        "keep_audio": True,
                        "final_state": "completed",
                        "expected_audio": {
                            "sha256": sha_b,
                            "bytes": len(payload_b),
                            "name": f"audio-{cid2}.wav",
                            "source_in_objects": False,
                        },
                    }
                ),
                aid2,
            ),
        )
        conn.commit()
        plan2 = ret_mod.resolve_pending_retention_plan(
            conn,
            root2,
            job_id=jid2,
            resource_id=rid2,
            capture_id=cid2,
            expected_sha=sha_b,
            expected_bytes=len(payload_b),
        )
        assert plan2.candidates == ()
    bk2_dir = tmp_path / "r36_s01_backup"
    bk2 = create_backup(svc2, bk2_dir)
    assert bk2.ok is False and bk2.manifest_path is None
    assert (bk2_dir / FAILURE_MARKER_NAME).is_file()
    assert not (bk2_dir / MANIFEST_NAME).exists()

    # Case 3 (R36-S02): Existing verified objects/ audio cleanup passes conn into
    # _verify_and_cleanup_job_markers so explicit-video legacy markers are excluded consistently.
    c3_dir = tmp_path / "r36_s02_cleanup_passes_conn_for_explicit_video_marker"
    c3_dir.mkdir(parents=True, exist_ok=True)
    svc3 = _make_service(c3_dir)
    root3 = svc3.cfg.library_root
    rid3, cid3, jid3, _aid3, tmp3 = _seed_committed_asr_job(
        svc3,
        native_id="BV1R36S02003",
        job_state="retryable_failure",
        action_state="partial",
        action_error="internal_error",
        payload=payload_a,
    )
    for f in list(tmp3.iterdir()):
        f.unlink()
    rel_a3 = f"captures/{cid3}/retained_a.m4a"
    obj_a3 = root3 / "objects" / rid3 / rel_a3
    obj_a3.parent.mkdir(parents=True, exist_ok=True)
    obj_a3.write_bytes(payload_a)
    vid_rel3 = f"cache/media/{rid3}/disguised.m4a"
    (root3 / vid_rel3).parent.mkdir(parents=True, exist_ok=True)
    (root3 / vid_rel3).write_bytes(payload_a)
    mpath3 = root3 / "objects" / rid3 / "manifest.json"
    mdoc3 = json.loads(mpath3.read_text(encoding="utf-8"))
    mdoc3.setdefault("artifacts", []).append(
        {
            "kind": "audio",
            "path": rel_a3,
            "mime": "audio/mp4",
            "bytes": len(payload_a),
            "sha256": sha_a,
            "model_revision": None,
            "prompt_version": None,
        }
    )
    mpath3.write_text(json.dumps(mdoc3, ensure_ascii=False), encoding="utf-8")
    marker_dir3 = root3 / _PENDING_RETENTION_DIR
    marker_dir3.mkdir(parents=True, exist_ok=True)
    vid_marker3 = marker_dir3 / f"{rid3}__{cid3}__{sha_a[:16]}.json"
    vid_marker3.write_text(
        json.dumps(
            {
                "job_id": None,
                "resource_id": rid3,
                "capture_id": cid3,
                "name": "disguised.m4a",
                "rel": f"captures/{cid3}/disguised.m4a",
                "kind": "audio",
                "mime": "audio/mp4",
                "bytes": len(payload_a),
                "sha256": sha_a,
                "src_rel": vid_rel3,
                "created_dest": False,
                "updated_manifest": False,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with svc3.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'audio', ?, 'audio/mp4', ?, ?)",
            (new_ulid(), cid3, rel_a3, len(payload_a), sha_a),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, 'video_cache', ?, 'video/mp4', ?, ?)",
            (new_ulid(), cid3, vid_rel3, len(payload_a), sha_a),
        )
        conn.commit()
        assert (
            ret_mod.complete_pending_retention_for_job(
                conn,
                root3,
                job_id=jid3,
                resource_id=rid3,
                capture_id=cid3,
                expected_sha=sha_a,
                expected_bytes=len(payload_a),
            )
            is True
        )
    assert vid_marker3.is_file()


def test_r40_b01_local_only_unmatched_question_never_reaches_legacy_cloud_llm(
    tmp_path: Path,
) -> None:
    """R40-B01: When native UI sends local_only=True (chat_ready=False), unmatched questions
    must NOT fall back to legacy policy.llm cloud submission or incur any model request."""
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    policy_path = _write_policy(root)
    policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
    # Legacy policy: cloud_processing=True + policy.llm configured, policy.chat absent/None.
    policy_data["permissions_default"]["cloud_processing"] = True
    policy_data["llm"] = {
        "provider": "openai",
        "base_url": "https://api.example.invalid/v1",
        "model": "legacy-bg-model",
        "key_ref": "~/.secrets/fake-llm-key",
    }
    policy_data.pop("chat", None)
    policy_path.write_text(json.dumps(policy_data, indent=2), encoding="utf-8")

    svc = ClipService(LibraryConfig(root), embedder=None)
    rid = "01RES_R40B01_0000000000001"
    cid = "01CAP_R40B01_0000000000001"
    _seed_bilibili_video(svc, rid=rid, cid=cid, native_id="BV1R40B01Test", title="测试视频")

    cloud_model_calls: list[dict] = []
    cloud_submit_calls: list[dict] = []

    class _CountingModel:
        def __call__(self, *args, **kwargs):
            cloud_model_calls.append({"args": args, "kwargs": kwargs})
            raise AssertionError("cloud model must never be called for local_only=True")

    ws = Workspace(svc, agent_model=_CountingModel())
    orig_submit = ws.agent.submit

    def _spy_submit(*args, **kwargs):
        cloud_submit_calls.append({"args": args, "kwargs": kwargs})
        return orig_submit(*args, **kwargs)

    ws.agent.submit = _spy_submit  # type: ignore[method-assign]
    try:
        # 1. Unmatched question with local_only=True + selection=None -> rejected with Notice,
        #    ZERO agent.submit calls and ZERO cloud model calls even with legacy policy.llm.
        resp_unmatched = bridge.respond(
            ws,
            bridge.Request(
                id=1,
                op="ask",
                args={
                    "question": "这篇文章整理好了吗？",
                    "request_id": "native-r40b01-unmatched-01",
                    "web": False,
                    "session": None,
                    "capture": cid,
                    "topic": None,
                    "restart": False,
                    "selection": None,
                    "local_only": True,
                },
            ),
        )
        assert "error" in resp_unmatched
        assert "模型" in resp_unmatched["error"] or "AI" in resp_unmatched["error"]
        assert cloud_submit_calls == []
        assert cloud_model_calls == []

        # 2. Second unmatched general question with local_only=True also blocked with zero billing.
        resp_forced = bridge.respond(
            ws,
            bridge.Request(
                id=2,
                op="ask",
                args={
                    "question": "帮我总结一下这篇文章的三个要点",
                    "request_id": "native-r40b01-unmatched-02",
                    "web": False,
                    "session": None,
                    "capture": cid,
                    "topic": None,
                    "restart": False,
                    "selection": None,
                    "local_only": True,
                },
            ),
        )
        assert "error" in resp_forced
        assert cloud_submit_calls == []
        assert cloud_model_calls == []

        # 3. Matched local-status question with local_only=True STILL succeeds locally.
        resp_local = bridge.respond(
            ws,
            bridge.Request(
                id=3,
                op="ask",
                args={
                    "question": "这个视频转写了吗？",
                    "request_id": "native-r40b01-local-03",
                    "web": False,
                    "session": None,
                    "capture": cid,
                    "topic": None,
                    "restart": False,
                    "selection": None,
                    "local_only": True,
                    "focus": {"resource_id": rid, "capture_id": cid, "source": "reader"},
                },
            ),
        )
        assert "error" not in resp_local, resp_local
        assert resp_local["data"].get("session_id")
        assert cloud_submit_calls == []
        assert cloud_model_calls == []
    finally:
        ws.close()
