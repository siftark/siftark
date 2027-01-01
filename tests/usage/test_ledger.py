"""Real provider HTTP bridges with fake transport; no cloud calls or secrets."""

import json
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from threading import Thread

import httpx
import pytest

from siftark.catalog import connect, migrate
from siftark.policy import PermissionDenied, PermissionSnapshot, Policy, permission_scope
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.summarize.llm import DeepSeekLlmProvider, LlmError
from siftark.usage.ledger import UsageRecorder, provider_identity, usage_fields

GRANTED = PermissionSnapshot(asr=False, vision=False, cloud_processing=True)
DENIED = PermissionSnapshot(asr=False, vision=False, cloud_processing=False)


def _cloud_policy(tmp_path):
    key = tmp_path / "secrets/deepseek_api_key"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("FAKE-KEY-MUST-NOT-LEAK")
    doc = deepcopy(DEFAULT_POLICY_DICT)
    doc["permissions_default"]["cloud_processing"] = True
    doc["llm"] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-flash",
        "key_ref": str(key),
    }
    return Policy.from_dict(doc), key


def _provider(policy, key, transport):
    return DeepSeekLlmProvider(
        policy, transport=transport, secrets_dir=key.parent, resolver=lambda host: ["8.8.8.8"]
    )


def rows(ledger):
    with ledger[1]() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM llm_requests")]


def test_upgrade_preserves_v6_rows_and_failed_migration_rolls_back(tmp_path, monkeypatch):
    from siftark.catalog import schema
    from siftark.catalog.migrations_v7 import apply_v7

    conn = connect(tmp_path / "catalog.sqlite")
    migrate(conn, target=6)
    conn.execute(
        "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
        "VALUES('r','web','url','article','原文')"
    )
    conn.commit()
    before = list(conn.execute("SELECT * FROM resources"))

    def broken(c):
        apply_v7(c)
        raise RuntimeError("rollback")

    with monkeypatch.context() as scoped:
        scoped.setitem(schema.MIGRATIONS, 7, broken)
        with pytest.raises(RuntimeError):
            migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='llm_requests'").fetchone()
    migrate(conn, target=7)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert list(conn.execute("SELECT * FROM resources")) == before
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()


@pytest.mark.parametrize("method", ["agent", "complete"])
def test_one_actual_post_records_whitelist_only(tmp_path, ledger, method):
    policy, key = _cloud_policy(tmp_path)
    seen = []
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "prompt_cache_hit_tokens": 80,
        "prompt_cache_miss_tokens": 20,
        "completion_tokens_details": {"reasoning_tokens": 5, "text": "PRIVATE-USAGE"},
        "credential": "PRIVATE-USAGE",
    }

    def handler(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "model": "PRIVATE-RESPONSE-MODEL",
                "usage": usage,
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "PRIVATE-ANSWER",
                            "reasoning_content": "PRIVATE-REASONING",
                        },
                    }
                ],
            },
        )

    provider = _provider(policy, key, httpx.MockTransport(handler))
    provider.usage_recorder = ledger[2]
    with permission_scope(GRANTED):
        if method == "agent":
            provider.agent_complete([{"role": "user", "content": "PRIVATE-QUESTION"}], tools=[])
        else:
            assert provider.complete("PRIVATE-SYSTEM", "PRIVATE-QUESTION") == "PRIVATE-ANSWER"
    stored = rows(ledger)
    assert len(seen) == len(stored) == 1
    row = stored[0]
    assert row["input_tokens"] == 100 and row["output_tokens"] == 20
    assert row["cache_read_tokens"] == 80 and row["cache_miss_tokens"] == 20
    assert row["reasoning_tokens"] == 5 and row["state"] == "success"
    assert row["provider"] == "api.deepseek.com" and row["model"] == policy.llm.model
    assert row["run_id"] == "run" and row["duration_ms"] >= 0
    raw = ledger[0].read_bytes()
    for private in ("PRIVATE-", key.read_text().strip()):
        assert private.encode() not in raw


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "key_invalid"),
        (404, "model_unavailable"),
        (429, "upstream_error"),
        (500, "upstream_error"),
    ],
)
def test_paid_failure_not_zero_or_body_leak(tmp_path, ledger, status, expected):
    policy, key = _cloud_policy(tmp_path)
    provider = _provider(
        policy, key, httpx.MockTransport(lambda req: httpx.Response(status, text="PRIVATE-ERROR"))
    )
    provider.usage_recorder = ledger[2]
    with permission_scope(GRANTED), pytest.raises(LlmError):
        provider.agent_complete([], tools=[])
    row = rows(ledger)[0]
    assert row["state"] == "failed" and row["error_category"] == expected
    assert row["http_status"] == status and row["input_tokens"] is None
    assert b"PRIVATE-ERROR" not in ledger[0].read_bytes()


