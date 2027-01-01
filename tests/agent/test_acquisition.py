"""Bounded acquisition tools, independent of any real model or website."""

import asyncio
import copy
import json
import socket
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from tests.summarize.smlib import seed_article_resource

from siftark.agent.acquisition import AcquisitionTools, acquire_with_agent
from siftark.service.orchestrator import CaptureUrlResult


def setup_case(tmp_path):
    seeded = seed_article_resource(tmp_path)
    job_id = "acquisition-job"
    seeded.conn.execute(
        "INSERT INTO jobs(job_id,resource_id,capture_id,kind,state,permissions) "
        "VALUES(?,?,?,'capture','completed','{}')",
        (job_id, seeded.resource_id, seeded.capture_id),
    )
    seeded.conn.commit()
    counts = {"fetch": 0}

    def fetch():
        counts["fetch"] += 1
        return CaptureUrlResult(job_id, seeded.resource_id, "completed", "已保存", False)

    service = SimpleNamespace(
        policy=seeded.policy,
        cfg=SimpleNamespace(library_root=seeded.library_root),
        bind_llm_usage=lambda *a, **k: None,
    )
    return seeded, service, counts, fetch, job_id


def test_tool_binding_fetch_once_and_no_approval_surface(tmp_path):
    seeded, service, counts, fetch, job = setup_case(tmp_path)
    tools = AcquisitionTools(service, seeded.conn, fetch, seeded.resource_id, job)
    first = asyncio.run(tools.fetch_content())
    second = asyncio.run(tools.fetch_content())
    assert first == second and counts["fetch"] == 1
    assert first["ready"]
    assert not hasattr(tools, "approve") and not hasattr(tools, "run_shell")


def test_agent_calls_actual_fetch_then_uses_verified_result(tmp_path):
    seeded, service, counts, fetch, job = setup_case(tmp_path)
    calls = []

    def response(messages, info):
        calls.append(info)
        if len(calls) == 1:
            return ModelResponse(parts=[ToolCallPart("fetch_content", {})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"status": "ready"})])

    result = acquire_with_agent(
        service,
        seeded.conn,
        fetch,
        resource_id=seeded.resource_id,
        job_id=job,
        platform="web",
        provider=None,
        model=FunctionModel(response),
    )
    assert len(calls) == 2 and counts["fetch"] == 1 and result.state == "completed"
    assert {tool.name for tool in calls[0].function_tools} == {
        "fetch_content",
        "inspect_content",
        "repair_saved_body",
    }


def test_runaway_inspection_stops_and_only_one_fetch_occurs(tmp_path):
    seeded, service, counts, fetch, job = setup_case(tmp_path)
    calls = []

    def response(messages, info):
        calls.append(1)
        return ModelResponse(parts=[ToolCallPart("inspect_content", {})])

    result = acquire_with_agent(
        service,
        seeded.conn,
        fetch,
        resource_id=seeded.resource_id,
        job_id=job,
        platform="web",
        provider=None,
        model=FunctionModel(response),
    )
    assert len(calls) <= 3 and counts["fetch"] == 1
    assert "未完成检查" in result.next_action


def test_cancelled_bound_job_never_fetches_or_calls_model(tmp_path):
    from siftark.agent.acquisition import AcquisitionStopped

    seeded, service, counts, fetch, job = setup_case(tmp_path)
    seeded.conn.execute("UPDATE jobs SET state='cancelled' WHERE job_id=?", (job,))
    seeded.conn.commit()
    with pytest.raises(AcquisitionStopped):
        acquire_with_agent(
            service,
            seeded.conn,
            fetch,
            resource_id=seeded.resource_id,
            job_id=job,
            platform="web",
            provider=None,
            model=FunctionModel(lambda *args: pytest.fail("cancelled model called")),
        )
    assert counts["fetch"] == 0
    assert (
        seeded.conn.execute("SELECT cost_calls FROM jobs WHERE job_id=?", (job,)).fetchone()[0] == 0
    )


def test_fetch_exception_is_not_replayed(tmp_path):
    seeded, service, counts, _fetch, job = setup_case(tmp_path)

    def broken():
        counts["fetch"] += 1
        raise OSError("offline fetch failed")

    with pytest.raises(RuntimeError, match="未重复执行"):
        acquire_with_agent(
            service,
            seeded.conn,
            broken,
            resource_id=seeded.resource_id,
            job_id=job,
            platform="web",
            provider=None,
            model=FunctionModel(
                lambda *args: ModelResponse(parts=[ToolCallPart("fetch_content", {})])
            ),
        )
    assert counts["fetch"] == 1


def test_dead_process_recovery_registers_stages_once_without_model_or_fetch(tmp_path):
    from siftark.agent.acquisition import recover_acquisition_checks

    seeded, service, counts, _fetch, job = setup_case(tmp_path)
    seeded.conn.execute(
        "UPDATE jobs SET idempotency_key=? WHERE job_id=?",
        (f"acquisition-pending:{socket.gethostname()}:99999999:{job}", job),
    )
    seeded.conn.commit()
    assert recover_acquisition_checks(service, seeded.conn) == 1
    kinds = {r[0] for r in seeded.conn.execute("SELECT kind FROM jobs WHERE kind!='capture'")}
    assert {"summarize", "index"}.issubset(kinds)
    assert recover_acquisition_checks(service, seeded.conn) == 0
    assert counts["fetch"] == 0


