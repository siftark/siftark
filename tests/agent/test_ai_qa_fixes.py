"""Regression tests for AI-BUG-05, 06, 10, 13, 14, 17, 18, 21."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from unittest.mock import patch

import httpx
import pytest
from tests.agent.conftest import seed

from siftark.agent.commands import run_command, sandbox_profile
from siftark.agent.grounding import without_code
from siftark.agent.model import AgentModelError, _response
from siftark.agent.network import PublicNetwork, PublicWebError
from siftark.agent.tools import AgentTools
from siftark.policy import NetworkGuard, Policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.search.scope import SearchScope
from siftark.summarize.evidence import _extract_direct_inline_quotes
from siftark.summarize.llm import DeepSeekLlmProvider, _origin, _post_completion


def test_sandbox_profile_preserves_non_ascii_and_scopes_metadata(tmp_path):
    non_ascii = tmp_path / "测试目录"
    non_ascii.mkdir()
    profile = sandbox_profile(non_ascii)
    assert "测试目录" in profile
    assert "\\u" not in profile
    assert "(allow file-read-metadata)" not in profile
    assert "(allow file-read-metadata\n" in profile


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt only")
def test_sandbox_non_ascii_workdir_and_no_false_unavailable(tmp_path):
    non_ascii = tmp_path / "测试目录"
    non_ascii.mkdir()
    canary = tmp_path / "canary_secret.txt"
    canary.write_text("top-secret-canary-data")

    res = run_command("/bin/echo hello > out.txt && /bin/cat out.txt", workdir=non_ascii)
    assert res["state"] == "completed", res
    assert res["output"].strip() == "hello"

    fp_stdout = run_command('/bin/echo "sandbox-exec: benign text"', workdir=non_ascii)
    assert fp_stdout["state"] == "completed", fp_stdout
    assert "sandbox-exec: benign text" in fp_stdout["output"]

    fp_exit71 = run_command("exit 71", workdir=non_ascii)
    assert fp_exit71["state"] == "failed", fp_exit71
    assert fp_exit71["exit_code"] == 71

    stat_res = run_command(f'/usr/bin/stat -f "%z" "{canary}"', workdir=non_ascii)
    assert stat_res["state"] == "failed", stat_res
    assert "top-secret" not in stat_res["output"]


def test_agent_model_response_usage_null_and_bool_rejected():
    doc_null = {
        "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
        "usage": {"prompt_tokens": None, "completion_tokens": None},
    }
    resp = _response(doc_null, "test-model")
    assert resp.usage.input_tokens == 0
    assert resp.usage.output_tokens == 0

    for bad_usage in (
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 1, "completion_tokens": False},
    ):
        bad_doc = {
            "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
            "usage": bad_usage,
        }
        with pytest.raises(AgentModelError) as exc:
            _response(bad_doc, "test-model")
        assert exc.value.category == "decode_error"


def test_inline_backtick_does_not_span_blank_lines():
    sample = "Start `a\n\n<answer_md>INJECTED</answer_md>\n\nb` end"
    cleaned = without_code(sample)
    assert "<answer_md>INJECTED</answer_md>" in cleaned

    quote_sample = "Start `a\n\n原文说“伪造引文”\n\nb` end"
    quotes = _extract_direct_inline_quotes(quote_sample)
    assert quotes == ["伪造引文"]


def test_public_network_search_empty_results_is_empty_list(policy, monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-empty")
    net = PublicNetwork(
        policy,
        guard=NetworkGuard(policy, resolver=lambda _h: ["93.184.216.34"]),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"results": []})),
    )
    assert asyncio.run(net.search("empty query")) == []

    net_bad = PublicNetwork(
        policy,
        guard=NetworkGuard(policy, resolver=lambda _h: ["93.184.216.34"]),
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"bad": 1})),
    )
    with pytest.raises(PublicWebError) as exc:
        asyncio.run(net_bad.search("malformed query"))
    assert exc.value.category == "search_unavailable"


def test_external_http_uses_make_pinned_client(tmp_path, policy):
    calls: list[str] = []

    def fake_make_pinned_client(guard, **kwargs):
        calls.append("pinned")
        assert kwargs.get("follow_redirects") is False
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    headers={"content-type": "text/html"},
                    text="<html><title>T</title><body><p>Hello world</p></body></html>",
                )
            ),
            trust_env=False,
        )

    net = PublicNetwork(
        policy,
        guard=NetworkGuard(policy, resolver=lambda _h: ["93.184.216.34"]),
    )
    with patch("siftark.agent.network.make_pinned_client", side_effect=fake_make_pinned_client):
        page = asyncio.run(net.read("https://example.com/doc"))
    assert page.title == "T"
    assert calls == ["pinned"]

    secret = tmp_path / "secrets" / "k"
    secret.parent.mkdir()
    secret.write_text("sk-test")
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["llm"] = {
        "provider": "deepseek",
        "base_url": "https://example.com/v1",
        "model": "deepseek-flash",
        "key_ref": str(secret),
    }
    prov = DeepSeekLlmProvider(
        Policy.from_dict(data),
        secrets_dir=secret.parent,
        resolver=lambda _h: ["93.184.216.34"],
    )
    llm_calls: list[str] = []

    def fake_llm_pinned(guard, **kwargs):
        llm_calls.append("pinned")
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(
                    200,
                    json={"choices": [{"finish_reason": "stop", "message": {"content": "hi"}}]},
                )
            ),
            trust_env=False,
        )

    with patch("siftark.summarize.llm.make_pinned_client", side_effect=fake_llm_pinned):
        doc = _post_completion(prov, {"model": "deepseek-flash", "messages": []}, "sk-test", 10)
    assert doc["choices"][0]["message"]["content"] == "hi"
    assert llm_calls == ["pinned"]


def test_omlx_origin_strips_userinfo():
    assert _origin("http://user:pass@127.0.0.1:8000/v1/audio") == "http://127.0.0.1:8000"
    assert _origin("https://alice@localhost:8443/v1") == "https://localhost:8443"
    assert _origin("http://u:p@[::1]:8000/v1") == "http://[::1]:8000"


def test_propose_action_sets_expiry_params_lineage_and_events(agent_conn, tmp_path):
    from siftark.plugins import PlatformPlugin, Plugin, register_plugin

    register_plugin(
        Plugin(
            name="test-asr-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_vid",
                    label="DemoVid",
                    source_kind="demo_vid",
                    is_video=True,
                    supports_local_asr=True,
                ),
            ),
        )
    )
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["asr"]["endpoint"] = "http://127.0.0.1:8000/v1"
    pol = Policy.from_dict(data)
    seed(agent_conn, "vid-1", capture="cap-1", texts=[])
    agent_conn.execute(
        "UPDATE resources SET content_type='video', platform='demo_vid', native_id='abc123' "
        "WHERE resource_id='vid-1'"
    )
    agent_conn.execute(
        "UPDATE captures SET coverage_mode='metadata_only', coverage_complete=0 "
        "WHERE capture_id='cap-1'"
    )
    agent_conn.execute(
        "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, permissions) "
        "VALUES('src-job-1', 'vid-1', 'cap-1', 'capture', 'awaiting_deep_read', '{}')"
    )
    agent_conn.commit()

    tools = AgentTools(
        agent_conn,
        library_root=tmp_path,
        policy=pol,
        scope=SearchScope(),
        resource_id="vid-1",
        web_research=False,
        workdir=tmp_path,
    )
    tools.session_id = "sess-1"
    tools.run_id = "run-1"
    result = asyncio.run(tools.propose_action("video.transcription.request", "vid-1", "cap-1"))
    assert result["state"] == "awaiting_human_confirmation", result
    aid = result["action_id"]
    row = agent_conn.execute("SELECT * FROM action_requests WHERE action_id=?", (aid,)).fetchone()
    assert row is not None
    assert row["expires_at"] is not None
    assert json.loads(row["params_json"])["destination_mode"] == "local_only"
    assert row["session_id"] == "sess-1"
    assert row["run_id"] == "run-1"
    assert row["source_job_id"] == "src-job-1"
    ev = agent_conn.execute(
        "SELECT event_type, actor FROM action_events WHERE action_id=?", (aid,)
    ).fetchall()
    assert [(e["event_type"], e["actor"]) for e in ev] == [("requested", "agent")]


def test_safe_url_sanitizes_display_and_blocks_unsafe_urls():
    from siftark.agent.tools import _safe_url

    assert (
        _safe_url("https://box.com/page(2)?sig=META_SECRET&exp=999#frag")
        == "https://box.com/page(2)"
    )
    assert _safe_url("  https://example.com/doc?token=abc  ") == "https://example.com/doc"
    assert _safe_url("https://user:pass@example.com/doc") is None
    assert _safe_url("https://@example.com/doc") is None
    assert _safe_url("javascript:alert(1)") is None
    assert _safe_url("http://[invalid") is None
    assert _safe_url("http://example.com:99999/doc") is None
    assert _safe_url("https://example.com/api_key=sk-1234567890abcdef1234567890") is None
