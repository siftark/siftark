"""Regression coverage for independent review findings and backup durability."""

import time
from threading import Event, Thread

import httpx
import pytest
from tests.usage.test_ledger import GRANTED, _cloud_policy, _provider, rows

from siftark.policy import permission_scope
from siftark.service import ClipService, LibraryConfig
from siftark.service.backup import WriteCoordinator, create_backup, restore_backup
from siftark.summarize.llm import LlmError, OmlxLlmProvider
from siftark.summarize.pipeline import _CountingProvider
from siftark.usage.report import report, save_price


@pytest.mark.parametrize("cross_thread", [False, True])
def test_existing_usage_drains_but_new_work_waits_for_backup(tmp_path, cross_thread):
    service = ClipService(LibraryConfig(library_root=tmp_path / "library"))
    ready, finish, drained, close_window, new_entered = (Event() for _ in range(5))
    failures = []

    def request():
        try:
            with service.catalog_connection():
                provider = object.__new__(OmlxLlmProvider)
                service.bind_llm_usage(provider, purpose="summary")
                attempt = provider.usage_recorder.begin("http://localhost:8000/v1", "local-model")
                ready.set()
                assert finish.wait(2)

                def complete():
                    attempt.finish(
                        state="success",
                        status=200,
                        doc={"usage": {"prompt_tokens": 10, "completion_tokens": 3}},
                    )

                if cross_thread:
                    child = Thread(target=complete)
                    child.start()
                    child.join(1)
                    assert not child.is_alive()
                else:
                    complete()
        except BaseException as exc:
            failures.append(type(exc).__name__)

    def backup():
        try:
            service.begin_backup_window(drain_timeout=1)
            drained.set()
            assert close_window.wait(2)
            service.end_backup_window()
        except BaseException as exc:
            failures.append(type(exc).__name__)

    worker = Thread(target=request)
    worker.start()
    assert ready.wait(1)
    snapshot = Thread(target=backup)
    snapshot.start()
    deadline = time.monotonic() + 1
    while not service._write_coord._window_open and time.monotonic() < deadline:
        time.sleep(0.001)
    assert service._write_coord._window_open
    finish.set()
    assert drained.wait(1)

    def new_work():
        with service.catalog_connection():
            new_entered.set()

    newcomer = Thread(target=new_work)
    newcomer.start()
    assert not new_entered.wait(0.03)
    close_window.set()
    worker.join(2)
    snapshot.join(2)
    newcomer.join(2)
    assert new_entered.is_set() and not failures
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT state FROM llm_requests").fetchone()[0] == "success"
    assert service._write_coord.in_flight == 0


def test_expired_or_foreign_lease_cannot_admit_work():
    guard = WriteCoordinator()
    with guard.session_guard() as lease, guard.session_guard():
        assert guard.in_flight == 2
    with pytest.raises(RuntimeError), guard.session_guard(lease=lease):
        pass
    other = WriteCoordinator()
    with (
        other.session_guard() as foreign,
        pytest.raises(RuntimeError),
        guard.session_guard(lease=foreign),
    ):
        pass
    assert guard.in_flight == other.in_flight == 0


@pytest.mark.parametrize("doc", [{}, {"choices": []}, {"choices": [{"message": {}}]}])
def test_decode_failure_cannot_be_success_even_http_200(tmp_path, ledger, doc):
    policy, key = _cloud_policy(tmp_path)
    provider = _provider(
        policy, key, httpx.MockTransport(lambda req: httpx.Response(200, json=doc))
    )
    provider.usage_recorder = ledger[2]
    with permission_scope(GRANTED), pytest.raises(LlmError):
        provider.complete("x", "x")
    row = rows(ledger)[0]
    assert (
        row["state"] == "failed"
        and row["error_category"] == "decode_error"
        and row["http_status"] == 200
    )


@pytest.mark.parametrize(
    ("message", "reason", "expected"),
    [
        (
            {"tool_calls": [{"id": "call", "function": {"name": "read", "arguments": "{}"}}]},
            "tool_calls",
            "success",
        ),
        ({"content": "text"}, "aborted", "failed"),
        ({"content": "text"}, "insufficient_system_resource", "failed"),
        ({"content": "text"}, "content_filter", "failed"),
        ({}, "stop", "failed"),
    ],
)
def test_agent_protocol_shapes_preserve_usage_and_interface_outcome(
    tmp_path, ledger, message, reason, expected
):
    policy, key = _cloud_policy(tmp_path)
    doc = {
        "usage": {"prompt_tokens": 10, "completion_tokens": 4},
        "choices": [{"message": message, "finish_reason": reason}],
    }
    provider = _provider(
        policy, key, httpx.MockTransport(lambda req: httpx.Response(200, json=doc))
    )
    provider.usage_recorder = ledger[2]
    with permission_scope(GRANTED):
        assert provider.agent_complete([], tools=[]) == doc  # SDK behavior unchanged
    row = rows(ledger)[0]
    assert row["state"] == expected and row["output_tokens"] == 4


def test_real_local_preflight_is_zero_calls_and_timeout_is_one(tmp_path):
    from copy import deepcopy

    from siftark.policy import Policy
    from siftark.policy.default import DEFAULT_POLICY_DICT

    doc = deepcopy(DEFAULT_POLICY_DICT)
    doc["asr"]["key_ref"] = str(tmp_path / "missing-key")
    provider = OmlxLlmProvider(Policy.from_dict(doc), model_id="local-model")
    counting = _CountingProvider(provider)
    with pytest.raises(LlmError):
        counting.complete("x", "x")
    assert counting.count == provider.http_requests == 0
    secret = tmp_path / "missing-key"
    secret.write_text("FAKE-KEY")
    provider = OmlxLlmProvider(
        Policy.from_dict(doc),
        model_id="local-model",
        secrets_dir=tmp_path,
        transport=httpx.MockTransport(
            lambda req: (_ for _ in ()).throw(httpx.ReadTimeout("timeout", request=req))
        ),
    )
    counting = _CountingProvider(provider)
    with pytest.raises(LlmError):
        counting.complete("x", "x")
    assert counting.count == provider.http_requests == 1


def test_llm_accounting_and_prices_survive_real_backup_restore(tmp_path):
    service = ClipService(LibraryConfig(library_root=tmp_path / "source"))
    with service.catalog_connection():
        provider = object.__new__(OmlxLlmProvider)
        service.bind_llm_usage(provider, purpose="qa")
        attempt = provider.usage_recorder.begin("https://api.deepseek.com/v1", "deepseek-flash")
        attempt.finish(
            state="success",
            status=200,
            doc={"usage": {"prompt_tokens": 100, "completion_tokens": 20}},
        )
    with service.catalog_connection() as conn:
        save_price(
            conn,
            provider="api.deepseek.com",
            model="deepseek-flash",
            currency="USD",
            input_per_million="1",
            output_per_million="2",
            cache_per_million=None,
        )
        original = report(conn)
    backup = create_backup(service, tmp_path / "backup")
    assert backup.ok
    check = restore_backup(tmp_path / "backup", tmp_path / "restored")
    from siftark.catalog import MIGRATIONS, connect

    assert check.ok and check.user_version == max(MIGRATIONS)

    conn = connect(tmp_path / "restored/catalog.sqlite")
    restored = report(conn)
    assert restored["summary"] == original["summary"] and restored["prices"] == original["prices"]
    conn.close()
