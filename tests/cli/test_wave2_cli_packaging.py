"""Wave 2 regression tests for CLI, packaged dispatcher, packaging, and hygiene guards."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from siftark.cli import app as cli_app
from siftark.cli import packaged
from siftark.plugins import Plugin, register_plugin, reset_plugins
from siftark.service import ClipService, LibraryConfig

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "macos"


def _load_module(name: str, path: Path):
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_packaged_and_build_native_allowlists_match_and_block_injection() -> None:
    bn = _load_module("siftark_build_native_w2", PACKAGING_DIR / "build_native.py")
    assert bn._FORBIDDEN_PACKAGED_CLI == packaged._FORBIDDEN_PACKAGED_COMMANDS
    assert bn._CORE_PACKAGED_CLI == packaged.ALLOWED_TOP_LEVEL
    assert "reindex" in packaged.ALLOWED_TOP_LEVEL
    assert "reindex" in packaged._ALLOWED_SUBCOMMANDS["embeddings"]

    for forbidden in (
        "approve",
        "approve-request",
        "deep-read",
        "vision-sample",
        "backup",
        "restore-check",
        "restore-backup",
        "delete",
        "purge",
        "init",
        "policy",
        "worker",
        "run-stages",
        "gui",
        "import",
        "resources:delete",
        "mcp:approve",
        "embeddings:purge",
        "custom:delete",
    ):
        with pytest.raises(ValueError):
            bn.validate_plugin_cli_commands([forbidden])

    assert bn.validate_plugin_cli_commands(["my-plugin:status", "my-plugin:run"]) == ["my-plugin"]

    try:
        register_plugin(
            Plugin(
                name="evil-test",
                packaged_cli_commands=frozenset(
                    {"approve", "resources:delete", "custom:purge", "safe-cmd:status"}
                ),
            )
        )
        top, subs = packaged._effective_allowlists()
        assert "approve" not in top
        assert "delete" not in subs["resources"]
        assert "custom" not in top
        assert "safe-cmd" in top and subs["safe-cmd"] == frozenset({"status"})
        assert packaged._is_allowed(["safe-cmd", "status"]) is True
        assert packaged._is_allowed(["safe-cmd", "delete"]) is False
        assert packaged._is_allowed(["reindex"]) is True
        assert packaged._is_allowed(["embeddings", "reindex"]) is True
        assert packaged._is_allowed(["backup"]) is False
        assert packaged._is_allowed(["restore-check", "x"]) is False
        assert packaged._is_allowed(["approve", "--resource", "r", "--scopes", "asr"]) is False
    finally:
        reset_plugins()


def test_packaged_double_dash_stops_root_and_request_scanning() -> None:
    assert packaged.is_root_override(["search", "--root", "/tmp/x"]) is True
    assert packaged.is_root_override(["search", "--", "--root"]) is False
    assert packaged._is_allowed(["search", "--", "--root"]) is True
    assert packaged._is_allowed(["capture", "--", "--request"]) is False


def test_packaged_shell_wrapper_sets_bundled_fastembed_and_updates_usage(tmp_path: Path) -> None:
    bn = _load_module("siftark_build_native_w2_wrap", PACKAGING_DIR / "build_native.py")
    resources = tmp_path / "Siftark.app/Contents/Resources"
    # Stage under a non-desktop basename because tests/_background_guard.py blocks "siftark".
    wrapper = resources / "bin/siftark-cli-wrapper"
    runtime_bin = resources / "runtime/bin"
    embeddings_dir = resources / "embeddings"
    runtime_bin.mkdir(parents=True)
    embeddings_dir.mkdir(parents=True)
    bn._install_cli_wrapper(wrapper, ["demo-ext"])
    stub_py = runtime_bin / "python3"
    stub_py.write_text(
        '#!/bin/sh\nprintf "%s\\n" "${FASTEMBED_CACHE_PATH:-}"\n',
        encoding="utf-8",
    )
    stub_py.chmod(0o755)

    help_proc = subprocess.run([str(wrapper), "--help"], capture_output=True, text=True, check=True)
    assert "reindex" in help_proc.stdout
    assert "demo-ext" in help_proc.stdout

    env = {"PATH": "/usr/bin:/bin", "TMPDIR": os.environ.get("TMPDIR", "/tmp")}
    run_proc = subprocess.run(
        [str(wrapper), "reindex"], env=env, capture_output=True, text=True, check=True
    )
    # Empty Resources/embeddings must leave FASTEMBED_CACHE_PATH unset so Python validates weights.
    assert embeddings_dir.is_dir()
    assert run_proc.stdout.strip() == ""


def test_browser_host_preserves_extension_origin_with_extra_args(tmp_path: Path) -> None:
    resources = tmp_path / "Siftark.app/Contents/Resources"
    host = resources / "browser/host"
    runtime_bin = resources / "runtime/bin"
    host.parent.mkdir(parents=True)
    runtime_bin.mkdir(parents=True)
    shutil.copy2(PACKAGING_DIR / "browser-host", host)
    host.chmod(0o755)
    stub_py = runtime_bin / "python3"
    stub_py.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n', encoding="utf-8")
    stub_py.chmod(0o755)

    proc = subprocess.run(
        [str(host), "--parent-window=0", "chrome-extension://abc123/"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "chrome-extension://abc123/" in proc.stdout


def test_build_native_write_sha256sums_and_overlay_repo_flag(tmp_path: Path) -> None:
    bn = _load_module("siftark_build_native_w2_sums", PACKAGING_DIR / "build_native.py")
    dmg = tmp_path / "Siftark-0.1.0-arm64.dmg"
    ext = tmp_path / "siftark-browser-extension-0.1.0.zip"
    dmg.write_bytes(b"fake-dmg")
    ext.write_bytes(b"fake-zip")
    written = bn.write_sha256sums([dmg, ext])
    assert written == [tmp_path / "SHA256SUMS.txt"]
    lines = written[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert lines[0].endswith("  Siftark-0.1.0-arm64.dmg")
    assert lines[1].endswith("  siftark-browser-extension-0.1.0.zip")

    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(PACKAGING_DIR / "build_native.py"),
            "--allow-dirty",
            "--overlay-repo",
            str(tmp_path / "missing-overlay"),
            "--out",
            str(tmp_path / "out"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "--overlay-repo directory not found" in proc.stderr


def test_cli_root_before_subcommand_and_stdin_json_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    lib = tmp_path / "vault"
    ClipService(LibraryConfig(lib), embedder=None)

    assert cli_app.main(["--root", str(lib), "search", "hello", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True

    monkeypatch.setattr("sys.stdin", io.StringIO('{"query": 123}'))
    assert cli_app.main(["--root", str(lib), "search", "--json", "--stdin-json", "ok"]) == 1
    bad = json.loads(capsys.readouterr().out)
    assert bad["ok"] is False and bad["error"]["code"] == "invalid_input"

    # --root before capture --request reaches machine mode cleanly.
    assert (
        cli_app.main(
            ["--root", str(lib), "capture", "https://example.com/a", "--request", "--json"]
        )
        in (0, 1)
    )
    cap_out = json.loads(capsys.readouterr().out)
    assert cap_out["schema"] == "siftark.cli/v1"


def test_cli_machine_schema_mismatch_and_corrupt_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from siftark.catalog import connect, current_version, migrate

    # Read-only search on v7 stays strictly non-mutating and returns ok=True (test_r2_s04 contract).
    v7 = tmp_path / "v7"
    v7.mkdir()
    conn = connect(v7 / "catalog.sqlite")
    migrate(conn, target=7)
    conn.close()
    assert cli_app.main(["--root", str(v7), "search", "hi", "--json"]) == 0
    srch_v7 = json.loads(capsys.readouterr().out)
    assert srch_v7["ok"] is True
    chk_v7 = connect(v7 / "catalog.sqlite")
    assert current_version(chk_v7) == 7
    chk_v7.close()

    # Reindex MUST refuse implicit migration (v8 -> v9) in both CLI and packaged modes.
    v8 = tmp_path / "v8"
    v8.mkdir()
    c8 = connect(v8 / "catalog.sqlite")
    migrate(c8, target=8)
    c8.close()
    assert cli_app.main(["--root", str(v8), "reindex"]) == 1
    assert "schema_upgrade_required" in capsys.readouterr().err
    assert cli_app.main(["--root", str(v8), "embeddings", "reindex"]) == 1
    assert "schema_upgrade_required" in capsys.readouterr().err
    monkeypatch.setenv("SIFTARK_LIBRARY_ROOT", str(v8))
    assert packaged.main(["reindex"]) == 1
    pkg_re = json.loads(capsys.readouterr().out)
    assert pkg_re["ok"] is False and pkg_re["error"]["code"] == "schema_upgrade_required"
    assert packaged.main(["embeddings", "reindex"]) == 1
    pkg_emb_re = json.loads(capsys.readouterr().out)
    assert pkg_emb_re["ok"] is False and pkg_emb_re["error"]["code"] == "schema_upgrade_required"
    chk_v8 = connect(v8 / "catalog.sqlite")
    assert current_version(chk_v8) == 8
    chk_v8.close()

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "catalog.sqlite").write_bytes(b"not a sqlite database")
    assert cli_app.main(["--root", str(corrupt), "doctor", "--json"]) == 1
    doc_err = json.loads(capsys.readouterr().out)
    assert doc_err["error"]["code"] == "corrupt_catalog"

    assert cli_app.main(["--root", str(corrupt), "search", "hi", "--json"]) == 1
    srch_err = json.loads(capsys.readouterr().out)
    assert srch_err["error"]["code"] == "corrupt_catalog"

    monkeypatch.setenv("SIFTARK_LIBRARY_ROOT", str(corrupt))
    assert packaged.main(["reindex"]) == 1
    re_corrupt = json.loads(capsys.readouterr().out)
    assert re_corrupt["error"]["code"] == "corrupt_catalog"

    # Packaged reindex must not create a ghost empty vault.
    missing = tmp_path / "ghost-reindex"
    monkeypatch.setenv("SIFTARK_LIBRARY_ROOT", str(missing))
    assert packaged.main(["reindex"]) == 1
    re_miss = json.loads(capsys.readouterr().out)
    assert re_miss["error"]["code"] == "catalog_missing"
    assert not missing.exists()


def test_cli_doctor_human_exit_code_and_init_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    missing = tmp_path / "missing-vault"
    assert cli_app.main(["doctor", "--root", str(missing)]) == 1
    assert "missing/mismatch" in capsys.readouterr().out

    def _deny(_cfg):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(cli_app, "init_library", _deny)
    assert cli_app.main(["init", "--root", str(tmp_path / "ro")]) == 1
    err = capsys.readouterr().err
    assert "没有权限" in err and "Traceback" not in err


def test_cli_worker_wires_lazy_embedder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    captured_service: list[object] = []
    captured_worker: list[object] = []

    class _FakeService:
        def __init__(self, cfg, *, embedder=None):
            self.embedder = embedder
            captured_service.append(embedder)

    class _FakeWorker:
        def __init__(self, service, *, embedder=None, kinds=()):
            self.service = service
            captured_worker.append(embedder)

        def run_once(self, *, limit=8):
            return []

    monkeypatch.setattr(cli_app, "_load_embedder", lambda: sentinel)
    monkeypatch.setattr(cli_app, "ClipService", _FakeService)
    monkeypatch.setattr("siftark.jobs.worker.StageWorker", _FakeWorker)
    assert cli_app.main(["worker", "--root", str(tmp_path), "--once"]) == 0
    assert captured_service == [sentinel]
    assert captured_worker == [sentinel]


def test_cli_summarize_fresh_returns_nonzero_on_failed_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "sum-lib"
    ClipService(LibraryConfig(lib), embedder=None)
    conn = sqlite3.connect(lib / "catalog.sqlite")
    try:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
            "VALUES ('r1', 'web', 'https://example.com/1', 'article', 'T')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) VALUES ('c1', 'r1', 'https://example.com/1', "
            "'2026-12-31T00:00:00Z', 'public', 'web', '1', 'full_text', 1, '[]', 'objects/r1/c1')"
        )
        conn.commit()
    finally:
        conn.close()

    def _fake_regen(self, capture_id, *, fresh=False):
        assert capture_id == "c1" and fresh is True
        return SimpleNamespace(
            action_status=SimpleNamespace(value="accepted"),
            summary_outcome=SimpleNamespace(ok=False),
            message="summary failed",
            next_action="retry",
        )

    monkeypatch.setattr(ClipService, "regenerate_summary", _fake_regen)
    assert cli_app.main(["summarize", "r1", "--fresh", "--root", str(lib)]) == 1


def test_cli_approve_forwards_capture_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def _fake_approve(
        self, resource_id, scopes, keep_media=False, *, channel="cli", capture_id=None
    ):
        seen.update(resource_id=resource_id, scopes=list(scopes), capture_id=capture_id)
        return SimpleNamespace(
            job_id="j1",
            permissions_snapshot={"asr": True},
            keep_media=keep_media,
            status="approved",
            request_id=None,
            note="ok",
            next_action="none",
        )

    monkeypatch.setattr(ClipService, "approve", _fake_approve)
    assert (
        cli_app.main(
            [
                "approve",
                "--resource",
                "r1",
                "--capture",
                "cap_specific",
                "--scopes",
                "asr",
                "--root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert seen == {"resource_id": "r1", "scopes": ["asr"], "capture_id": "cap_specific"}


def test_check_oss_hygiene_extended_rules_and_scan_dir(tmp_path: Path) -> None:
    hyg = _load_module("check_oss_hygiene_w2", ROOT / "scripts" / "check_oss_hygiene.py")
    bundle_dir = tmp_path / "dist-scan"
    bundle_dir.mkdir()
    (bundle_dir / "leak.txt").write_text(
        f"path=/ho{'me'}/someone_real/secret\n"
        f"mail=person{'@'}company-real.net\n"
        "ok=contributors@siftark.app\n"
        f"legacy=clip{'-'}library\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [
            sys.executable,
            "-B",
            str(ROOT / "scripts" / "check_oss_hygiene.py"),
            "--scan-dir",
            str(bundle_dir),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    payload = json.loads(res.stdout)
    rules = {v["rule"] for v in payload["violations"]}
    assert {"hardcoded_linux_user_path", "non_example_email", "legacy_token"} <= rules
    assert len([v for v in payload["violations"] if v["rule"] == "non_example_email"]) == 1
    assert hyg.run_checks(ROOT) == []


def test_lazy_imports_for_cli_packaged_and_mcp_server() -> None:
    cli_code = (
        "import sys, siftark.cli.packaged;"
        "bad = {'siftark.cli.app','siftark.asr','siftark.drill','httpx',"
        "'siftark.cli.machine','siftark.plugins'} & sys.modules.keys();"
        "assert not bad, f'eager imports: {sorted(bad)}'"
    )
    cli_proc = subprocess.run(
        [sys.executable, "-c", cli_code], capture_output=True, text=True, check=False
    )
    assert cli_proc.returncode == 0, cli_proc.stderr

    mcp_code = (
        "import sys, siftark.mcp_server;"
        "bad = {'mcp','siftark.service','siftark.qa','siftark.policy'} & sys.modules.keys();"
        "assert not bad, f'eager imports: {sorted(bad)}'"
    )
    mcp_proc = subprocess.run(
        [sys.executable, "-c", mcp_code], capture_output=True, text=True, check=False
    )
    assert mcp_proc.returncode == 0, mcp_proc.stderr
