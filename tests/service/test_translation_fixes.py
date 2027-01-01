"""Regression tests for AI-BUG-03, 04, 07, 11, 16 and PROD-BUG-15."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest

from siftark.application.experience import ai_wait_reason
from siftark.jobs.states import ERROR_CATEGORIES
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, LibraryConfig
from siftark.service import translation as tr


def test_html_attribute_injection_and_tag_drop_rejected():
    orig = "Use <b>bold</b> text to highlight important warnings in docs."
    with pytest.raises(tr.TranslationError, match="invalid_translation"):
        tr._validate_restored(
            orig, '使用 <b onclick="evil()">粗体</b> 文本来突出文档中的重要警告。'
        )
    with pytest.raises(tr.TranslationError, match="invalid_translation"):
        tr._validate_restored(orig, "使用粗体文本来突出文档中的重要警告。")
    assert tr._validate_restored(orig, "使用 <b>粗体</b> 文本来突出文档中的重要警告。")


def test_protection_and_validation_edge_cases():
    protected_code, saved_code, _ = tr._protect_with_fence_tokens("Use ``foo\nbar 999`` here.")
    assert "999" not in protected_code
    assert saved_code

    protected_url, saved_url, _ = tr._protect_with_fence_tokens(
        "[guide](<https://example.com/my (file).pdf>)"
    )
    assert "(file).pdf" not in protected_url
    assert saved_url

    with pytest.raises(tr.TranslationError):
        tr._validate_restored("See [docs][refdoc] for details.", "详情见 [文档][wrong]。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored("Note [^alpha] explains more.", "注释 [^wrong] 说明更多。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored(
            "Performance improved by 10x+ in benchmarks.", "基准测试性能达到 10x-。"
        )
    with pytest.raises(tr.TranslationError):
        tr._validate_restored("Revenue changed by -15% this quarter.", "本季度营收降幅未达 15%。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored("Net impact was -€500 this month.", "本月净影响增加了 €500。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored("Low reached -10 degrees overnight.", "夜间低温达到了 10 摄氏度。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored("Requires 50GB of free disk space.", "需要 50MB 可用磁盘空间。")
    with pytest.raises(tr.TranslationError):
        tr._validate_restored(
            "Do not delete the database before backing up files.",
            "备份文件前请删除数据库。",
        )
    assert tr._validate_restored(
        "Do not delete the database before backing up files.",
        "备份文件前请勿删除数据库。",
    )


def test_failure_messages_cover_all_error_categories():
    for cat in ERROR_CATEGORIES:
        msg = tr.failure_message(cat)
        assert isinstance(msg, str) and msg.strip(), f"missing failure message for {cat}"
    assert tr.failure_message("internal_error")
    assert tr.failure_message("context_too_small")


def test_local_loopback_translation_and_force_retranslate_and_progress(tmp_path: Path):
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["permissions_default"]["cloud_processing"] = False
    data["llm"] = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "key_ref": "",
        "allow_local_http": True,
    }
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    policy_path = policy_dir / "policy.json"
    policy_path.write_text(json.dumps(data))

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        user_obj = json.loads(payload["messages"][1]["content"])
        reply = {k: "这是一篇关于系统性能与安全测试的中文译文。" for k in user_obj["待翻译"]}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": None, "message": {"content": json.dumps(reply)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            },
        )

    service = ClipService(
        LibraryConfig(library_root=tmp_path),
        transport=httpx.MockTransport(handler),
    )
    assert ai_wait_reason(service) is None

    from siftark.jobs import new_ulid

    rid, cid = new_ulid(), new_ulid()
    cap_dir = tmp_path / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.com/a",
        "resolved_page_url": "https://example.com/a",
        "canonical_identity": {"platform": "web", "native_id": "u1", "part_id": None},
        "content_type": "article",
        "access_state": "public",
        "captured_at": "2026-01-01T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "web", "adapter_revision": "1", "method": "http"},
        "coverage": {"mode": "full_text", "complete": True, "missing": []},
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    (tmp_path / "objects" / rid / "manifest.json").write_text(json.dumps(manifest))

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES(?,'web','u1','Hello','article')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES(?,?,'https://example.com/a','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES('d1',?,0,'This is an English paragraph about system performance and safety.')",
            (cid,),
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, permissions) "
            "VALUES('j1',?,?,'translate','queued','w1','{}')",
            (rid, cid),
        )
        conn.commit()

    progress_events: list[dict] = []
    from siftark.summarize.llm import DeepSeekLlmProvider

    prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
    status = tr.generate(
        service,
        cid,
        job_id="j1",
        owner="w1",
        provider=prov,
        on_progress=progress_events.append,
    )
    assert status == "completed"
    assert progress_events and progress_events[-1]["percent"] == 100

    with service.catalog_connection() as conn:
        conn.execute("UPDATE jobs SET state='completed', owner=NULL WHERE job_id='j1'")
        conn.commit()
        dup = tr.request(conn, tmp_path, cid)
        assert dup.get("ready") is True and not dup.get("queued")
        forced = tr.request(conn, tmp_path, cid, force_retranslate=True)
        assert forced.get("queued") is True
        forced_job_id = forced["job_id"]
        assert forced_job_id != "j1"
        perms_raw = conn.execute(
            "SELECT permissions FROM jobs WHERE job_id=?", (forced_job_id,)
        ).fetchone()[0]
        assert json.loads(perms_raw)["force_retranslate"] is True
        conn.execute(
            "UPDATE jobs SET owner='w2' WHERE job_id=?",
            (forced_job_id,),
        )
        conn.commit()

    def handler_v2(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        user_obj = json.loads(payload["messages"][1]["content"])
        reply = {k: "这是重新翻译后的第二版中文译文，内容已更新。" for k in user_obj["待翻译"]}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": None, "message": {"content": json.dumps(reply)}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 12},
            },
        )

    prov_v2 = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler_v2))
    status_v2 = tr.generate(
        service,
        cid,
        job_id=forced_job_id,
        owner="w2",
        provider=prov_v2,
        force_retranslate=True,
    )
    assert status_v2 == "completed"
    with service.catalog_connection() as conn:
        copy_after = tr.reading_copy(conn, tmp_path, rid, cid, "Hello")
    assert copy_after["ready"] is True
    assert "第二版中文译文" in copy_after["blocks"][0]["text"]


def test_request_upgrades_unclaimed_queued_job_for_force_retranslate(tmp_path: Path):
    from siftark.jobs import new_ulid

    service = ClipService(LibraryConfig(library_root=tmp_path))
    rid, cid, jid = new_ulid(), new_ulid(), new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES(?,'web','u1','Hello','article')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES(?,?,'https://example.com/a','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES('d1',?,0,'This is an English paragraph about system performance and safety.')",
            (cid,),
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, permissions) "
            "VALUES(?,?,?,'translate','queued',NULL,'{}')",
            (jid, rid, cid),
        )
        conn.commit()
        res = tr.request(conn, tmp_path, cid, force_retranslate=True)
        assert res["queued"] is True and res["job_id"] == jid
        perms = json.loads(
            conn.execute("SELECT permissions FROM jobs WHERE job_id=?", (jid,)).fetchone()[0]
        )
        assert perms["force_retranslate"] is True


def test_https_loopback_llm_helper_alignment():
    from siftark.policy import Policy
    from siftark.summarize.llm import is_local_loopback_llm, is_loopback_llm_url

    for ok_url in (
        "http://127.0.0.1:11434/v1",
        "https://127.0.0.1:8443/v1",
        "https://localhost:8443/v1",
        "https://[::1]:8443/v1",
    ):
        assert is_loopback_llm_url(ok_url) is True, ok_url
        data = copy.deepcopy(DEFAULT_POLICY_DICT)
        data["llm"] = {
            "provider": "openai",
            "base_url": ok_url,
            "model": "qwen2.5:7b",
            "key_ref": "",
            "allow_local_http": True,
        }
        assert is_local_loopback_llm(Policy.from_dict(data)) is True
        data["llm"]["allow_local_http"] = False
        assert is_local_loopback_llm(Policy.from_dict(data)) is False

    for bad_url in (
        "https://127.0.0.1@evil.com/v1",
        "https://127.0.0.1.:8443/v1",
        "https://127.0.0.1:8443/v1?x=1",
        "http://10.0.0.1:11434/v1",
    ):
        assert is_loopback_llm_url(bad_url) is False, bad_url


def test_tiny_4k_model_raises_context_too_small(tmp_path: Path):
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["permissions_default"]["cloud_processing"] = False
    data["llm"] = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "tiny",
        "key_ref": "",
        "allow_local_http": True,
        "options": {
            "context_window": 4096,
            "max_input_tokens": 3072,
            "max_output_tokens": 1024,
            "answer_max_tokens": 1024,
            "review_max_tokens": 1024,
            "run_input_tokens": 4096,
            "run_output_tokens": 2048,
        },
    }
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    policy_path = policy_dir / "policy.json"
    policy_path.write_text(json.dumps(data))
    service = ClipService(LibraryConfig(library_root=tmp_path))
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES('r1','web','u1','Hello','article')"
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES('c1','r1','https://example.com/a','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,'objects/r1/captures/c1')"
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES('d1','c1',0,'English paragraph about system performance and safety.')"
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, permissions) "
            "VALUES('j1','r1','c1','translate','queued','w1','{}')"
        )
        conn.commit()
    with pytest.raises(tr.TranslationError) as exc:
        tr.generate(service, "c1", job_id="j1", owner="w1")
    assert exc.value.category == "context_too_small"


def test_worker_end_to_end_retranslate_replaces_translation_https_loopback(
    tmp_path: Path, monkeypatch
):
    """End-to-end Codex #10 + HTTPS loopback: request -> StageWorker -> generate -> reading_copy."""
    from siftark.jobs import new_ulid
    from siftark.jobs.queue import JobQueue
    from siftark.jobs.worker import StageWorker
    from siftark.summarize import llm as llm_mod

    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["permissions_default"]["cloud_processing"] = False
    data["llm"] = {
        "provider": "openai",
        "base_url": "https://127.0.0.1:8443/v1",
        "model": "qwen2.5:7b",
        "key_ref": "",
        "allow_local_http": True,
    }
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "policy.json").write_text(json.dumps(data))

    service = ClipService(LibraryConfig(library_root=tmp_path))
    rid, cid = new_ulid(), new_ulid()
    cap_dir = tmp_path / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.com/a",
        "resolved_page_url": "https://example.com/a",
        "canonical_identity": {"platform": "web", "native_id": "u1", "part_id": None},
        "content_type": "article",
        "access_state": "public",
        "captured_at": "2026-01-01T00:00:00Z",
        "published_at": None,
        "provenance": {"adapter": "web", "adapter_revision": "1", "method": "http"},
        "coverage": {"mode": "full_text", "complete": True, "missing": []},
        "permissions": {"asr": False, "vision": False, "cloud_processing": False},
        "artifacts": [],
        "relations": [],
    }
    (tmp_path / "objects" / rid / "manifest.json").write_text(json.dumps(manifest))

    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES(?,'web','u1','Hello','article')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES(?,?,'https://example.com/a','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES('d1',?,0,'This is an English paragraph about system performance and safety.')",
            (cid,),
        )
        conn.commit()

    current_reply = ["这是第一版关于系统性能与安全测试的中文译文。"]
    real_provider_cls = llm_mod.DeepSeekLlmProvider

    def _handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://127.0.0.1:8443/v1/chat/completions"
        payload = json.loads(request.content)
        user_obj = json.loads(payload["messages"][1]["content"])
        reply = {k: current_reply[0] for k in user_obj["待翻译"]}
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            },
        )

    class _FakeDeepSeek(real_provider_cls):
        def __init__(self, policy, **kwargs):
            super().__init__(policy, transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(llm_mod, "DeepSeekLlmProvider", _FakeDeepSeek)

    def _run_next_translation_job(force: bool) -> str:
        with service.catalog_connection() as conn:
            req = tr.request(conn, tmp_path, cid, force_retranslate=force)
            assert req["ok"] is True and req["queued"] is True
            jid = req["job_id"]
            conn.execute(
                "UPDATE jobs SET owner='w-e2e', lease_expires_at='2099-01-01T00:00:00.000Z' "
                "WHERE job_id=?",
                (jid,),
            )
            conn.commit()
            job = JobQueue(conn, service.engine).get(jid)
        assert job is not None
        worker = StageWorker(service, owner="w-e2e")
        events = worker._execute_translation(job)
        assert events[0].outcome == "completed"
        return jid

    first_jid = _run_next_translation_job(force=False)
    with service.catalog_connection() as conn:
        copy1 = tr.reading_copy(conn, tmp_path, rid, cid, "Hello")
    assert copy1["ready"] is True and "第一版" in copy1["blocks"][0]["text"]

    current_reply[0] = "这是通过工作器重新翻译后的第二版中文译文。"
    second_jid = _run_next_translation_job(force=True)
    assert second_jid != first_jid
    with service.catalog_connection() as conn:
        copy2 = tr.reading_copy(conn, tmp_path, rid, cid, "Hello")
    assert copy2["ready"] is True and "第二版" in copy2["blocks"][0]["text"]


def test_b6_midflight_policy_flip_does_not_exempt_remote_provider(tmp_path: Path):
    """B6: switching policy to HTTPS loopback + revoking cloud blocks in-flight remote provider."""
    from types import SimpleNamespace

    from siftark.jobs import new_ulid
    from siftark.policy import Policy
    from siftark.policy.gate import PermissionDenied
    from siftark.summarize.llm import DeepSeekLlmProvider, provider_is_local_loopback

    secret_file = tmp_path / "cloud.key"
    secret_file.write_text("sk-test-key", encoding="utf-8")

    cloud_data = copy.deepcopy(DEFAULT_POLICY_DICT)
    cloud_data["permissions_default"]["cloud_processing"] = True
    cloud_data["llm"] = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "key_ref": str(secret_file),
        "allow_local_http": False,
    }
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "policy.json").write_text(json.dumps(cloud_data))

    service = ClipService(LibraryConfig(library_root=tmp_path))
    rid, cid, jid = new_ulid(), new_ulid(), new_ulid()
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES(?,'web','u1','Hello','article')",
            (rid,),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES(?,?,'https://example.com/a','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        conn.execute(
            "INSERT INTO documents(doc_id, capture_id, ord, text) "
            "VALUES('d1',?,0,'This is an English paragraph about system performance and safety.')",
            (cid,),
        )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, permissions) "
            "VALUES(?,?,?,'translate','queued','w1','{}')",
            (jid, rid, cid),
        )
        conn.commit()

    hits = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(200, json={"choices": []})

    remote_provider = DeepSeekLlmProvider(
        service.policy,
        transport=httpx.MockTransport(_handler),
        secrets_dir=tmp_path,
        resolver=lambda _h: ["93.184.216.34"],
    )

    # Flip live service policy to HTTPS localhost and revoke cloud_processing.
    local_data = copy.deepcopy(DEFAULT_POLICY_DICT)
    local_data["permissions_default"]["cloud_processing"] = False
    local_data["llm"] = {
        "provider": "openai",
        "base_url": "https://127.0.0.1:8443/v1",
        "model": "qwen2.5:7b",
        "key_ref": "",
        "allow_local_http": True,
    }
    service.policy = Policy.from_dict(local_data)

    assert provider_is_local_loopback(None, service.policy) is True
    assert provider_is_local_loopback(remote_provider, service.policy) is False
    # Unbound fake claiming loopback fails closed without explicit local binding.
    fake_unbound = SimpleNamespace(endpoint="https://127.0.0.1:8443/v1/chat/completions")
    assert provider_is_local_loopback(fake_unbound, service.policy) is False

    with pytest.raises(PermissionDenied):
        tr.generate(service, cid, job_id=jid, owner="w1", provider=remote_provider)
    assert hits == 0
    with service.catalog_connection() as conn:
        cost_calls = conn.execute(
            "SELECT cost_calls FROM jobs WHERE job_id=?", (jid,)
        ).fetchone()[0]
    assert cost_calls == 0

    # Actual loopback provider continues to work with cloud_processing=False.
    local_provider = DeepSeekLlmProvider(
        service.policy,
        transport=httpx.MockTransport(_handler),
    )
    assert provider_is_local_loopback(local_provider, service.policy) is True
