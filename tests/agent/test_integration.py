"""Worker coordination, cancellation, restart and safe failures (R05-T03)."""

from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from siftark.agent import store
from siftark.agent.integration import AgentManager
from siftark.agent.types import AgentError
from siftark.application.runner import JobRunner
from siftark.policy import require_permission
from siftark.service import ClipService, LibraryConfig


def make_manager(tmp_path, function):
    service = ClipService(LibraryConfig(library_root=tmp_path / "library"))
    runner = JobRunner()
    manager = AgentManager(service, runner, model=object(), run_function=function)
    return service, runner, manager


def submit(manager, **kwargs):
    return manager.submit(
        **(
            {
                "question": "解释这份收藏",
                "scope": {},
                "scope_label": "全部收藏",
                "web_research": False,
                "request_id": "request-0001",
            }
            | kwargs
        )
    )


def result():
    return SimpleNamespace(
        answer_md="这是整理后的回答。", sources=(), history_json="[]", tool_calls=1
    )


def test_queued_cancel_and_duplicate_do_not_execute(tmp_path):
    calls = []
    service, runner, manager = make_manager(tmp_path, lambda *a, **k: calls.append(1))
    record = submit(manager)
    assert submit(manager)["run_id"] == record["run_id"]
    assert runner.pending() == 1
    manager.cancel(record["run_id"])
    runner.start()
    assert runner.pause_and_drain(1)
    runner.stop()
    with service.catalog_connection() as conn:
        assert store.run(conn, record["run_id"])["state"] == "cancelled"
    assert not calls


def test_running_cancel_waits_for_inflight_and_backup_drain(tmp_path):
    started, release, completed = Event(), Event(), Event()

    def function(conn, **kwargs):
        started.set()
        release.wait(2)
        assert kwargs["cancel_event"].is_set()
        completed.set()
        return result()

    service, runner, manager = make_manager(tmp_path, function)
    runner.start()
    record = submit(manager)
    assert started.wait(1)
    assert not runner.pause_and_drain(0.01)
    manager.cancel(record["run_id"])
    release.set()
    assert completed.wait(1)
    assert runner.pause_and_drain(1)
    with service.catalog_connection() as conn:
        assert store.run(conn, record["run_id"])["state"] == "cancelled"
        assert len(store.payload(conn, record["session_id"])["messages"]) == 1
    runner.resume()
    runner.stop()


def test_failure_body_does_not_escape_and_dead_owner_never_retries(tmp_path):
    def function(*a, **k):
        raise RuntimeError("secret=SHOULD-NOT-LEAK /Users/private/.secrets/key")

    service, runner, manager = make_manager(tmp_path, function)
    record = submit(manager)
    manager._execute(record["run_id"], Event())
    with service.catalog_connection() as conn:
        data = store.payload(conn, record["session_id"])
        assert "SHOULD-NOT-LEAK" not in str(data) and ".secrets" not in str(data)
        other, _ = store.enqueue(
            conn,
            question="未完成的问题",
            scope={},
            scope_label="全部收藏",
            web_research=False,
            request_id="request-0002",
            owner="99999999:gone",
        )
    AgentManager(service, runner, model=object(), run_function=function)
    with service.catalog_connection() as conn:
        assert store.run(conn, other["run_id"])["state"] == "interrupted"
        assert store.run(conn, other["run_id"])["model_calls"] == 0
    assert runner.pending() == 1  # only the initial explicit request, not recovery


def test_hot_cloud_permission_changes_apply_without_restart(tmp_path):
    granted = []

    @require_permission("cloud_processing")
    def protected():
        granted.append(True)

    def function(conn, **kwargs):
        protected()
        return result()

    service, runner, manager = make_manager(tmp_path, function)
    # LLM settings replace policy, leaving the original service.engine intact.
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    first = submit(manager)
    manager._execute(first["run_id"], Event())
    assert granted == [True]
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=False),
    )
    second = submit(manager, request_id="request-0002")
    manager._execute(second["run_id"], Event())
    assert granted == [True]
    with service.catalog_connection() as conn:
        assert store.run(conn, first["run_id"])["state"] == "completed"
        assert store.run(conn, second["run_id"])["state"] == "failed"


@pytest.mark.parametrize(("category", "href", "retryable"), [
    ("context_limit", "/search?topic=my-topic", False),
    ("input_budget", "/resources", False),
    ("scope_unavailable", "/resources", False),
    ("cloud_processing_denied", "/settings", False),
    ("tool_budget", "/settings", True),
    ("upstream_error", "", True),
    ("secret=SHOULD-NOT-LEAK", "", True),
])
def test_terminal_failure_routes_to_action_and_hides_exception_body(
    tmp_path, category, href, retryable
):
    def function(*args, **kwargs):
        del args, kwargs
        raise AgentError(
            category, "secret=SHOULD-NOT-LEAK /Users/private/.secrets/key", tool_calls=3
        )

    service, runner, manager = make_manager(tmp_path, function)
    record = submit(manager, scope={"topic": "my-topic"})
    manager._execute(record["run_id"], Event())
    with service.catalog_connection() as conn:
        saved = store.run(conn, record["run_id"])
        data = store.payload(conn, record["session_id"])
    assert saved["tool_calls"] == 3 and saved["detail"]
    assert data["active_run"]["href"] == href
    assert data["active_run"]["retryable"] is retryable
    assert "SHOULD-NOT-LEAK" not in str(data) + str(saved)
    assert ".secrets" not in str(data) + str(saved)
    runner.stop()


def test_running_config_is_frozen_and_persistent_request_count_can_exceed_eight(tmp_path):
    from siftark.policy.engine import LlmConfig
    from siftark.policy.llm_options import LlmOptions

    policies = []

    def function(conn, **kwargs):
        policies.append(kwargs["policy"])
        service.policy = replace(service.policy, llm=replace(
            service.policy.llm, options=LlmOptions(max_model_calls=2),
        ))
        for _ in range(kwargs["policy"].llm.options.max_model_calls):
            kwargs["cost_recorder"](1)
        return result()

    service, runner, manager = make_manager(tmp_path, function)
    service.policy = replace(service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
        llm=LlmConfig("deepseek", "https://api.deepseek.com/v1", "deepseek-flash", "unused",
                      options=LlmOptions(max_model_calls=12)),
    )
    first = submit(manager)
    manager._execute(first["run_id"], Event())
    second = submit(manager, request_id="request-0002")
    manager._execute(second["run_id"], Event())
    with service.catalog_connection() as conn:
        assert store.run(conn, first["run_id"])["model_calls"] == 12
        assert store.run(conn, second["run_id"])["model_calls"] == 2
        assert store.run(conn, first["run_id"])["state"] == "completed"
    assert [p.llm.options.max_model_calls for p in policies] == [12, 2]
    runner.stop()


def test_high_configured_tool_counts_are_kept_on_failure(tmp_path):
    def function(*args, **kwargs):
        raise AgentError("tool_budget", "private upstream body", tool_calls=40)

    service, runner, manager = make_manager(tmp_path, function)
    record = submit(manager)
    manager._execute(record["run_id"], Event())
    with service.catalog_connection() as conn:
        saved = store.run(conn, record["run_id"])
    assert saved["tool_calls"] == 40
    assert saved["error_category"] == "tool_budget"
    assert "private upstream body" not in str(saved)
    runner.stop()
