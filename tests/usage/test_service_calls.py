"""Production service/worker wiring with actual HTTP calls to MockTransport."""

from threading import Event
from types import SimpleNamespace

import httpx
from tests.usage.test_ledger import GRANTED, _cloud_policy, _provider

from siftark.agent.integration import AgentManager
from siftark.application.runner import JobRunner
from siftark.policy import permission_scope
from siftark.service import ClipService, LibraryConfig
from siftark.usage.report import report


def setup(tmp_path):
    policy, key = _cloud_policy(tmp_path)
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
                "choices": [
                    {"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    service = ClipService(LibraryConfig(library_root=tmp_path / "library"), transport=transport)
    service.policy = policy
    return service, _provider(policy, key, transport), seen


def test_agent_manager_durable_counter_and_per_request_ledger_not_double_counted(
    tmp_path, monkeypatch
):
    service, provider, seen = setup(tmp_path)
    monkeypatch.setattr(
        "siftark.agent.integration.DeepSeekLlmProvider", lambda *a, **k: provider
    )

    def function(conn, **kwargs):
        kwargs["provider"].agent_complete(
            [], tools=[], on_request=lambda: kwargs["cost_recorder"](1)
        )
        return SimpleNamespace(answer_md="回答。", sources=(), history_json="[]", tool_calls=0)

    runner = JobRunner()
    manager = AgentManager(service, runner, run_function=function)
    row = manager.submit(
        question="问题", scope={}, scope_label="全部", web_research=False, request_id="r"
    )
    result = manager._execute(row["run_id"], Event())
    assert result["state"] == "completed" and len(seen) == 1
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT model_calls FROM agent_runs").fetchone()[0] == 1
        assert conn.execute("SELECT run_id FROM llm_requests").fetchone()[0] == row["run_id"]
        assert report(conn)["summary"]["requests"] == 1
        assert report(conn)["summary"]["legacy_requests"] == 0


def seed_job(service):
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id,platform,native_id,content_type) "
            "VALUES('r','web','url','article')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id,resource_id,submitted_url,captured_at,"
            "access_state,coverage_mode,dir) "
            "VALUES('c','r','url','now','public','full_text','fake')"
        )
        conn.execute(
            "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions,cost_calls) "
            "VALUES('j','r','c','summarize','completed','{}',0)"
        )
        conn.commit()


def test_summarize_service_correlates_actual_posts_with_same_cost_job(tmp_path, monkeypatch):
    service, provider, seen = setup(tmp_path)
    seed_job(service)

    def pipeline(conn, **kwargs):
        kwargs["provider"].agent_complete(
            [], tools=[], on_request=lambda: kwargs["cost_recorder"](1)
        )
        return object()

    monkeypatch.setattr("siftark.service.orchestrator.summarize_resource", pipeline)
    monkeypatch.setattr(
        "siftark.service.orchestrator.summarize_next_action", lambda outcome: None
    )
    service.summarize("r", provider=provider)
    with service.catalog_connection() as conn:
        assert conn.execute("SELECT job_id FROM llm_requests").fetchone()[0] == "j"
        assert conn.execute("SELECT cost_calls FROM jobs").fetchone()[0] == 1
        assert report(conn)["summary"]["requests"] == 1
    assert len(seen) == 1


def test_regeneration_and_legacy_ask_bind_distinct_usage_contexts(tmp_path, monkeypatch):
    service, provider, seen = setup(tmp_path)
    seed_job(service)
    monkeypatch.setattr(
        "siftark.service.orchestrator.default_llm_provider", lambda *a, **k: provider
    )

    def regen(conn, **kwargs):
        conn.execute("UPDATE jobs SET cost_calls=cost_calls+1 WHERE job_id='j'")
        conn.commit()
        kwargs["provider"].agent_complete([], tools=[])
        return object()

    def ask(conn, question, **kwargs):
        kwargs["llm"].complete("system", "question")
        return object()

    monkeypatch.setattr("siftark.service.orchestrator.actions_regenerate", regen)
    monkeypatch.setattr("siftark.service.orchestrator.ask_library", ask)
    service.regenerate_summary("c")
    with permission_scope(GRANTED):
        service.ask("question", llm=provider)
    assert len(seen) == 2
    with service.catalog_connection() as conn:
        rows = conn.execute(
            "SELECT purpose,job_id,run_id FROM llm_requests ORDER BY started_at,request_id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("summary", "j", None), ("qa", None, None)]
        assert report(conn)["summary"]["requests"] == 2
