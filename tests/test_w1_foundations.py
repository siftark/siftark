"""Comprehensive regression tests for Wave 1 foundations (v0.2.0)."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from siftark.application.mcp_config import build_mcp_config
from siftark.application.transcription_settings import (
    probe_transcription_service,
    save_asr_endpoint,
)
from siftark.asr.destination import is_local_asr_ready, probe_local_asr
from siftark.asr.omlx import OmlxAsrProvider
from siftark.capabilities import (
    CAP_METADATA,
    CAPABILITY_LABELS_EN,
    EVIDENCE_LABELS_EN,
    EvidenceRef,
    PlatformCapability,
    as_rows,
)
from siftark.cli import app as cli_app
from siftark.cli.machine import _ro_doctor
from siftark.plugins import HealthCheck, PlatformPlugin, Plugin, register_plugin
from siftark.policy.default import DEFAULT_POLICY_DICT, write_default_policy
from siftark.policy.engine import Policy, classify_asr_endpoint
from siftark.policy.network import NetworkForbidden
from siftark.policy.secrets import default_secrets_dir
from siftark.search.embeddings import EMBEDDING_DIM, FakeEmbeddingProvider
from siftark.service import ClipService, LibraryConfig, subscriptions
from siftark.service.user_config import (
    config_file_path,
    load_raw_config,
    load_user_config,
    save_user_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. Capabilities localization & OSS hygiene
# ---------------------------------------------------------------------------


def test_capabilities_en_rows_and_hygiene() -> None:
    import siftark.capabilities as cap_mod

    src = Path(cap_mod.__file__).read_text(encoding="utf-8")
    assert "抖音" not in src
    assert "a_bogus" not in src

    assert CAPABILITY_LABELS_EN[CAP_METADATA] == "Metadata"
    assert "Implemented" in EVIDENCE_LABELS_EN["implemented"]

    register_plugin(
        Plugin(
            name="en-cap-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_en",
                    label="演示站",
                    label_en="Demo Site",
                    source_kind="demo_en",
                    capability=PlatformCapability(
                        platform="demo_en",
                        display_name="演示站",
                        display_name_en="Demo Site",
                        capabilities=frozenset({CAP_METADATA}),
                        login_required=True,
                        login_note="需登录账号",
                        login_note_en="Account required",
                        limits=("仅限单页",),
                        limits_en=("Single page only",),
                        evidence=(EvidenceRef("implemented", "demo/"),),
                    ),
                ),
            ),
        )
    )
    en_rows = {r["platform"]: r for r in as_rows("en-US")}
    zh_rows = {r["platform"]: r for r in as_rows("zh-CN")}
    assert en_rows["youtube"]["capabilities"] == "Metadata, Platform Subtitles, Origin Playback"
    assert en_rows["youtube"]["login"].startswith("No login required")
    assert en_rows["demo_en"]["display_name"] == "Demo Site"
    assert en_rows["demo_en"]["login"] == "Login required; Account required"
    assert en_rows["demo_en"]["limits"] == ["Single page only"]
    assert zh_rows["demo_en"]["display_name"] == "演示站"


# ---------------------------------------------------------------------------
# 2. user_config ui_language + Linux XDG wiring
# ---------------------------------------------------------------------------


def test_user_config_ui_language_precedence_and_linux_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SIFTARK_CONFIG_PATH", raising=False)
    monkeypatch.delenv("SIFTARK_SECRETS_DIR", raising=False)
    monkeypatch.delenv("SIFTARK_UI_LANGUAGE", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))

    assert config_file_path() == tmp_path / "xdg-cfg/siftark/config.json"
    cfg0 = load_user_config()
    assert cfg0.library_root == tmp_path / "xdg-data/siftark/library"
    assert cfg0.backup_root == tmp_path / "xdg-data/siftark/backups"
    assert cfg0.secrets_dir == tmp_path / "xdg-cfg/siftark/secrets"
    assert cfg0.ui_language == "zh-CN"

    save_user_config({"ui_language": "en_GB", "custom_plugin_key": "keep-me"})
    raw = load_raw_config()
    assert raw["ui_language"] == "en-US"
    assert raw["custom_plugin_key"] == "keep-me"
    assert load_user_config().ui_language == "en-US"

    # Env override beats config.json.
    monkeypatch.setenv("SIFTARK_UI_LANGUAGE", "zh")
    assert load_user_config().ui_language == "zh-CN"


# ---------------------------------------------------------------------------
# 3. policy/secrets + policy/default Linux XDG + classify_asr_endpoint dots
# ---------------------------------------------------------------------------


def test_policy_linux_secrets_and_write_default_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("SIFTARK_SECRETS_DIR", raising=False)
    monkeypatch.delenv("SIFTARK_CONFIG_PATH", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    assert default_secrets_dir() == tmp_path / ".config/siftark/secrets"
    p1 = write_default_policy(tmp_path / "p1.json")
    doc1 = json.loads(p1.read_text(encoding="utf-8"))
    assert doc1["asr"]["key_ref"] == "~/.config/siftark/secrets/omlx_api_key"

    custom_xdg = tmp_path / "my-xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_xdg))
    assert default_secrets_dir() == custom_xdg / "siftark/secrets"
    p2 = write_default_policy(tmp_path / "p2.json")
    doc2 = json.loads(p2.read_text(encoding="utf-8"))
    assert doc2["asr"]["key_ref"] == str(custom_xdg / "siftark/secrets/omlx_api_key")


def test_classify_asr_endpoint_trailing_dot_consistency() -> None:
    assert classify_asr_endpoint("http://localhost:8000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("http://localhost.:8000/v1/audio/transcriptions") == "local"
    assert classify_asr_endpoint("http://localhost..:8000/v1/audio/transcriptions") == "invalid"
    assert classify_asr_endpoint("http://127.0.0.1..:8000/v1/audio/transcriptions") == "invalid"
    assert classify_asr_endpoint("http://.:8000/v1/audio/transcriptions") == "invalid"


# ---------------------------------------------------------------------------
# 4. probe_local_asr NetworkGuard allowlist + save_asr_endpoint auto-allowlist
# ---------------------------------------------------------------------------


def test_probe_local_asr_enforces_policy_allowlist_and_save_asr_endpoint_updates_it(
    tmp_path: Path,
) -> None:
    called = []

    def _transport_handler(req: httpx.Request) -> httpx.Response:
        called.append(str(req.url))
        return httpx.Response(200, json={"data": [{"id": "whisper-large"}]})

    transport = httpx.MockTransport(_transport_handler)
    policy = Policy.from_dict(copy.deepcopy(DEFAULT_POLICY_DICT))  # allows 127.0.0.1:8000 only

    # Non-allowlisted loopback port must be blocked BEFORE any HTTP request.
    blocked = probe_local_asr(
        "http://127.0.0.1:9001/v1/audio/transcriptions",
        policy=policy,
        transport=transport,
    )
    assert blocked["reachable"] is False
    assert blocked["local_asr_ready"] is False
    assert blocked["reason"] == "endpoint_forbidden"
    assert called == []

    # is_local_asr_ready must also reject non-allowlisted loopback port.
    bad_doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    bad_doc["asr"]["endpoint"] = "http://127.0.0.1:9001/v1/audio/transcriptions"
    bad_policy = Policy.from_dict(bad_doc)
    readiness = is_local_asr_ready(bad_policy, transport=transport)
    assert readiness["ready"] is False
    assert readiness["reason"] == "endpoint_forbidden"
    assert called == []

    # Saving a custom loopback port via save_asr_endpoint updates local_service_allowlist
    # so probe_transcription_service AND OmlxAsrProvider(local_only=True) succeed end-to-end!
    svc = ClipService(LibraryConfig(tmp_path / "vault"), embedder=None)
    save_asr_endpoint(svc, endpoint="http://127.0.0.1:9001/v1/audio/transcriptions")
    assert "http://127.0.0.1:9001" in svc.policy.network.local_service_allowlist

    # Re-saving same host:port does not create duplicates.
    save_asr_endpoint(svc, endpoint="http://127.0.0.1:9001/v1/audio/transcriptions")
    assert svc.policy.network.local_service_allowlist.count("http://127.0.0.1:9001") == 1

    probe_ok = probe_transcription_service(svc, transport=transport)
    assert probe_ok["reachable"] is True
    assert probe_ok["local_asr_ready"] is True
    assert called == ["http://127.0.0.1:9001/v1/models"]

    # AsrWorker's OmlxAsrProvider(local_only=True) succeeds without endpoint_forbidden.
    provider = OmlxAsrProvider(svc.policy, transport=transport, local_only=True)
    assert provider.endpoint == "http://127.0.0.1:9001/v1/audio/transcriptions"

    # IPv6 loopback port is also formatted and allowlisted properly.
    save_asr_endpoint(svc, endpoint="http://[::1]:8123/v1/audio/transcriptions")
    assert "http://[::1]:8123" in svc.policy.network.local_service_allowlist
    provider_v6 = OmlxAsrProvider(svc.policy, transport=transport, local_only=True)
    assert provider_v6.endpoint == "http://[::1]:8123/v1/audio/transcriptions"


# ---------------------------------------------------------------------------
# 5. mcp_config OS path_hint + subscriptions secrets confinement
# ---------------------------------------------------------------------------


def test_mcp_config_linux_path_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    cfg = build_mcp_config(tmp_path)
    cd = next(c for c in cfg["clients"] if c["id"] == "claude_desktop")
    assert cd["path_hint"] == "~/.config/Claude/claude_desktop_config.json"


def test_subscriptions_import_confines_against_default_secrets_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sec_dir = tmp_path / "app-secrets"
    sec_dir.mkdir()
    secret_opml = sec_dir / "leak.opml"
    secret_opml.write_text(
        '<?xml version="1.0"?><opml version="2.0"><body>'
        '<outline text="Feed" xmlUrl="https://example.com/rss"/></body></opml>',
        encoding="utf-8",
    )
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(sec_dir))
    with pytest.raises(subscriptions.SubscriptionError):
        subscriptions.import_file(str(secret_opml))

    # Also block OS default secrets dir even when SIFTARK_SECRETS_DIR points elsewhere.
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    xdg_sec = tmp_path / "xdg/siftark/secrets"
    xdg_sec.mkdir(parents=True)
    xdg_opml = xdg_sec / "other.opml"
    xdg_opml.write_text(secret_opml.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(subscriptions.SubscriptionError):
        subscriptions.import_file(str(xdg_opml))


# ---------------------------------------------------------------------------
# 6. CLI worker (--once + embedder + continuous serve), doctor, init, lazy boot, HF_ENDPOINT
# ---------------------------------------------------------------------------


def test_cli_worker_once_indexes_with_embedder_and_continuous_calls_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    lib = tmp_path / "worker-lib"
    svc = ClipService(LibraryConfig(lib), embedder=None)
    md = tmp_path / "doc.md"
    md.write_text("# Heading\n\nVector indexing works through CLI worker.\n", encoding="utf-8")
    svc.import_manual_file(md, "https://example.com/worker-doc")

    fake_emb = FakeEmbeddingProvider(dim=EMBEDDING_DIM)
    monkeypatch.setattr(cli_app, "EMBEDDER", fake_emb)
    assert cli_app.main(["worker", "--once", "--kinds", "index", "--root", str(lib)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["stages_completed"] == 1
    assert out["stages_waiting_embedder"] == 0

    # Continuous mode (without --once) calls StageWorker.serve(), not run_once().
    served: dict[str, object] = {}

    class _FakeServeWorker:
        def __init__(self, service, *, embedder=None, kinds=()):
            served["embedder"] = embedder
            served["kinds"] = kinds

        def run_once(self, *, limit=8):
            raise AssertionError("run_once must not be called in continuous mode")

        def serve(self, *, poll_interval=2.0, stop=None, max_idle_cycles=None):
            served["poll_interval"] = poll_interval
            served["served"] = True

        def stop(self):
            pass

    monkeypatch.setattr("siftark.jobs.worker.StageWorker", _FakeServeWorker)
    assert (
        cli_app.main(
            ["worker", "--kinds", "index", "--poll-interval", "0.25", "--root", str(lib)]
        )
        == 0
    )
    assert served["served"] is True
    assert served["embedder"] is fake_emb
    assert served["poll_interval"] == 0.25


def test_cli_doctor_uses_find_ytdlp_reports_paths_health_checks_license_and_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    missing_lib = tmp_path / "uninitialized"
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(
        "siftark.adapters.ytdlp_output.find_ytdlp",
        lambda: "/opt/homebrew/bin/yt-dlp",
    )

    register_plugin(
        Plugin(
            name="diag-plugin",
            version="1.2.0",
            api_version=2,
            health_checks=(
                HealthCheck(
                    id="ok_check",
                    label="OK Check",
                    check=lambda: {"ok": True, "message": "all good"},
                ),
                HealthCheck(
                    id="boom_check",
                    label="Boom Check",
                    check=lambda _cfg: (_ for _ in ()).throw(RuntimeError("sensitive-detail")),
                ),
            ),
        )
    )

    data = _ro_doctor(LibraryConfig(missing_lib), probe_asr=False)
    assert data["environment"]["yt_dlp"] == "/opt/homebrew/bin/yt-dlp"
    assert data["platform"] == sys.platform
    assert data["config_path"]
    assert data["secrets_dir"]
    assert data["backup_root"]
    assert data["license"]["tier"] == "oss"
    assert data["license"]["edition"] == "community"
    assert any("siftark init" in h for h in data["hints"])
    by_id = {hc["id"]: hc for hc in data["health_checks"]}
    assert by_id["ok_check"]["ok"] is True
    assert by_id["ok_check"]["message"] == "all good"
    assert by_id["boom_check"]["ok"] is False
    assert "sensitive-detail" not in by_id["boom_check"]["message"]

    assert cli_app.main(["doctor", "--root", str(missing_lib)]) == 1
    human = capsys.readouterr().out
    assert "Config Path:" in human
    assert "Secrets Dir:" in human
    assert "Backup Root:" in human
    assert "License:      oss (community)" in human
    assert "/opt/homebrew/bin/yt-dlp" in human
    assert "Health [ok_check]: ok" in human
    assert "Hints:" in human


def test_cli_init_prints_config_secrets_and_next_steps(tmp_path: Path, capsys) -> None:
    lib = tmp_path / "fresh-vault"
    assert cli_app.main(["init", "--root", str(lib)]) == 0
    out = capsys.readouterr().out
    assert "配置文件:" in out
    assert "凭证目录:" in out
    assert "siftark doctor" in out


def test_cli_lazy_boot_does_not_import_clip_service(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "PYTHONPATH": f"{REPO_ROOT / 'src'}:{REPO_ROOT}",
        "SIFTARK_CONFIG_PATH": str(tmp_path / "config.json"),
        "SIFTARK_SECRETS_DIR": str(tmp_path / "secrets"),
    }
    code = (
        "import sys; "
        "from siftark.cli.app import main; "
        "assert main(['version', '--json']) == 0; "
        "assert main(['mcp', 'config', '--root', sys.argv[1], '--json']) == 0; "
        "assert 'siftark.service.orchestrator' not in sys.modules, 'orchestrator eagerly imported'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "bad_endpoint",
    [
        "http://127.0.0.1:8080",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost:9000",
        "http://10.0.0.5:8080",
        "file:///etc/passwd",
        "https://user:secret@hf-mirror.example.com",
    ],
)
def test_cli_embeddings_download_rejects_ssrf_hf_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, bad_endpoint: str
) -> None:
    called: list[bool] = []
    monkeypatch.setenv("HF_ENDPOINT", bad_endpoint)
    monkeypatch.setattr(
        "siftark.search.embeddings.download_embeddings",
        lambda *_a, **_kw: called.append(True),
    )
    rc = cli_app.main(["embeddings", "download", "--root", str(tmp_path)])
    assert rc == 1
    assert called == []
    err = capsys.readouterr().err
    assert "HF_ENDPOINT" in err


def test_validate_hf_endpoint_allows_public_and_blocks_private_dns(tmp_path: Path) -> None:
    cfg = LibraryConfig(tmp_path)
    orig = os.environ.get("HF_ENDPOINT")
    try:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.example.com"
        cli_app._validate_hf_endpoint(cfg, resolver=lambda _h: ["93.184.216.34"])
        with pytest.raises(NetworkForbidden):
            cli_app._validate_hf_endpoint(cfg, resolver=lambda _h: ["127.0.0.1"])
    finally:
        if orig is None:
            os.environ.pop("HF_ENDPOINT", None)
        else:
            os.environ["HF_ENDPOINT"] = orig


# ---------------------------------------------------------------------------
# 7. Export PEP 562 lazy import + topic_title redaction
# ---------------------------------------------------------------------------


def test_export_public_text_import_is_lazy_and_export_getattr_works() -> None:
    env = {
        **os.environ,
        "PYTHONPATH": f"{REPO_ROOT / 'src'}:{REPO_ROOT}",
    }
    pkg_code = (
        "import sys, siftark.export; "
        "assert 'siftark.export.bundle' not in sys.modules, 'bundle eagerly imported'; "
        "assert 'jsonschema' not in sys.modules, 'jsonschema eagerly imported'"
    )
    proc_pkg = subprocess.run(
        [sys.executable, "-c", pkg_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_pkg.returncode == 0, proc_pkg.stderr

    sub_code = (
        "import sys, siftark.export.public_text; "
        "assert 'siftark.export.bundle' not in sys.modules, 'bundle eagerly imported'; "
        "assert 'siftark.export.schema' not in sys.modules, 'schema eagerly imported'; "
        "assert 'siftark.export.markdown' not in sys.modules, 'markdown eagerly imported'; "
        "assert 'siftark.service.read_api' not in sys.modules, 'read_api eagerly imported'; "
        "from siftark.export import ExportScope, build_bundle, render_markdown; "
        "assert callable(build_bundle) and callable(render_markdown) and ExportScope is not None"
    )
    proc_sub = subprocess.run(
        [sys.executable, "-c", sub_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sub.returncode == 0, proc_sub.stderr

    import siftark.export as export_pkg

    with pytest.raises(AttributeError):
        _ = export_pkg.does_not_exist_attr  # type: ignore[attr-defined]


def test_export_bundle_redacts_topic_title_instead_of_aborting(tmp_path: Path) -> None:
    from siftark.export import ResolvedScope, build_bundle

    lib = tmp_path / "exp-lib"
    svc = ClipService(LibraryConfig(lib), embedder=None)
    md = tmp_path / "a.md"
    md.write_text("# Sample\n\nClean content body.\n", encoding="utf-8")
    res = svc.import_manual_file(md, "https://example.com/a")

    secret_token = "sk-1234567890abcdefghijklmnop"

    class _TopicScopeWithTitle:
        def resolve(self, _conn):
            return ResolvedScope(
                kind="topic",
                resource_ids=(res.resource_id,),
                topic_id="01TOPICTEST000000000000001",
                topic_title=f"Topic {secret_token} from /Users/alice/private/doc.md",
                description="共 1 个资源",
            )

    with svc.catalog_connection() as conn:
        bundle = build_bundle(
            conn,
            _TopicScopeWithTitle(),  # type: ignore[arg-type]
            library_root=lib,
            include_summary=False,
            now="2027-01-02T00:00:00.000Z",
        )
    assert bundle.scope.topic_title is not None
    assert secret_token not in bundle.scope.topic_title
    assert "/Users/alice" not in bundle.scope.topic_title
    assert secret_token not in json.dumps(bundle.to_dict(), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 8. OSS hygiene in cleaned source modules
# ---------------------------------------------------------------------------


def test_cleaned_source_files_have_no_private_browser_cli_leaks() -> None:
    forbidden_dash = "e" + "go-browser"
    forbidden_under = "e" + "go_browser"
    for rel in (
        "src/siftark/cli/app.py",
        "src/siftark/jobs/guidance.py",
        "src/siftark/service/actions.py",
        "src/siftark/service/local_files.py",
        "src/siftark/render/remote.py",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8").lower()
        assert forbidden_dash not in text, rel
        assert forbidden_under not in text, rel
