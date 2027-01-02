"""Wave-1 regression tests for translation batching, numeric equivalence, repair, and video."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import httpx
import pytest

from siftark.jobs import new_ulid
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.service import ClipService, LibraryConfig
from siftark.service import translation as tr
from siftark.summarize.llm import DeepSeekLlmProvider


def _seed_local_service(
    tmp_path: Path,
    *,
    content_type: str = "article",
    paragraphs: list[str] | None = None,
    origin: str = "source",
):
    data = copy.deepcopy(DEFAULT_POLICY_DICT)
    data["permissions_default"]["cloud_processing"] = False
    data["llm"] = {
        "provider": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen3:8b",
        "key_ref": "",
        "allow_local_http": True,
    }
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir(exist_ok=True)
    (policy_dir / "policy.json").write_text(json.dumps(data))
    service = ClipService(LibraryConfig(library_root=tmp_path))

    rid, cid, jid = new_ulid(), new_ulid(), new_ulid()
    cap_dir = tmp_path / "objects" / rid / "captures" / cid
    cap_dir.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "resource_id": rid,
        "capture_id": cid,
        "submitted_url": "https://example.com/w1-tr",
        "resolved_page_url": "https://example.com/w1-tr",
        "canonical_identity": {"platform": "web", "native_id": f"u-{rid}", "part_id": None},
        "content_type": content_type,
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
    paras = paragraphs or [
        "This repository indexes 4-million-file workspaces cleanly and reliably.",
        "Annual revenue reached 1.5 billion dollars across 20,000 enterprise teams.",
        "Every build completes under 10k operations with zero data loss.",
    ]
    with service.catalog_connection() as conn:
        conn.execute(
            "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
            "VALUES(?,'web',?,'Scale Engineering Guide',?)",
            (rid, f"u-{rid}", content_type),
        )
        conn.execute(
            "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
            "VALUES(?,?,'https://example.com/w1-tr','2026-01-01T00:00:00Z','public','web','1',"
            "'full_text',1,?)",
            (cid, rid, f"objects/{rid}/captures/{cid}"),
        )
        for i, p in enumerate(paras):
            conn.execute(
                "INSERT INTO documents(doc_id, capture_id, ord, text, origin) VALUES(?,?,?,?,?)",
                (f"d{i}", cid, i, p, origin),
            )
        conn.execute(
            "INSERT INTO jobs(job_id, resource_id, capture_id, kind, state, owner, permissions) "
            "VALUES(?,?,?,'translate','queued','w-w1','{}')",
            (jid, rid, cid),
        )
        conn.commit()
    return service, rid, cid, jid


class TestScaledNumericEquivalence:
    def test_exact_scaled_chinese_equivalents_pass(self) -> None:
        assert tr._validate_restored(
            "This system scans a 4-million-file monorepo in seconds.",
            "该系统可在数秒内扫描 400万个文件的单体仓库。",
        )
        assert tr._validate_restored(
            "Global revenue reached 1.5 billion dollars last year.",
            "去年全球营收达到 15亿美元。",
        )
        assert tr._validate_restored(
            "The benchmark served 20,000 concurrent users smoothly.",
            "基准测试平稳服务了 2万名并发用户。",
        )
        assert tr._validate_restored(
            "Funding totaled $1.5M across 10k early supporters.",
            "来自 1万名早期支持者的融资总额达到 150万美元。",
        )

    def test_wrong_order_of_magnitude_or_dropped_scale_still_rejected(self) -> None:
        with pytest.raises(tr.TranslationError) as ei1:
            tr._validate_restored(
                "This system scans a 4-million-file monorepo in seconds.",
                "该系统可在数秒内扫描 40万个文件的单体仓库。",
            )
        assert ei1.value.reason == "number_mismatch"

        with pytest.raises(tr.TranslationError) as ei2:
            tr._validate_restored(
                "Global revenue reached 1.5 billion dollars last year.",
                "去年全球营收达到 150亿美元。",
            )
        assert ei2.value.reason == "number_mismatch"

        with pytest.raises(tr.TranslationError) as ei3:
            tr._validate_restored(
                "This system scans a 4-million-file monorepo in seconds.",
                "该系统可在数秒内扫描 400个文件的单体仓库。",
            )
        assert ei3.value.reason == "number_mismatch"

        # 10B without currency is 10 bytes, NOT 10 billion!
        with pytest.raises(tr.TranslationError):
            tr._validate_restored(
                "The header occupies exactly 10B on disk.",
                "头部在磁盘上恰好占用 100亿字节。",
            )


class TestPerKeyRepairThinkingAndLocalFallback:
    def test_per_key_repair_retries_only_failing_key_and_strips_think_tags(
        self, tmp_path: Path
    ) -> None:
        service, rid, cid, jid = _seed_local_service(tmp_path)
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            user_obj = json.loads(payload["messages"][1]["content"])
            calls.append(user_obj)
            batch = user_obj["待翻译"]
            if len(calls) == 1:
                # Key "1" intentionally has a wrong number (150亿 != 1.5 billion), other keys valid!
                reply = {
                    "title": "规模工程指南",
                    "0": "该仓库能够干净可靠地索引 400万个文件的工作区。",
                    "1": "跨 2万个企业团队的年营收达到 150亿美元。",
                    "2": "每次构建在 1万次操作内完成且零数据丢失。",
                }
                content = (
                    "<think>仔细检查译文格式</think>\n"
                    + json.dumps(reply, ensure_ascii=False)
                )
            else:
                # Repair request must contain ONLY the failing key "1"!
                assert set(batch) == {"1"}
                assert "修复提示" in user_obj
                content = json.dumps(
                    {"1": "跨 2万个企业团队的年营收达到 15亿美元。"}, ensure_ascii=False
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 40},
                },
            )

        prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
        status = tr.generate(service, cid, job_id=jid, owner="w-w1", provider=prov)
        prov.close()
        assert status == "completed"
        assert len(calls) == 2
        with service.catalog_connection() as conn:
            copy_res = tr.reading_copy(conn, tmp_path, rid, cid, "Scale Engineering Guide")
        assert copy_res["ready"] is True
        assert "15亿美元" in copy_res["blocks"][1]["text"]

    def test_local_server_400_on_response_format_falls_back_cleanly(self, tmp_path: Path) -> None:
        # 4 paragraphs x ~3KB -> 2 batches at 9_000 bytes!
        paras = [
            f"Paragraph {i}: "
            + ("Local inference engines sometimes reject json_object response format. " * 45)
            for i in range(4)
        ]
        service, rid, cid, jid = _seed_local_service(tmp_path, paragraphs=paras)
        seen_formats: list[object] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            seen_formats.append(payload.get("response_format"))
            if payload.get("response_format") is not None:
                return httpx.Response(400, json={"error": "response_format not supported"})
            user_obj = json.loads(payload["messages"][1]["content"])
            reply = {
                k: (
                    "规模工程指南"
                    if k == "title"
                    else f"第{k}段：" + "本地推理引擎有时不支持 json_object 响应格式。" * 45
                )
                for k in user_obj["待翻译"]
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": json.dumps(reply, ensure_ascii=False)},
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 40},
                },
            )

        prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
        status = tr.generate(service, cid, job_id=jid, owner="w-w1", provider=prov)
        prov.close()
        assert status == "completed"
        assert {"type": "json_object"} in seen_formats
        assert None in seen_formats
        with service.catalog_connection() as conn:
            copy_res = tr.reading_copy(conn, tmp_path, rid, cid, "Scale Engineering Guide")
        assert copy_res["ready"] is True

    def test_single_part_blocks_skip_duplicate_validate_restored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        service, _rid, cid, jid = _seed_local_service(tmp_path)
        validate_calls = 0
        real_validate = tr._validate_restored

        def _counting_validate(*args, **kwargs):
            nonlocal validate_calls
            validate_calls += 1
            return real_validate(*args, **kwargs)

        monkeypatch.setattr(tr, "_validate_restored", _counting_validate)

        def handler(request: httpx.Request) -> httpx.Response:
            reply = {
                "title": "规模工程指南",
                "0": "该仓库能够干净可靠地索引 400万个文件的工作区。",
                "1": "跨 2万个企业团队的年营收达到 15亿美元。",
                "2": "每次构建在 1万次操作内完成且零数据丢失。",
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 30},
                },
            )

        prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
        assert tr.generate(service, cid, job_id=jid, owner="w-w1", provider=prov) == "completed"
        prov.close()
        # 4 single-part units (title + 3 paras) -> validated exactly ONCE each, not twice!
        assert validate_calls == 4

    def test_video_transcript_translation_request_and_generate(self, tmp_path: Path) -> None:
        service, rid, cid, jid = _seed_local_service(
            tmp_path,
            content_type="video",
            origin="asr",
            paragraphs=[
                "Welcome to this talk about building local search engines with SQLite.",
                "We reduced cold start latency by 50% using binary index caches.",
            ],
        )
        # Empty video returns honest message in request(); transcribed video queues cleanly!
        empty_rid, empty_cid = new_ulid(), new_ulid()
        with service.catalog_connection() as conn:
            conn.execute(
                "INSERT INTO resources(resource_id, platform, native_id, title, content_type) "
                "VALUES(?,'youtube','vid-empty','Empty Video','video')",
                (empty_rid,),
            )
            conn.execute(
                "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
                "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
                "VALUES(?,?,'https://youtube.com/watch?v=empty','2026-01-01T00:00:00Z','public',"
                "'youtube','1','metadata_only',0,'objects/e/c')",
                (empty_cid, empty_rid),
            )
            conn.commit()
            empty_req = tr.request(conn, tmp_path, empty_cid)
            assert empty_req["ok"] is False
            assert "转写" in empty_req["message"]

            req = tr.request(conn, tmp_path, cid)
            assert req["ok"] is True

        def handler(request: httpx.Request) -> httpx.Response:
            reply = {
                "title": "规模工程指南",
                "0": "欢迎来到这场关于使用 SQLite 构建本地搜索引擎的分享。",
                "1": "我们通过使用二进制索引缓存将冷启动延迟降低了 50%。",
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
                    ],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 30},
                },
            )

        prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
        status = tr.generate(service, cid, job_id=jid, owner="w-w1", provider=prov)
        prov.close()
        assert status == "completed"
        with service.catalog_connection() as conn:
            copy_res = tr.reading_copy(conn, tmp_path, rid, cid, "Scale Engineering Guide")
        assert copy_res["ready"] is True
        assert "SQLite" in copy_res["blocks"][0]["text"]
        assert "50%" in copy_res["blocks"][1]["text"]

    def test_9000_byte_packing_reduces_batch_count(self, tmp_path: Path) -> None:
        # 2 paras x ~3.5KB = ~7KB -> packs into 1 batch at 9,000 (was 2 at 4,500).
        paras = [
            f"Block {i}: " + ("Detailed architecture notes on local indexing pipelines. " * 60)
            for i in range(2)
        ]
        service, _rid, cid, jid = _seed_local_service(tmp_path, paragraphs=paras)
        http_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal http_calls
            http_calls += 1
            payload = json.loads(request.content)
            user_obj = json.loads(payload["messages"][1]["content"])
            reply = {
                k: (
                    "规模工程指南"
                    if k == "title"
                    else f"第{k}段：" + "本地索引管道的详细架构说明。" * 60
                )
                for k in user_obj["待翻译"]
            }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(reply)}}
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 50},
                },
            )

        prov = DeepSeekLlmProvider(service.policy, transport=httpx.MockTransport(handler))
        assert tr.generate(service, cid, job_id=jid, owner="w-w1", provider=prov) == "completed"
        prov.close()
        assert http_calls == 1