@pytest.mark.parametrize("kind", ["timeout", "decode", "length"])
def test_timeout_and_partial_usage(tmp_path, ledger, kind):
    policy, key = _cloud_policy(tmp_path)

    def handler(req):
        if kind == "timeout":
            raise httpx.ReadTimeout("PRIVATE-TIMEOUT", request=req)
        if kind == "decode":
            return httpx.Response(200, text="PRIVATE-NOT-JSON")
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 0, "completion_tokens": 12},
                "choices": [{"finish_reason": "length", "message": {"content": "PRIVATE-PARTIAL"}}],
            },
        )

    provider = _provider(policy, key, httpx.MockTransport(handler))
    provider.usage_recorder = ledger[2]
    with permission_scope(GRANTED):
        if kind == "length":
            provider.agent_complete([], tools=[])
        else:
            with pytest.raises(LlmError):
                provider.agent_complete([], tools=[])
    row = rows(ledger)[0]
    assert row["state"] == ("partial" if kind == "length" else "failed")
    assert row["output_tokens"] == (12 if kind == "length" else None)
    assert b"PRIVATE-" not in ledger[0].read_bytes()


def test_permission_preflight_and_rejected_cost_callback_do_not_create_attempt(tmp_path, ledger):
    policy, key = _cloud_policy(tmp_path)
    calls = []
    provider = _provider(policy, key, httpx.MockTransport(lambda req: calls.append(req)))
    provider.usage_recorder = ledger[2]
    with permission_scope(DENIED), pytest.raises(PermissionDenied):
        provider.agent_complete([], tools=[])
    with permission_scope(GRANTED), pytest.raises(LlmError):
        provider.agent_complete([], tools=[], max_tokens=10**12)

    def reject():
        raise RuntimeError("stop")

    with permission_scope(GRANTED), pytest.raises(RuntimeError):
        provider.agent_complete([], tools=[], on_request=reject)
    assert not calls and not rows(ledger)


def test_pending_and_duplicate_finish_with_fresh_worker_connections(ledger):
    attempt = ledger[2].begin("https://user:PRIVATE@api.deepseek.com/path?PRIVATE#PRIVATE", "flash")
    assert rows(ledger)[0]["state"] == "pending"
    thread = Thread(
        target=lambda: attempt.finish(
            state="success",
            status=200,
            doc={"usage": {"prompt_tokens": 12, "completion_tokens": 3}},
        )
    )
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    attempt.finish(state="failed")
    assert len(rows(ledger)) == 1 and rows(ledger)[0]["state"] == "success"
    assert b"PRIVATE" not in ledger[0].read_bytes()


def test_telemetry_failure_never_repeats_or_blocks_post(tmp_path, ledger, caplog):
    policy, key = _cloud_policy(tmp_path)
    count = []

    @contextmanager
    def broken():
        raise sqlite3.OperationalError("PRIVATE-ERROR")
        yield

    provider = _provider(
        policy,
        key,
        httpx.MockTransport(
            lambda req: (
                count.append(1)
                or httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
            )
        ),
    )
    provider.usage_recorder = UsageRecorder(broken, purpose="summary")
    with permission_scope(GRANTED):
        assert provider.complete("x", "x") == "ok"
    assert count == [1] and not rows(ledger)
    assert "PRIVATE-ERROR" not in caplog.text


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": True, "completion_tokens": -1},
        {"prompt_tokens": "100", "completion_tokens": 10**13},
        {"prompt_tokens": 10, "completion_tokens": 20, "prompt_cache_hit_tokens": 11},
        {"prompt_tokens": 10, "prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 9},
    ],
)
def test_invalid_or_conflicting_cache_usage_is_not_fabricated(usage):
    fields = usage_fields({"usage": usage})
    assert fields["cache_read_tokens"] is fields["cache_miss_tokens"] is None
    assert json.dumps(fields).find("true") == -1


def test_openai_nested_usage_and_reasoning_not_double_counted():
    fields = usage_fields(
        {
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 7,
                "prompt_tokens_details": {"cached_tokens": 2},
                "completion_tokens_details": {"reasoning_tokens": 8},
            }
        }
    )
    assert fields == {
        "input_tokens": 12,
        "output_tokens": 7,
        "cache_read_tokens": 2,
        "cache_miss_tokens": 10,
        "reasoning_tokens": None,
    }


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://secret:password@api.deepseek.com/v1?token=PRIVATE", "api.deepseek.com"),
        ("http://[::1]:1234/v1", "[::1]:1234"),
        ("https://example.com:443/path", "example.com"),
        ("https://example.com:invalid/path", "unknown"),
    ],
)
def test_endpoint_metadata_omits_path_and_credentials(url, expected):
    assert provider_identity(url) == expected