def test_model_partial_blocks_automatic_summary_even_when_local_coverage_is_ok(tmp_path):
    seeded, service, counts, fetch, job = setup_case(tmp_path)
    result = acquire_with_agent(
        service,
        seeded.conn,
        fetch,
        resource_id=seeded.resource_id,
        job_id=job,
        platform="web",
        provider=None,
        model=FunctionModel(
            lambda messages, info: ModelResponse(
                parts=[ToolCallPart(info.output_tools[0].name, {"status": "partial"})]
            )
        ),
    )
    assert counts["fetch"] == 1 and result.acquisition_ready is False
    assert (
        seeded.conn.execute("SELECT count(*) FROM jobs WHERE kind='summarize'").fetchone()[0] == 0
    )
    assert seeded.conn.execute("SELECT coverage_complete FROM captures").fetchone()[0] == 0


def test_authorized_http_bridge_calls_tools_and_counts_each_actual_request(tmp_path):
    from tests.agent.test_model import provider as make_provider

    from siftark.policy import Policy
    from siftark.policy.default import DEFAULT_POLICY_DICT

    seeded, service, counts, fetch, job = setup_case(tmp_path)
    policy = copy.deepcopy(DEFAULT_POLICY_DICT)
    policy["permissions_default"]["cloud_processing"] = True
    service.policy = Policy.from_dict(policy)
    service._check_agent_cloud_permission = lambda provider=None: None
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "secret-never-in-tool-context" not in request.content.decode()
        tool = "fetch_content" if len(requests) == 1 else "final_result"
        args = {} if len(requests) == 1 else {"status": "ready"}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": str(len(requests)),
                                    "type": "function",
                                    "function": {"name": tool, "arguments": json.dumps(args)},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 15, "completion_tokens": 10},
            },
        )

    result = acquire_with_agent(
        service,
        seeded.conn,
        fetch,
        resource_id=seeded.resource_id,
        job_id=job,
        platform="web",
        provider=make_provider(tmp_path, handler),
    )
    assert result.acquisition_ready and len(requests) == 2 and counts["fetch"] == 1
    row = seeded.conn.execute(
        "SELECT cost_calls,cost_budget FROM jobs WHERE job_id=?", (job,)
    ).fetchone()
    assert tuple(row) == (2, 3)
    assert "opening" in requests[-1]["messages"][-1]["content"]


def test_partial_verdict_survives_atomic_queue_failure_and_local_recovery(tmp_path, monkeypatch):
    from siftark.agent.acquisition import recover_acquisition_checks

    seeded, service, counts, fetch, job = setup_case(tmp_path)
    model = FunctionModel(
        lambda messages, info: ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, {"status": "partial"})]
        )
    )

    def fail_queue(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic queue failure")

    with monkeypatch.context() as patch:
        patch.setattr("siftark.service.stages.register_stage_jobs", fail_queue)
        with pytest.raises(sqlite3.OperationalError):
            acquire_with_agent(
                service,
                seeded.conn,
                fetch,
                resource_id=seeded.resource_id,
                job_id=job,
                platform="web",
                provider=None,
                model=model,
            )
    assert counts["fetch"] == 1
    assert recover_acquisition_checks(service, seeded.conn) == 1
    assert (
        seeded.conn.execute("SELECT count(*) FROM jobs WHERE kind='summarize'").fetchone()[0] == 0
    )
    assert seeded.conn.execute("SELECT coverage_complete FROM captures").fetchone()[0] == 0


def test_b6_acquisition_midflight_policy_flip_blocks_remote_provider(tmp_path):
    """B6: flipping policy to HTTPS loopback + revoking cloud blocks acquisition record()."""
    from tests.agent.test_model import provider as make_provider

    from siftark.policy import Policy
    from siftark.policy.default import DEFAULT_POLICY_DICT
    from siftark.service.orchestrator import ClipService

    seeded, service, counts, fetch, job = setup_case(tmp_path)
    cloud = copy.deepcopy(DEFAULT_POLICY_DICT)
    cloud["permissions_default"]["cloud_processing"] = True
    service.policy = Policy.from_dict(cloud)
    service._llm_is_local = ClipService._llm_is_local
    service._check_agent_cloud_permission = ClipService._check_agent_cloud_permission.__get__(
        service
    )
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        # Flip live policy to HTTPS localhost and revoke cloud_processing mid-flight.
        local = copy.deepcopy(DEFAULT_POLICY_DICT)
        local["permissions_default"]["cloud_processing"] = False
        local["llm"] = {
            "provider": "openai",
            "base_url": "https://127.0.0.1:8443/v1",
            "model": "qwen2.5:7b",
            "key_ref": "",
            "allow_local_http": True,
        }
        service.policy = Policy.from_dict(local)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "1",
                                    "type": "function",
                                    "function": {"name": "fetch_content", "arguments": "{}"},
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 15, "completion_tokens": 10},
            },
        )

    acquire_with_agent(
        service,
        seeded.conn,
        fetch,
        resource_id=seeded.resource_id,
        job_id=job,
        platform="web",
        provider=make_provider(tmp_path, handler),
    )
    assert len(requests) == 1
    assert counts["fetch"] == 1
    cost_calls = seeded.conn.execute(
        "SELECT cost_calls FROM jobs WHERE job_id=?", (job,)
    ).fetchone()[0]
    assert cost_calls == 1
