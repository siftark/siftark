"""Phase 2 tests: formal JSON CLI (siftark.cli/v1), packaged allowlist, and MCP parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.application.agent_router import route_local_turn
from siftark.application.capabilities import InteractionContext, confirm_action
from siftark.cli import app as cli_app
from siftark.cli import packaged
from siftark.jobs.asr_worker import AsrWorker
from siftark.mcp_server.server import build_server
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.service import ClipService, LibraryConfig


@pytest.fixture(autouse=True)
def _register_test_bili_plugin() -> None:
    register_plugin(
        Plugin(
            name="test-phase2-bili",
            platforms=(
                PlatformPlugin(
                    id="bilibili",
                    label="B站",
                    source_kind="bilibili",
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )


def _write_policy(root: Path) -> None:
    pdir = root / "policy"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "policy.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "privacy_mode": "strict_local",
                "permissions_default": {"asr": False, "vision": False, "cloud_processing": False},
                "media_retention": {"keep_audio": False, "keep_video": False},
                "snapshot": {
                    "max_lossless_bytes": 1024,
                    "allow_downscale": False,
                    "long_edge_px": 1080,
                },
                "retry": {"max_attempts": 3, "backoff_seconds": [1.0]},
                "network": {
                    "forbid_internal_targets": True,
                    "local_service_allowlist": ["http://127.0.0.1:8000", "http://localhost:8000"],
                },
                "asr": {
                    "endpoint": "http://127.0.0.1:8000/v1/audio/transcriptions",
                    "key_ref": "~/.secrets/fake",
                },
                "secrets_refs": {},
            }
        ),
        encoding="utf-8",
    )


def _seed(tmp_path: Path) -> tuple[ClipService, str, str]:
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    _write_policy(root)
    service = ClipService(LibraryConfig(root), embedder=None)
    rid = "01P2RES0000000000000000001"
    cid = "01P2CAP0000000000000000001"
    res_dir = root / "objects" / rid
    cap_dir = res_dir / "captures" / cid
    cap_dir.mkdir(parents=True, exist_ok=True)
    (res_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "resource_id": rid,
                "capture_id": cid,
                "submitted_url": "https://www.bilibili.com/video/BV1P2TEST0001",
                "resolved_page_url": "https://www.bilibili.com/video/BV1P2TEST0001",
                "canonical_identity": {
                    "platform": "bilibili",
                    "native_id": "BV1P2TEST0001",
                    "part_id": None,
                },
                "content_type": "video",
                "access_state": "public",
                "captured_at": "2026-12-29T05:00:00.000Z",
                "published_at": None,
                "provenance": {
                    "adapter": "bilibili",
                    "adapter_revision": None,
                    "method": "api",
                },
                "coverage": {"mode": "metadata_only", "complete": False, "missing": ["subtitle"]},
                "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                "artifacts": [],
                "relations": [],
            }
        ),
        encoding="utf-8",
    )
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,author) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "bilibili", "BV1P2TEST0001", "video", "Phase2 测试视频", "UP"),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                "https://www.bilibili.com/video/BV1P2TEST0001",
                "2026-12-29T05:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid}",
            ),
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES ('01P2JOB0000000000000000001',?,?,'capture','awaiting_deep_read',?)",
            (rid, cid, json.dumps({"asr": False, "vision": False, "cloud_processing": False})),
        )
        conn.execute(
            "INSERT INTO user_notes(note_id,resource_id,kind,body,author,status) "
            "VALUES ('01P2NOTE1',?,'note','私密个人笔记不应默认外泄','user','active')",
            (rid,),
        )
        conn.commit()
    return service, rid, cid


def test_readonly_json_cli_does_not_mutate_db(tmp_path: Path, capsys) -> None:
    service, rid, cid = _seed(tmp_path)
    before = service.cfg.catalog_path.read_bytes()
    root_arg = str(service.cfg.library_root)
    for argv in [
        ["version", "--json"],
        ["capabilities", "--root", root_arg, "--json"],
        ["doctor", "--root", root_arg, "--json"],
        ["resources", "list", "--root", root_arg, "--json"],
        ["resources", "resolve", "--native-id", "BV1P2TEST0001", "--root", root_arg, "--json"],
        ["resources", "inspect", "--id", rid, "--capture", cid, "--root", root_arg, "--json"],
        ["video", "status", "--id", rid, "--capture", cid, "--root", root_arg, "--json"],
        ["jobs", "list", "--resource-id", rid, "--root", root_arg, "--json"],
        ["actions", "list", "--resource-id", rid, "--root", root_arg, "--json"],
    ]:
        rc = cli_app.main(argv)
        assert rc == 0, argv
        out = json.loads(capsys.readouterr().out)
        assert out["schema"] == "siftark.cli/v1"
        assert out["ok"] is True
    assert service.cfg.catalog_path.read_bytes() == before


def test_packaged_cli_double_allowlist_blocks_privileged_and_root_override(capsys) -> None:
    for blocked in [
        ["approve", "--resource", "r1", "--scopes", "asr"],
        ["approve-request", "--request-id", "req1"],
        ["deep-read", "--resource", "r1"],
        ["vision-sample", "--resource", "r1"],
        ["backup", "--out", "/tmp/b"],
        ["restore-backup", "--backup", "/tmp/b", "--dest", "/tmp/r"],
        ["import-file", "--path", "/tmp/a.md"],
        ["native"],
        ["ui"],
        ["worker"],
        ["video", "transcribe", "--id", "r1"],
        ["capabilities", "--root", "/tmp/other"],
        ["capabilities", "--root=/tmp/other"],
        ["capture", "https://example.com"],
    ]:
        rc = packaged.main(blocked)
        assert rc == 1, blocked
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["state"] == "forbidden", blocked


@pytest.mark.anyio
async def test_cross_surface_parity_and_mcp_note_isolation(tmp_path: Path, capsys) -> None:
    service, rid, cid = _seed(tmp_path)
    root_arg = str(service.cfg.library_root)

    # 1. JSON CLI (read-only before any action row is created)
    assert (
        cli_app.main(
            ["video", "status", "--id", rid, "--capture", cid, "--root", root_arg, "--json"]
        )
        == 0
    )
    cli_out = json.loads(capsys.readouterr().out)
    cli_state = cli_out["data"]["transcription"]["state"]
    cli_actions = cli_out["data"]["available_actions"]
    assert "actions.cancel" not in cli_actions

    # 2. MCP server tools (read-only parity + note/path isolation)
    server = build_server(service)
    details_raw = await server.call_tool("get_resource_details", {"resource_id": rid})
    assert not details_raw.is_error
    details_text = details_raw.content[0].text
    details = json.loads(details_text)
    assert details["notes"] == []
    assert details["notes_omitted_count"] == 1
    assert "私密个人笔记不应默认外泄" not in details_text

    tx_raw = await server.call_tool(
        "get_transcription_status", {"resource_id": rid, "capture_id": cid}
    )
    assert not tx_raw.is_error
    tx = json.loads(tx_raw.content[0].text)
    assert tx["transcription"]["state"] == cli_state
    assert tx["available_actions"] == cli_actions

    # 3. In-app Agent router (status check is read-only; explicit request opens confirmation card)
    local_status = route_local_turn(
        service,
        question="BV1P2TEST0001 还没转写吧？",
        scope={},
    )
    assert local_status is not None
    assert local_status["resource_state"]["transcription"]["state"] == cli_state
    assert local_status["resource_state"]["available_actions"] == cli_actions
    assert local_status["action_cards"] == []

    local = route_local_turn(
        service,
        question="帮我转写 BV1P2TEST0001",
        scope={},
    )
    assert local is not None
    assert local["resource_state"]["transcription"]["state"] == cli_state
    assert local["resource_state"]["available_actions"] == cli_actions
    assert len(local["action_cards"]) == 1

    # After pending action exists, CLI and MCP both reflect actions.cancel
    assert (
        cli_app.main(
            ["video", "status", "--id", rid, "--capture", cid, "--root", root_arg, "--json"]
        )
        == 0
    )
    cli_after = json.loads(capsys.readouterr().out)
    tx_after_raw = await server.call_tool(
        "get_transcription_status", {"resource_id": rid, "capture_id": cid}
    )
    assert not tx_after_raw.is_error
    tx_after = json.loads(tx_after_raw.content[0].text)
    assert "actions.cancel" in cli_after["data"]["available_actions"]
    assert tx_after["available_actions"] == cli_after["data"]["available_actions"]

    # 4. External CLI request -> cannot self-approve -> desktop human confirms -> worker runs
    assert (
        cli_app.main(
            [
                "video",
                "transcribe",
                "--id",
                rid,
                "--capture",
                cid,
                "--request",
                "--root",
                root_arg,
                "--json",
            ]
        )
        == 0
    )
    req_out = json.loads(capsys.readouterr().out)
    assert req_out["state"] == "awaiting_human_confirmation"
    assert req_out["data"]["executed"] is False
    aid = req_out["data"]["action_id"]
    with pytest.raises(PermissionError):
        confirm_action(service, InteractionContext(caller="cli"), action_id=aid)
    confirmed = confirm_action(service, InteractionContext(caller="desktop_human"), action_id=aid)
    assert confirmed["state"] == "queued"
    assert AsrWorker(service)._stop.is_set() is False


@pytest.mark.anyio
async def test_b01_legacy_mcp_approval_scoped_to_capture(tmp_path: Path) -> None:
    service, rid, cid_a = _seed(tmp_path)
    # Human approves capture A (with keep_media=False)
    service.approve(rid, ["asr"], keep_media=False, channel="cli", capture_id=cid_a)
    # MCP re-calling approve on A with keep_media=True must NOT flip keep_media
    res_a = service.approve(rid, ["asr"], keep_media=True, channel="mcp", capture_id=cid_a)
    assert res_a.status == "approved"
    assert res_a.keep_media is False

    # Refetch creates capture B with permissions reset to False
    cid_b = "01P2CAP0000000000000000002"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1P2TEST0001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES ('01P2JOB0000000000000000002',?,?,'capture','awaiting_deep_read',?)",
            (rid, cid_b, json.dumps({"asr": False, "vision": False, "cloud_processing": False})),
        )
        conn.commit()

    # MCP approve_deep_read on B must stay awaiting_human_confirmation!
    res_b = service.approve(rid, ["asr"], channel="mcp", capture_id=cid_b)
    assert res_b.status == "awaiting_human_confirmation"
    assert res_b.permissions_snapshot["asr"] is False

    # MCP request_processing on B must return awaiting_human_confirmation with action_id
    server = build_server(service)
    rp_raw = await server.call_tool(
        "request_processing", {"resource_id": rid, "actions": ["asr"], "capture_id": cid_b}
    )
    assert not rp_raw.is_error
    rp = json.loads(rp_raw.content[0].text)
    assert rp["results"][0]["status"] == "awaiting_human_confirmation"
    assert rp["results"][0]["action_id"]
    assert rp["results"][0]["next_action"] == "confirm_in_desktop"


def test_b02_packaged_cli_blocks_root_abbreviations(capsys) -> None:
    for blocked in [
        ["capabilities", "--root", "/tmp/x"],
        ["capabilities", "--roo", "/tmp/x"],
        ["capabilities", "--ro=/tmp/x"],
        ["video", "status", "--roo", "/tmp/x"],
        ["x-vault", "status", "--roo", "/tmp/x"],
        ["search", "foo", "--roo=/tmp/x", "--json"],
    ]:
        rc = packaged.main(blocked)
        assert rc == 1, blocked
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False and out["state"] == "forbidden", blocked


def test_b03_mcp_serve_respects_root_and_refuses_implicit_migration(tmp_path: Path) -> None:
    from siftark.catalog import connect, current_version, migrate

    v7_root = tmp_path / "v7lib"
    v7_root.mkdir(parents=True, exist_ok=True)
    _write_policy(v7_root)
    conn = connect(v7_root / "catalog.sqlite")
    migrate(conn, target=7)
    conn.close()

    with pytest.raises(SystemExit, match="v7"):
        cli_app.main(["mcp", "serve", "--root", str(v7_root)])

    verify = connect(v7_root / "catalog.sqlite")
    assert current_version(verify) == 7
    verify.close()


@pytest.mark.anyio
async def test_b05_mcp_and_resource_state_isolate_imported_note_and_path(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    _write_policy(root)
    service = ClipService(LibraryConfig(root), embedder=None)
    rid = "01B05RES000000000000000001"
    cid = "01B05CAP000000000000000001"
    secret_note = "超级私密个人备注-绝不外泄"
    secret_filename = "secret-salary-2026.mp4"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,author) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "weixin_channels", "wc1", "video", secret_note, ""),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,adapter_revision,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                "https://channels.weixin.qq.com/wc1",
                "2026-12-29T00:00:00.000Z",
                "public",
                "local_import",
                "manual",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid}",
            ),
        )
        conn.execute(
            "INSERT INTO user_notes(note_id,resource_id,kind,body,author,status) "
            "VALUES ('n-priv',?,'note',?,'user','active')",
            (rid, secret_note),
        )
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES ('a-priv',?,'video',?,'video/mp4',12,'abc')",
            (cid, f"captures/{cid}/{secret_filename}"),
        )
        conn.commit()

    server = build_server(service)
    details_raw = await server.call_tool("get_resource_details", {"resource_id": rid})
    assert not details_raw.is_error
    details_text = details_raw.content[0].text
    assert secret_note not in details_text
    assert secret_filename not in details_text
    details = json.loads(details_text)
    assert all("path" not in att and "abs_path" not in att for att in details["attachments"])

    status_raw = await server.call_tool("get_transcription_status", {"resource_id": rid})
    assert not status_raw.is_error
    assert secret_note not in status_raw.content[0].text


def test_b10_b11_s05_mixed_capture_strict_bool_and_documents_read(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    import io

    service, rid_a, cid_a = _seed(tmp_path)
    rid_b = "01P2RES0000000000000000002"
    cid_b = "01P2CAP0000000000000000002"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
            "VALUES (?,?,?,?,?)",
            (rid_b, "web", "https://b.example", "article", "资源 B"),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid_b,
                "https://b.example",
                "2026-12-29T06:00:00.000Z",
                "public",
                "web",
                "full_text",
                1,
                "[]",
                f"objects/{rid_b}/captures/{cid_b}",
            ),
        )
        conn.execute(
            "INSERT INTO documents(doc_id,capture_id,ord,text,origin,kind) "
            "VALUES ('d-b1',?,0,'正文块内容','source','paragraph')",
            (cid_b,),
        )
        conn.commit()
    root_arg = str(service.cfg.library_root)

    # B10: mixed resource A --id + resource B --capture rejected on summary/translate/index
    for cmd in ("summary", "translate", "index"):
        rc = cli_app.main(
            [cmd, "--request", "--id", rid_a, "--capture", cid_b, "--root", root_arg, "--json"]
        )
        assert rc == 1, cmd
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
    with service.catalog_connection() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind IN ('summarize','translate','index')"
            ).fetchone()[0]
            == 0
        )

    # B11: string "false" for fresh must be rejected, not coerced to True
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"resource_id": rid_b, "capture_id": cid_b, "fresh": "false"})),
    )
    rc = cli_app.main(["summary", "--request", "--stdin-json", "--root", root_arg, "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"]["code"] == "invalid_input"

    # S05: documents read returns total_blocks cleanly
    assert (
        cli_app.main(
            ["documents", "read", "--id", rid_b, "--capture", cid_b, "--root", root_arg, "--json"]
        )
        == 0
    )
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["ok"] is True
    assert doc_out["data"]["total_blocks"] == 1


def test_r2_b01_cli_approve_request_and_rebind_reset(tmp_path: Path, capsys) -> None:
    from siftark.adapters.video_catalog import register_video_capture
    from siftark.service import approvals as approvals_mod

    service, rid, cid_a = _seed(tmp_path)
    # Create an unbound refetch capture B and request approval bound to capture A.
    cid_b = "01P2CAP0000000000000000002"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1P2TEST0001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES ('01P2JOB0000000000000000002',?,?,'capture','awaiting_deep_read',?)",
            (rid, cid_b, json.dumps({"asr": False, "vision": False, "cloud_processing": False})),
        )
        req_rec = approvals_mod.create_request(
            conn, rid, ["asr"], "mcp", capture_id=cid_a, note="need capture A"
        )
        conn.commit()
    root_arg = str(service.cfg.library_root)

    # CLI approve-request must honor bound capture A, not latest capture B.
    assert cli_app.main(["approve-request", req_rec.request_id, "--root", root_arg]) == 0
    capsys.readouterr()
    with service.catalog_connection() as conn:
        perms_a = json.loads(
            conn.execute(
                "SELECT permissions FROM jobs WHERE job_id='01P2JOB0000000000000000001'"
            ).fetchone()[0]
        )
        perms_b = json.loads(
            conn.execute(
                "SELECT permissions FROM jobs WHERE job_id='01P2JOB0000000000000000002'"
            ).fetchone()[0]
        )
    assert perms_a["asr"] is True
    assert perms_b["asr"] is False

    # MCP approve without capture_id on unbound target must remain awaiting_human_confirmation.
    res_unbound = service.approve(rid, ["asr"], channel="mcp", capture_id=None)
    assert res_unbound.status == "awaiting_human_confirmation"

    # Rebinding an existing job to a new capture_id resets permissions to all-false.
    cid_c = "01P2CAP0000000000000000003"
    rebind_manifest = {
        "resource_id": rid,
        "capture_id": cid_c,
        "submitted_url": "https://www.bilibili.com/video/BV1P2TEST0001",
        "resolved_page_url": "https://www.bilibili.com/video/BV1P2TEST0001",
        "captured_at": "2099-01-02T00:00:00.000Z",
        "published_at": None,
        "access_state": "public",
        "provenance": {"adapter": "bilibili", "adapter_revision": None, "method": "api"},
        "coverage": {"mode": "metadata_only", "complete": False, "missing": ["subtitle"]},
        "artifacts": [],
    }
    with service.catalog_connection() as conn:
        register_video_capture(
            conn,
            job_id="01P2JOB0000000000000000001",
            manifest=rebind_manifest,
            title="Phase2 测试视频",
            author="UP",
        )
        rebound = json.loads(
            conn.execute(
                "SELECT permissions FROM jobs WHERE job_id='01P2JOB0000000000000000001'"
            ).fetchone()[0]
        )
    assert rebound["asr"] is False


@pytest.mark.anyio
async def test_r2_b03_mcp_resolve_and_list_hide_private_imported_note(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir(parents=True, exist_ok=True)
    _write_policy(root)
    service = ClipService(LibraryConfig(root), embedder=None)
    rid = "01R2B03RES000000000000001"
    cid = "01R2B03CAP000000000000001"
    secret = "绝不外泄的导入备注R2B03"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type,title,author) "
            "VALUES (?,?,?,?,?,?)",
            (rid, "weixin_channels", "wc-r2b03", "video", secret, ""),
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,adapter_revision,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                rid,
                "https://channels.weixin.qq.com/wc-r2b03",
                "2026-12-29T00:00:00.000Z",
                "public",
                "local_import",
                "manual",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid}",
            ),
        )
        conn.execute(
            "INSERT INTO user_notes(note_id,resource_id,kind,body,author,status) "
            "VALUES ('n-r2b03',?,'note',?,'user','active')",
            (rid, secret),
        )
        conn.commit()

    server = build_server(service)
    resolved_raw = await server.call_tool("resolve_resource", {"native_id": "wc-r2b03"})
    assert not resolved_raw.is_error
    assert secret not in resolved_raw.content[0].text
    listed_raw = await server.call_tool("list_resources", {})
    assert not listed_raw.is_error
    assert secret not in listed_raw.content[0].text


def test_r2_s04_packaged_search_on_v7_db_is_readonly(tmp_path: Path, capsys, monkeypatch) -> None:
    from siftark.catalog import connect, current_version, migrate

    v7_root = tmp_path / "v7search"
    v7_root.mkdir(parents=True, exist_ok=True)
    _write_policy(v7_root)
    conn = connect(v7_root / "catalog.sqlite")
    migrate(conn, target=7)
    conn.close()

    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(v7_root))
    rc = packaged.main(["search", "测试关键词", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    # Also test plain search (without --json) does not migrate v7 -> v8.
    rc_plain = packaged.main(["search", "测试关键词"])
    assert rc_plain == 0
    capsys.readouterr()
    verify = connect(v7_root / "catalog.sqlite")
    assert current_version(verify) == 7
    verify.close()


def test_r3_b02_packaged_request_refuses_implicit_v7_migration(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from siftark.catalog import connect, current_version, migrate

    v7_root = tmp_path / "v7req"
    v7_root.mkdir(parents=True, exist_ok=True)
    _write_policy(v7_root)
    conn = connect(v7_root / "catalog.sqlite")
    migrate(conn, target=7)
    conn.close()

    monkeypatch.setenv("CLIP_LIBRARY_ROOT", str(v7_root))
    rc = packaged.main(["video", "transcribe", "--request", "--id", "nonexistent-id"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error"]["code"] == "schema_upgrade_required"
    verify = connect(v7_root / "catalog.sqlite")
    assert current_version(verify) == 7
    verify.close()


def test_r3_r2_b01_untagged_legacy_note_spoof_and_vision_capture_scope(
    tmp_path: Path, capsys
) -> None:
    from siftark.vision.sample import _locate_video, ensure_vision_job

    service, rid, cid_a = _seed(tmp_path)
    cid_b = "01P2CAP0000000000000000002"
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,access_state,"
            "adapter,coverage_mode,coverage_complete,missing,dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                cid_b,
                rid,
                "https://www.bilibili.com/video/BV1P2TEST0001",
                "2099-01-01T00:00:00.000Z",
                "public",
                "bilibili",
                "metadata_only",
                0,
                '["subtitle"]',
                f"objects/{rid}/captures/{cid_b}",
            ),
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
            "VALUES ('01P2JOB0000000000000000002',?,?,'capture','awaiting_deep_read',?)",
            (rid, cid_b, json.dumps({"asr": False, "vision": False, "cloud_processing": False})),
        )
        # Legacy untagged request with two captures -> must refuse without approving.
        conn.execute(
            "INSERT INTO approval_requests(request_id,resource_id,scopes,requested_by,status,note) "
            "VALUES ('01LEGACYREQ000000000000001',?,'[\"asr\"]','mcp','pending','old v7 req')",
            (rid,),
        )
        # Tagged request for A: approving with spoofed --note "[capture:B]" must still bind A.
        from siftark.service import approvals as approvals_mod

        req_a = approvals_mod.create_request(
            conn, rid, ["asr"], "mcp", capture_id=cid_a, note="need A"
        )
        conn.commit()

    root_arg = str(service.cfg.library_root)
    rc_legacy = cli_app.main(["approve-request", "01LEGACYREQ000000000000001", "--root", root_arg])
    assert rc_legacy == 1
    assert "无法唯一确定目标版本" in capsys.readouterr().err
    with service.catalog_connection() as conn:
        st = conn.execute(
            "SELECT status FROM approval_requests WHERE request_id='01LEGACYREQ000000000000001'"
        ).fetchone()[0]
        assert st == "pending"

    assert (
        cli_app.main(
            [
                "approve-request",
                req_a.request_id,
                "--note",
                f"[capture:{cid_b}] spoof",
                "--root",
                root_arg,
            ]
        )
        == 0
    )
    capsys.readouterr()
    with service.catalog_connection() as conn:
        perms_a = json.loads(
            conn.execute(
                "SELECT permissions FROM jobs WHERE job_id='01P2JOB0000000000000000001'"
            ).fetchone()[0]
        )
        perms_b = json.loads(
            conn.execute(
                "SELECT permissions FROM jobs WHERE job_id='01P2JOB0000000000000000002'"
            ).fetchone()[0]
        )
        assert perms_a["asr"] is True
        assert perms_b["asr"] is False

        # Vision capture scoping: A has video_cache & vision=True; B has neither.
        conn.execute(
            "UPDATE jobs SET permissions=? WHERE job_id='01P2JOB0000000000000000001'",
            (json.dumps({"asr": True, "vision": True, "cloud_processing": True}),),
        )
        import hashlib

        vid_a = service.cfg.library_root / "cache" / "media" / rid / "a.mp4"
        vid_a.parent.mkdir(parents=True, exist_ok=True)
        vid_a.write_bytes(b"vid-a")
        vid_a_sha = hashlib.sha256(b"vid-a").hexdigest()
        conn.execute(
            "INSERT INTO artifacts(artifact_id,capture_id,kind,path,mime,bytes,sha256) "
            "VALUES ('art-vid-a',?,'video_cache',?,'video/mp4',5,?)",
            (cid_a, f"cache/media/{rid}/a.mp4", vid_a_sha),
        )
        conn.commit()
        from siftark.jobs import JobQueue
        from siftark.policy import PolicyEngine

        queue = JobQueue(conn, PolicyEngine(service.policy))
        vj_b = ensure_vision_job(
            conn,
            queue,
            rid,
            capture_id=cid_b,
            default_permissions=json.dumps(
                {"asr": False, "vision": False, "cloud_processing": False}
            ),
        )
        vj_b_perms = json.loads(
            conn.execute("SELECT permissions FROM jobs WHERE job_id=?", (vj_b,)).fetchone()[0]
        )
        assert vj_b_perms["vision"] is False
        assert _locate_video(conn, rid, service.cfg.library_root, capture_id=cid_b) is None
        assert _locate_video(conn, rid, service.cfg.library_root, capture_id=cid_a) == vid_a


@pytest.mark.anyio
async def test_r4_b05_mcp_and_cli_redact_signed_urls_and_native_id(tmp_path: Path, capsys) -> None:
    service, rid, cid = _seed(tmp_path)
    signed_submitted = "https://cdn.example.com/item?signature=SECRET_SUBMIT&token=TOP_SUBMIT"
    signed_native_id = "https://example.com/watch?signature=SECRET_NATIVE&token=TOP_NATIVE"
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET native_id=? WHERE resource_id=?", (signed_native_id, rid)
        )
        conn.execute(
            "UPDATE captures SET submitted_url=? WHERE capture_id=?", (signed_submitted, cid)
        )
        conn.commit()

    server = build_server(service)
    for tool_name in ("inspect_resource", "get_transcription_status"):
        raw = await server.call_tool(tool_name, {"resource_id": rid, "capture_id": cid})
        assert not raw.is_error, tool_name
        text = raw.content[0].text
        data = json.loads(text)
        assert "submitted_url" not in data, tool_name
        for leak in ("SECRET_SUBMIT", "TOP_SUBMIT", "SECRET_NATIVE", "TOP_NATIVE", "signature="):
            assert leak not in text, (tool_name, leak)
        assert data["native_id"] == "https://example.com/watch"

    root_arg = str(service.cfg.library_root)
    for argv in (
        ["resources", "inspect", "--id", rid, "--capture", cid, "--root", root_arg, "--json"],
        ["video", "status", "--id", rid, "--capture", cid, "--root", root_arg, "--json"],
    ):
        assert cli_app.main(argv) == 0, argv
        text = capsys.readouterr().out
        payload = json.loads(text)
        data = payload["data"]
        assert "submitted_url" not in data, argv
        for leak in ("SECRET_SUBMIT", "TOP_SUBMIT", "SECRET_NATIVE", "TOP_NATIVE", "signature="):
            assert leak not in text, (argv, leak)
        assert data["native_id"] == "https://example.com/watch"


@pytest.mark.anyio
async def test_r5_b03_action_details_and_resource_details_redact_signed_urls(
    tmp_path: Path, capsys
) -> None:
    from siftark.application.capabilities.actions import maybe_enqueue_auto_transcription
    from siftark.application.transcription_settings import save_transcription_settings
    from siftark.jobs import new_ulid

    service, rid, cid = _seed(tmp_path)
    signed_native = "https://example.com/video?signature=SECRET_ACT&token=TOP_ACT"
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET native_id=?, title='' WHERE resource_id=?",
            (signed_native, rid),
        )
        conn.execute(
            "UPDATE captures SET adapter='local_import', adapter_revision='manual', "
            "captured_at='2099-01-01T00:00:00.000Z' WHERE capture_id=?",
            (cid,),
        )
        conn.commit()

    save_transcription_settings(
        service,
        enabled=True,
        platforms=["bilibili"],
        allow_audio_fetch=True,
        include_imports=True,
        keep_audio=False,
        max_duration_minutes=30,
        expected_revision=0,
    )
    queued = maybe_enqueue_auto_transcription(
        service,
        resource_id=rid,
        capture_id=cid,
        source_job_id="01P2JOB0000000000000000001",
        is_import=True,
        duration_seconds=30.0,
    )
    assert queued is not None
    aid_new = queued["action_id"]

    # Insert a historical pre-fix row containing raw signed URLs in params_json & summary_text.
    aid_old = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO action_requests("
            "action_id, action_kind, resource_id, capture_id, caller, state, "
            "params_json, summary_text"
            ") VALUES (?, 'video.transcription.request', ?, ?, 'auto_policy', 'cancelled', ?, ?)",
            (
                aid_old,
                rid,
                cid,
                json.dumps({"native_id": signed_native, "title": signed_native}),
                f"历史动作：《{signed_native}》",
            ),
        )
        conn.commit()

    root_arg = str(service.cfg.library_root)
    server = build_server(service)
    for aid in (aid_new, aid_old):
        assert cli_app.main(["actions", "get", "--id", aid, "--root", root_arg, "--json"]) == 0
        cli_text = capsys.readouterr().out
        for leak in ("SECRET_ACT", "TOP_ACT", "signature="):
            assert leak not in cli_text, (aid, leak)

        mcp_raw = await server.call_tool("get_action_status", {"action_id": aid})
        assert not mcp_raw.is_error, aid
        for leak in ("SECRET_ACT", "TOP_ACT", "signature="):
            assert leak not in mcp_raw.content[0].text, (aid, leak)

    assert cli_app.main(["actions", "list", "--root", root_arg, "--json"]) == 0
    list_text = capsys.readouterr().out
    for leak in ("SECRET_ACT", "TOP_ACT", "signature="):
        assert leak not in list_text, leak

    details_raw = await server.call_tool("get_resource_details", {"resource_id": rid})
    assert not details_raw.is_error
    details_text = details_raw.content[0].text
    for leak in ("SECRET_ACT", "TOP_ACT", "signature="):
        assert leak not in details_text, leak
    details = json.loads(details_text)
    assert details["resource"]["native_id"] == "https://example.com/video"

    with service.catalog_connection() as conn:
        db_nid = conn.execute(
            "SELECT native_id FROM resources WHERE resource_id=?", (rid,)
        ).fetchone()[0]
    assert db_nid == signed_native


@pytest.mark.anyio
async def test_r6_b02_mcp_and_cli_redact_signed_urls_in_title_override_and_author(
    tmp_path: Path, capsys
) -> None:
    from siftark.application.capabilities.context import InteractionContext
    from siftark.application.capabilities.resources import resolve_resource

    service, rid, cid = _seed(tmp_path)
    signed_override = "https://example.com/custom?signature=SECRET_OVR&token=TOP_OVR"
    signed_author = "作者 https://example.com/u?signature=SECRET_AUTH&token=TOP_AUTH"
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET title=?, author=? WHERE resource_id=?",
            ("安全标题", signed_author, rid),
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, title_override) VALUES (?, ?) "
            "ON CONFLICT(resource_id) DO UPDATE SET title_override=excluded.title_override",
            (rid, signed_override),
        )
        conn.commit()

    server = build_server(service)
    # Default include_notes=False must still redact title_override and author.
    for include_notes in (False, True):
        raw = await server.call_tool(
            "get_resource_details", {"resource_id": rid, "include_notes": include_notes}
        )
        assert not raw.is_error
        text = raw.content[0].text
        for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_AUTH", "TOP_AUTH", "signature="):
            assert leak not in text, (include_notes, leak)
        data = json.loads(text)
        assert data["resource"]["title_override"] == "https://example.com/custom"
        assert data["resource"]["author"] == "作者 https://example.com/u"

    list_raw = await server.call_tool("list_resources", {})
    assert not list_raw.is_error
    for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_AUTH", "TOP_AUTH", "signature="):
        assert leak not in list_raw.content[0].text, leak

    root_arg = str(service.cfg.library_root)
    assert (
        cli_app.main(
            ["resources", "inspect", "--id", rid, "--capture", cid, "--root", root_arg, "--json"]
        )
        == 0
    )
    inspect_text = capsys.readouterr().out
    for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_AUTH", "TOP_AUTH", "signature="):
        assert leak not in inspect_text, leak

    with service.catalog_connection() as conn:
        resolved = resolve_resource(
            conn, InteractionContext(caller="cli", capture_id=cid), resource_id=rid
        )
    resolved_text = json.dumps(resolved, ensure_ascii=False)
    for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_AUTH", "TOP_AUTH", "signature="):
        assert leak not in resolved_text, leak

    # Verify sources_read and search_library also redact signed URLs.
    from siftark.application.capabilities.resources import search_library, sources_read

    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE captures SET submitted_url=?, resolved_page_url=? WHERE capture_id=?",
            (
                "https://example.com/sub?signature=SECRET_SRC&token=TOP_SRC",
                "https://example.com/res?signature=SECRET_SRC&token=TOP_SRC",
                cid,
            ),
        )
        conn.commit()
        src_data = sources_read(conn, resource_id=rid, capture_id=cid)
        src_text = json.dumps(src_data, ensure_ascii=False)
        for leak in ("SECRET_SRC", "TOP_SRC", "signature="):
            assert leak not in src_text, leak
        assert src_data["capture"]["submitted_url"] == "https://example.com/sub"
        assert src_data["capture"]["resolved_page_url"] == "https://example.com/res"
        srch = search_library(conn, "example")
        srch_text = json.dumps(srch, ensure_ascii=False)
        for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_SRC", "TOP_SRC", "signature="):
            assert leak not in srch_text, leak

    mcp_search = await server.call_tool("search_library", {"query": "example"})
    assert not mcp_search.is_error
    for leak in ("SECRET_OVR", "TOP_OVR", "SECRET_SRC", "TOP_SRC", "signature="):
        assert leak not in mcp_search.content[0].text, leak


@pytest.mark.anyio
async def test_r7_b01_external_reads_search_and_packaged_cli_redact_signed_urls_across_truncation(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from siftark.application.capabilities.resources import documents_read, search_library

    service, rid, cid = _seed(tmp_path)
    long_signed_url = (
        "https://cdn.example.com/" + ("a" * 80) + "/asset?signature=SECRET_TRUNC&token=TOP_TRUNC"
    )
    signed_sub = "https://example.com/post?signature=SECRET_PROV&token=TOP_PROV"
    signed_title = "标题 https://example.com/t?signature=SECRET_TITLE&token=TOP_TITLE"
    signed_author = "作者 https://example.com/u?signature=SECRET_AUTH2&token=TOP_AUTH2"
    block_text = f"前缀 {long_signed_url} 目标关键词needle 结尾"
    doc_id = "01DOC_R7B01_00000000000001"
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET title=?, author=? WHERE resource_id=?",
            (signed_title, signed_author, rid),
        )
        conn.execute(
            "UPDATE captures SET submitted_url=?, resolved_page_url=? WHERE capture_id=?",
            (signed_sub, signed_sub, cid),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'source', ?)",
            (doc_id, cid, block_text),
        )
        conn.commit()

    leaks = (
        "SECRET_TRUNC",
        "TOP_TRUNC",
        "SECRET_PROV",
        "TOP_PROV",
        "SECRET_TITLE",
        "TOP_TITLE",
        "SECRET_AUTH2",
        "TOP_AUTH2",
        "signature=",
        "token=",
    )
    server = build_server(service)

    docs_raw = await server.call_tool(
        "read_capture_documents", {"resource_id": rid, "capture_id": cid}
    )
    assert not docs_raw.is_error
    for blk in json.loads(docs_raw.content[0].text)["blocks"]:
        assert blk["submitted_url"] == "https://example.com/post"
        for leak in ("SECRET_PROV", "TOP_PROV", "signature=", "token="):
            assert leak not in blk["submitted_url"], ("mcp docs submitted_url", leak)

    span_raw = await server.call_tool("read_source_span", {"doc_id": doc_id})
    assert not span_raw.is_error
    span_prov = json.loads(span_raw.content[0].text)["provenance"]
    assert span_prov["submitted_url"] == "https://example.com/post"
    for leak in ("SECRET_PROV", "TOP_PROV", "signature=", "token="):
        assert leak not in json.dumps(span_prov, ensure_ascii=False), ("mcp span prov", leak)

    mcp_srch = await server.call_tool("search_library", {"query": "目标关键词needle"})
    assert not mcp_srch.is_error
    for leak in leaks:
        assert leak not in mcp_srch.content[0].text, ("mcp search", leak)

    mcp_ask = await server.call_tool("ask_library", {"question": "目标关键词needle"})
    assert not mcp_ask.is_error
    for leak in leaks:
        assert leak not in mcp_ask.content[0].text, ("mcp ask", leak)

    with service.catalog_connection() as conn:
        cap_docs = documents_read(conn, service.cfg.library_root, resource_id=rid, capture_id=cid)
        for blk in cap_docs["blocks"]:
            assert blk["submitted_url"] == "https://example.com/post"
            for leak in ("SECRET_PROV", "TOP_PROV", "signature=", "token="):
                assert leak not in blk["submitted_url"], ("cap docs submitted_url", leak)
        cap_srch = search_library(conn, "目标关键词needle")
        for leak in leaks:
            assert leak not in json.dumps(cap_srch, ensure_ascii=False), ("cap search", leak)

    from siftark.cli import packaged

    monkeypatch.setattr("siftark.cli.app.default_config", lambda _r=None: service.cfg)
    assert packaged.main(["search", "目标关键词needle"]) == 0
    pkg_plain = capsys.readouterr().out
    assert "目标关键词needle" in pkg_plain
    for leak in leaks:
        assert leak not in pkg_plain, ("packaged cli plain search", leak)

    assert packaged.main(["search", "目标关键词needle", "--json"]) == 0
    pkg_json = capsys.readouterr().out
    pkg_doc = json.loads(pkg_json)
    assert pkg_doc["ok"] is True
    assert pkg_doc["data"]["total"] >= 1
    assert "目标关键词needle" in pkg_json
    for leak in leaks:
        assert leak not in pkg_json, ("packaged cli json search", leak)

    root_arg = str(service.cfg.library_root)
    assert cli_app.main(["search", "目标关键词needle", "--root", root_arg]) == 0
    full_out = capsys.readouterr().out
    assert "目标关键词needle" in full_out
    for leak in leaks:
        assert leak not in full_out, ("full cli search", leak)


@pytest.mark.anyio
async def test_r8_b01_qa_prompt_and_evidence_redact_signed_urls_across_body_title_and_user_meta(
    tmp_path: Path,
) -> None:
    from siftark.jobs import new_ulid
    from siftark.qa.answer import ask_library

    service, rid, cid = _seed(tmp_path)
    rid2 = new_ulid()
    cid2 = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET title=? WHERE resource_id=?",
            ("标题 https://example.com/t?signature=SECRET_QA_T&token=TOP_QA_T", rid),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'source', ?)",
            (
                "01DOC_R8B01_00000000000001",
                cid,
                "正文 https://cdn.example.com/b?signature=SECRET_QA_B&token=TOP_QA_B qauniqkey",
            ),
        )
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'r8-b01-2', 'article', ?)",
            (rid2, "二号 https://example.com/t2?signature=SECRET_QA_T2&token=TOP_QA_T2"),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, 'https://example.com/2', "
            "'2026-12-29T05:00:00.000Z', 'public', 'web', '1', 'full_text', 1, '[]', ?)",
            (cid2, rid2, f"objects/{rid2}/captures/{cid2}"),
        )
        conn.execute(
            "INSERT INTO user_notes(note_id, resource_id, capture_id, kind, author, status, body) "
            "VALUES (?, ?, ?, 'note', 'user', 'active', ?)",
            (
                new_ulid(),
                rid2,
                cid2,
                "笔记 https://example.com/n?signature=SECRET_QA_N&token=TOP_QA_N qauniqkey",
            ),
        )
        rid3 = new_ulid()
        cid3 = new_ulid()
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'r8-b01-3', 'article', '三号')",
            (rid3,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, 'https://example.com/3', "
            "'2026-12-29T05:00:00.000Z', 'public', 'web', '1', 'full_text', 1, '[]', ?)",
            (cid3, rid3, f"objects/{rid3}/captures/{cid3}"),
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, title_override) VALUES (?, ?)",
            (
                rid3,
                "命名 https://example.com/o?signature=SECRET_QA_O&token=TOP_QA_O qauniqkey",
            ),
        )
        conn.commit()

    captured_prompts: list[str] = []

    class _RecordingLlm:
        def complete(self, system: str, user: str, **kwargs) -> str:
            del system, kwargs
            captured_prompts.append(user)
            return "参考结果 [来源1] [来源2] [来源3]"

    with service.catalog_connection() as conn:
        outcome = ask_library(conn, "qauniqkey", llm=_RecordingLlm())

    assert len(captured_prompts) == 1
    assert len(outcome.evidence) == 3
    prompt = captured_prompts[0]
    ev_json = json.dumps(
        [{"title": s.title, "text": s.text} for s in outcome.evidence],
        ensure_ascii=False,
    )
    leaks = (
        "SECRET_QA_T",
        "TOP_QA_T",
        "SECRET_QA_B",
        "TOP_QA_B",
        "SECRET_QA_T2",
        "TOP_QA_T2",
        "SECRET_QA_N",
        "TOP_QA_N",
        "SECRET_QA_O",
        "TOP_QA_O",
        "signature=",
        "token=",
    )
    for leak in leaks:
        assert leak not in prompt, ("llm prompt", leak)
        assert leak not in ev_json, ("qa evidence", leak)

    server = build_server(service)
    mcp_ask = await server.call_tool("ask_library", {"question": "qauniqkey"})
    assert not mcp_ask.is_error
    for leak in leaks:
        assert leak not in mcp_ask.content[0].text, ("mcp ask_library", leak)


@pytest.mark.anyio
async def test_r9_b01_qa_question_redacts_signed_url_and_isolates_manual_import_note_title(
    tmp_path: Path,
) -> None:
    from siftark.jobs import new_ulid
    from siftark.qa.answer import ask_library
    from siftark.search.scope import SearchScope

    service, rid, cid = _seed(tmp_path)
    signed_q = "请查 qahitkey https://example.com/q?signature=SECRET_Q&token=TOP_Q"
    private_note = "我的私人进口备注绝不外传"
    rid_imp = new_ulid()
    cid_imp = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'source', ?)",
            ("01DOC_R9B01_00000000000001", cid, f"正文包含 {signed_q} 说明"),
        )
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'local', 'r9-b04-imp', 'video', ?)",
            (rid_imp, private_note),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, 'local://r9-b04', '2026-12-30T01:00:00.000Z', "
            "'public', 'local_import', 'manual', 'local_transcript', 1, '[]', ?)",
            (cid_imp, rid_imp, f"objects/{rid_imp}/captures/{cid_imp}"),
        )
        conn.execute(
            "INSERT INTO user_notes(note_id, resource_id, capture_id, kind, author, status, body) "
            "VALUES (?, ?, ?, 'note', 'user', 'active', ?)",
            (new_ulid(), rid_imp, cid_imp, private_note),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'asr', '转写内容包含 asrnoteisolation')",
            ("01DOC_R9B04_00000000000001", cid_imp),
        )
        conn.commit()

    prompts: list[str] = []

    class _RecordingLlm:
        def complete(self, system: str, user: str, **kwargs) -> str:
            del system, kwargs
            prompts.append(user)
            return "已找到相关说明 [来源1]"

    with service.catalog_connection() as conn:
        outcome = ask_library(conn, signed_q, llm=_RecordingLlm())
        miss_outcome = ask_library(
            conn,
            "不存在词zzz https://example.com/miss?signature=SECRET_MISS&token=TOP_MISS",
            llm=_RecordingLlm(),
        )
    assert len(prompts) == 1
    assert "https://example.com/q" in outcome.question
    for leak in ("SECRET_Q", "TOP_Q", "signature=", "token="):
        assert leak not in prompts[0], ("prompt", leak)
        assert leak not in outcome.question, ("outcome.question", leak)
    from siftark.qa.answer import ask_user_prompt

    direct_prompt = ask_user_prompt(signed_q, outcome.evidence)
    for leak in ("SECRET_Q", "TOP_Q", "signature=", "token="):
        assert leak not in direct_prompt, ("direct ask_user_prompt", leak)
    assert "https://example.com/miss" in miss_outcome.question
    for leak in ("SECRET_MISS", "TOP_MISS", "signature=", "token="):
        assert leak not in miss_outcome.question, ("miss_outcome.question", leak)

    server = build_server(service)
    mcp_res = await server.call_tool("ask_library", {"question": signed_q})
    assert not mcp_res.is_error
    mcp_doc = json.loads(mcp_res.content[0].text)
    assert "https://example.com/q" in mcp_doc["question"]
    for leak in ("SECRET_Q", "TOP_Q", "signature=", "token="):
        assert leak not in mcp_res.content[0].text, ("mcp ask question", leak)

    # R9-B04: manual import private note stored as resources.title must not enter ASR QA prompt/MCP.
    asr_prompts: list[str] = []

    class _AsrRecordingLlm:
        def complete(self, system: str, user: str, **kwargs) -> str:
            del system, kwargs
            asr_prompts.append(user)
            return "转写提到 asrnoteisolation [来源1]"

    with service.catalog_connection() as conn:
        asr_outcome = ask_library(
            conn,
            "asrnoteisolation",
            llm=_AsrRecordingLlm(),
            scope=SearchScope(origins=("asr",)),
        )
    assert len(asr_prompts) == 1
    assert len(asr_outcome.evidence) == 1
    assert asr_outcome.evidence[0].title is None
    assert private_note not in asr_prompts[0]

    mcp_asr = await server.call_tool("ask_library", {"question": "asrnoteisolation"})
    assert not mcp_asr.is_error
    assert private_note not in mcp_asr.content[0].text


def test_r9_s01_packaged_and_capability_search_exclude_removed_and_historical_derivations(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from siftark.application.capabilities.resources import search_library
    from siftark.cli import packaged
    from siftark.jobs import new_ulid

    service, rid, cid = _seed(tmp_path)
    rid_removed = new_ulid()
    cid_removed = new_ulid()
    old_drv = new_ulid()
    cur_drv = new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO derived_sets(derivation_id, capture_id, kind, revision, "
            "is_current, basis) VALUES (?, ?, 'extraction', 1, 0, 'oldhash')",
            (old_drv, cid),
        )
        conn.execute(
            "INSERT INTO derived_sets(derivation_id, capture_id, kind, revision, "
            "is_current, basis) VALUES (?, ?, 'extraction', 2, 1, 'curhash')",
            (cur_drv, cid),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text, derivation_id) "
            "VALUES (?, ?, 0, 'paragraph', 'source', '历史版本独有词 r9s01scope', ?)",
            ("01DOC_R9S01_OLD_0000000001", cid, old_drv),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text, derivation_id) "
            "VALUES (?, ?, 0, 'paragraph', 'source', '当前有效正文 r9s01scope', ?)",
            ("01DOC_R9S01_CUR_0000000001", cid, cur_drv),
        )
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES (?, 'web', 'r9-s01-rm', 'article', '已移除文章')",
            (rid_removed,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES (?, ?, 'https://example.com/rm', '2026-12-30T01:00:00.000Z', "
            "'public', 'web', '1', 'full_text', 1, '[]', ?)",
            (cid_removed, rid_removed, f"objects/{rid_removed}/captures/{cid_removed}"),
        )
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, removed_at) "
            "VALUES (?, '2026-12-30T02:00:00.000Z')",
            (rid_removed,),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'source', '已移除正文 r9s01scope')",
            ("01DOC_R9S01_RM_00000000001", cid_removed),
        )
        conn.commit()
        cap_res = search_library(
            conn, "r9s01scope https://example.com/s?signature=SECRET_SRCH&token=TOP_SRCH"
        )
    assert "SECRET_SRCH" not in cap_res["query"]
    assert "TOP_SRCH" not in cap_res["query"]
    assert "signature=" not in cap_res["query"]
    assert cap_res["total"] == 0

    with service.catalog_connection() as conn:
        scoped_res = search_library(conn, "r9s01scope")
    assert [h["doc_id"] for h in scoped_res["hits"]] == ["01DOC_R9S01_CUR_0000000001"]

    monkeypatch.setattr("siftark.cli.app.default_config", lambda _r=None: service.cfg)
    assert packaged.main(["search", "r9s01scope"]) == 0
    plain = capsys.readouterr().out
    assert "当前有效正文" in plain
    assert "历史版本独有词" not in plain
    assert "已移除正文" not in plain

    assert packaged.main(["search", "r9s01scope", "--json"]) == 0
    jdoc = json.loads(capsys.readouterr().out)
    assert jdoc["ok"] is True
    assert [h["doc_id"] for h in jdoc["data"]["hits"]] == ["01DOC_R9S01_CUR_0000000001"]


def test_r9_s02_read_translation_accepts_pre_0120_raw_url_basis_without_leaking_query(
    tmp_path: Path,
) -> None:
    import hashlib

    from siftark.jobs import new_ulid
    from siftark.service import translation

    service, rid, cid = _seed(tmp_path)
    raw_url = "https://example.com/article?signature=SECRET_TR&utm=1"
    with service.catalog_connection() as conn:
        conn.execute(
            "UPDATE resources SET title='Hello World' WHERE resource_id=?",
            (rid,),
        )
        conn.execute(
            "UPDATE captures SET submitted_url=? WHERE capture_id=?",
            (raw_url, cid),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, kind, origin, text) "
            "VALUES (?, ?, 0, 'paragraph', 'source', 'This is an English article paragraph.')",
            ("01DOC_R9S02_00000000000001", cid),
        )
        conn.commit()
        blocks = translation.source_blocks(conn, cid)
        assert blocks[0]["submitted_url"] == "https://example.com/article"
        legacy_blocks = [{**b, "submitted_url": raw_url} for b in blocks]
        legacy_basis = translation.basis("Hello World", legacy_blocks)

        rel = f"captures/{cid}/translation-legacy.json"
        dest = service.cfg.library_root / "objects" / rid / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "revision": translation.REVISION,
                "basis": legacy_basis,
                "capture_id": cid,
                "title": "你好世界",
                "blocks": [
                    {
                        "doc_id": blocks[0]["doc_id"],
                        "text": "这是一段英文文章段落。",
                        "section": blocks[0]["section"],
                    }
                ],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        dest.write_bytes(payload)
        conn.execute(
            "INSERT INTO artifacts(artifact_id, capture_id, kind, path, mime, bytes, sha256) "
            "VALUES (?, ?, ?, ?, 'application/json', ?, ?)",
            (
                new_ulid(),
                cid,
                translation.KIND,
                rel,
                len(payload),
                hashlib.sha256(payload).hexdigest(),
            ),
        )
        conn.commit()
        copy = translation.reading_copy(conn, service.cfg.library_root, rid, cid, "Hello World")
    assert copy["ready"] is True
    assert copy["show_chinese"] is True
    assert copy["title"] == "你好世界"
    assert copy["blocks"][0]["text"] == "这是一段英文文章段落。"
    assert copy["blocks"][0]["submitted_url"] == "https://example.com/article"
    assert "SECRET_TR" not in json.dumps(copy, ensure_ascii=False)
    assert "signature=" not in json.dumps(copy, ensure_ascii=False)
