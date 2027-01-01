"""Regression tests for VER-SYS-02, AI-BUG-08/20/22, CORE-BUG-30, CMCP-BUG-16, OVL-BUG-15."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from siftark.agent.routing import revision
from siftark.application.capabilities import _vault_availability
from siftark.application.capabilities.actions import (
    cancel_action,
    reject_action,
)
from siftark.application.capabilities.context import InteractionContext
from siftark.application.capabilities.resources import documents_read, search_library
from siftark.application.connections import (
    delete_model,
    delete_provider,
    load_search_settings,
    save_model,
    save_model_price,
    save_provider,
    save_search_settings,
)
from siftark.application.experience import ai_wait_reason
from siftark.application.settings import model_status
from siftark.application.transcription_settings import save_asr_endpoint
from siftark.policy.chat import ModelSpec
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, LibraryConfig


def _make_service(tmp_path: Path, monkeypatch, *, mutate=None) -> ClipService:
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("SIFTARK_SECRETS_DIR", str(secrets_dir))
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    if mutate:
        mutate(data)
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir(exist_ok=True)
    policy_path = policy_dir / "policy.json"
    policy_path.write_text(json.dumps(data))
    return ClipService(LibraryConfig(library_root=tmp_path))


def test_ai_wait_reason_and_model_status_accept_env_key_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-test-key")

    def mutate(data):
        data["permissions_default"]["cloud_processing"] = True
        data["llm"] = {
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4o-mini",
            "key_ref": "env:OPENAI_API_KEY",
        }

    svc = _make_service(tmp_path, monkeypatch, mutate=mutate)
    assert ai_wait_reason(svc) is None
    assert model_status(svc)["has_key"] is True


def test_https_loopback_save_provider_and_delete_crud(tmp_path, monkeypatch):
    svc = _make_service(tmp_path, monkeypatch)
    res = save_provider(
        svc, revision(svc.policy), "", "Local TLS", "https://127.0.0.1:8443/v1",
        SecretStr(""), True, False, allow_local_http=True,
    )
    pid = res["provider"]
    save_model(
        svc, revision(svc.policy), pid, "",
        ModelSpec(name="LocalM", model="qwen-local", context=8192, output=1024),
    )
    mid = svc.policy.chat.providers[0].models[0].id
    assert svc.policy.chat.default == mid

    deleted_m = delete_model(svc, revision(svc.policy), pid, mid)
    assert deleted_m["deleted"] == mid and deleted_m["default"] == ""
    assert svc.policy.chat.providers[0].models == []

    deleted_p = delete_provider(svc, revision(svc.policy), pid)
    assert deleted_p["deleted"] == pid
    assert svc.policy.chat.providers == []


def test_search_and_asr_settings_and_price_wrapper(tmp_path, monkeypatch):
    svc = _make_service(tmp_path, monkeypatch)
    saved_search = save_search_settings(
        svc, provider="tavily", api_key=SecretStr("tvly-secret-12345")
    )
    assert saved_search["provider"] == "tavily"
    assert saved_search["has_key"] is True
    assert "tvly-secret-12345" not in json.dumps(saved_search)
    assert "tvly-secret-12345" not in json.dumps(load_search_settings(svc))

    asr_res = save_asr_endpoint(
        svc, endpoint="http://127.0.0.1:9001/v1", api_key=SecretStr("asr-secret-xyz")
    )
    assert asr_res["endpoint"] == "http://127.0.0.1:9001/v1"
    assert "asr-secret-xyz" not in json.dumps(asr_res)

    price_res = save_model_price(
        svc,
        provider="api.openai.com",
        model="gpt-4o-mini",
        currency="USD",
        input_per_million="0.15",
        output_per_million="0.6",
        cache_per_million="0.075",
    )
    assert price_res["ok"] is True


def test_action_cancel_caller_guard_and_reject_expired(tmp_path, monkeypatch):
    svc = _make_service(tmp_path, monkeypatch)
    with svc.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, content_type) "
            "VALUES('r1','web','n1','video')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES('c1','r1','https://example.com/1','2026-01-01T00:00:00Z','public','web','1',"
            "'metadata_only',0,'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO action_requests(action_id, action_kind, resource_id, capture_id, "
            "caller, state, expires_at) VALUES('a1','video.transcription.request','r1','c1',"
            "'mcp','pending_confirmation','2020-01-01T00:00:00Z')"
        )
        conn.commit()

    with pytest.raises(PermissionError):
        cancel_action(svc, InteractionContext(caller="mcp"), action_id="a1")

    with pytest.raises(ValueError, match="expired"):
        reject_action(svc, InteractionContext(caller="desktop_human"), action_id="a1")
    with svc.catalog_connection() as conn:
        row = conn.execute("SELECT state FROM action_requests WHERE action_id='a1'").fetchone()
        assert row["state"] == "expired"


def test_resources_reject_invalid_limit(tmp_path, monkeypatch):
    svc = _make_service(tmp_path, monkeypatch)
    with svc.catalog_connection() as conn:
        for bad in (0, -5, 51):
            with pytest.raises(ValueError):
                search_library(conn, "hello", limit=bad)
        for bad in (0, -1, 101):
            with pytest.raises(ValueError):
                documents_read(conn, tmp_path, resource_id="r1", limit=bad)


def test_vault_availability_checks_is_configured(monkeypatch):
    class FakeVault:
        def __init__(self, configured: bool):
            self._configured = configured

        def is_configured(self) -> bool:
            return self._configured

    monkeypatch.setattr("siftark.plugins.get_vault_provider", lambda: FakeVault(False))
    assert _vault_availability(None)["status"] == "unconfigured"
    monkeypatch.setattr("siftark.plugins.get_vault_provider", lambda: FakeVault(True))
    assert _vault_availability(None)["status"] == "available"
