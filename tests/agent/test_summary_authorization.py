"""A settings revocation stops every subsequent real-adapter summary request."""

import copy
import json

import httpx
import pytest
from tests.summarize.smlib import seed_article_resource

from siftark.policy import Policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, LibraryConfig
from siftark.summarize.llm import DeepSeekLlmProvider


@pytest.mark.parametrize("operation", ["regenerate", "summarize"])
def test_revoke_cloud_after_first_request_preserves_originals(tmp_path, monkeypatch, operation):
    seeded = seed_article_resource(tmp_path)
    key = tmp_path / "secrets" / "fake-key"
    key.parent.mkdir()
    key.write_text("FAKE-AUTHORIZATION-TEST-KEY")
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["llm"] = {
        "provider": "deepseek", "base_url": "https://example.com/v1",
        "model": "deepseek-flash", "key_ref": str(key),
    }
    data["permissions_default"]["cloud_processing"] = True
    service = ClipService(LibraryConfig(library_root=seeded.library_root))
    service.policy = Policy.from_dict(data)
    job_id = seeded.queue.new_job(seeded.resource_id, kind="summarize")
    seeded.conn.execute("UPDATE jobs SET capture_id=? WHERE job_id=?", (seeded.capture_id, job_id))
    seeded.conn.commit()
    originals = {
        path: path.read_bytes() for path in (seeded.library_root / "objects").rglob("*")
        if path.is_file()
    }
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert "FAKE-AUTHORIZATION-TEST-KEY" not in request.content.decode()
        assert len(requests) == 1, "revoked permission must stop the second HTTP request"
        output = next(t["function"]["name"] for t in payload["tools"]
                      if "answer_md" in t["function"]["parameters"].get("properties", {}))
        draft = {
            "answer_md": "教程面向初学者与运维人员。[来源1]",
            "overview": "教程面向初学者与运维人员。[来源1]",
            "points": [{"text": "教程面向初学者与运维人员。", "source_refs": ["来源1"]}],
            "takeaway": "先确认教程的适用对象。[来源1]", "missing": [],
        }
        revoked = copy.deepcopy(data)
        revoked["permissions_default"]["cloud_processing"] = False
        service.policy = Policy.from_dict(revoked)
        return httpx.Response(200, json={"choices": [{"message": {"content": None,
            "tool_calls": [{"id": "offline-1", "type": "function", "function": {
                "name": output, "arguments": json.dumps(draft, ensure_ascii=False),
            }}],
        }}]})

    provider = DeepSeekLlmProvider(
        service.policy, transport=httpx.MockTransport(handler), secrets_dir=key.parent,
        resolver=lambda _: ["8.8.8.8"],
    )
    monkeypatch.setattr("siftark.service.orchestrator.default_llm_provider",
                        lambda *args, **kwargs: provider)
    try:
        if operation == "regenerate":
            outcome = service.regenerate_summary(seeded.capture_id).summary_outcome
        else:
            outcome = service.summarize(seeded.resource_id, provider=provider).outcome
        assert not outcome.ok and outcome.error_category == "cloud_not_allowed"
        assert outcome.cost_calls == 1 and len(requests) == 1
        assert seeded.conn.execute("SELECT cost_calls FROM jobs WHERE job_id=?",
                                   (job_id,)).fetchone()[0] == 1
        assert all(path.read_bytes() == content for path, content in originals.items())
        assert not seeded.conn.execute("SELECT 1 FROM artifacts WHERE kind='summary'").fetchone()
        assert not seeded.conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        seeded.conn.close()
