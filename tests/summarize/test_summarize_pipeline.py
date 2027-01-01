"""summarize_resource 端到端测试（全离线假 provider + tmp 库；R02-T09）。

覆盖：两段结构化链与分批 / 视频-文章分模板 / 缓存（命中零调用、
失败条目 verification_failed 不复用、时间戳变化自愈重渲染）/ 保守失败
（不可解析、零要点、全删点、错 capture、模型时间码）/ 删点不牵连 /
作废不落正式文件 / 重跑不覆盖 / no_transcript / LLM 错误透传 /
证据绑定注记入库与旧摘要判别。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from smlib import (
    FABRICATED_SUMMARY,
    SPANS,
    FakeLlmProvider,
    LlmErrorProvider,
    points_payload,
    seed_article_resource,
    seed_transcript_resource,
    valid_article_points,
    valid_video_points,
)

from siftark.summarize.evidence import is_evidence_bound
from siftark.summarize.pipeline import (
    PROMPT_VERSION,
    SummarizeOutcome,
    bump_auto_regenerates,
    read_auto_regenerates,
    summarize_resource,
    summary_cache_key,
)
from siftark.summarize.prompts import (
    ARTICLE_EXTRACT_SYSTEM,
    INTEGRATE_SYSTEM,
    TEMPLATE_VIDEO,
    VIDEO_EXTRACT_SYSTEM,
    integrate_prompt,
    segment_extract_prompt,
)


def run(seed, provider, *, max_span_chars: int = 12_000) -> SummarizeOutcome:
    return summarize_resource(
        seed.conn,
        library_root=seed.library_root,
        policy=seed.policy,
        provider=provider,
        resource_id=seed.resource_id,
        max_span_chars_per_call=max_span_chars,
    )


def default_provider(seed) -> FakeLlmProvider:
    """两段链：提取 → 整合（要点全部合法）。"""
    payload = valid_video_points(seed.doc_ids)
    return FakeLlmProvider([payload, payload])


class TestSuccessPath:
    def test_ok_writes_rendered_summary_and_registers(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        provider = default_provider(seed)
        outcome = run(seed, provider)
        assert outcome.ok
        assert outcome.error_category is None
        assert outcome.summary_path == f"captures/{seed.capture_id}/summary.md"
        assert outcome.citations_valid == outcome.citations_total > 0
        assert outcome.prompt_version == PROMPT_VERSION == 5
        assert outcome.model_revision == "fake-llm-1"
        assert outcome.evidence_bound  # 新管道标记
        assert outcome.dropped_points == ()

        # 文件真实落盘且为程序渲染形态：时间码来自 span 元数据（非模型输出）
        summary_file = seed.library_root / "objects" / seed.resource_id / outcome.summary_path
        text = summary_file.read_text(encoding="utf-8")
        assert "[[00:00]]" in text and "[[01:00]]" in text  # d1/d2 start_ms
        assert "> 利率从 2.5% 降到 2.25%" in text
        assert "> 规模达到 3 万亿" in text
        assert "## 一句话摘要" in text and "## 覆盖程度" in text
        assert "（校验：本摘要经证据绑定管道校验" in text  # 新校验脚注（v4- 旧摘要无）

        # manifest 增补：artifacts 含 summary 项（schema 冻结不加字段；
        # 机器判别走 artifacts.prompt_version ≥ 5）
        manifest = json.loads(
            (seed.library_root / "objects" / seed.resource_id / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        entry = next(a for a in manifest["artifacts"] if a["kind"] == "summary")
        assert entry["path"] == outcome.summary_path
        assert entry["model_revision"] == "fake-llm-1"
        assert entry["prompt_version"] == str(PROMPT_VERSION)
        assert entry["sha256"] == hashlib.sha256(text.encode()).hexdigest()

        # catalog artifacts 登记；prompt_version=5 → is_evidence_bound True
        row = seed.conn.execute(
            "SELECT model_revision, prompt_version FROM artifacts "
            "WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert row["model_revision"] == "fake-llm-1"
        assert is_evidence_bound(row["prompt_version"])

    def test_two_stage_chain_order_and_span_line_format(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        provider = default_provider(seed)
        run(seed, provider)
        assert len(provider.calls) == 3  # 单批：提取 → 整合 → 语义复核（R03-T10）
        sys1, user1 = provider.calls[0]
        sys2, user2 = provider.calls[1]
        # 第一段：结构化提取（span 行带 [doc:…] 标识、不含时间码）
        assert sys1 == VIDEO_EXTRACT_SYSTEM
        expected_lines = [
            f"[doc:{doc_id}] {text}"
            for doc_id, (_s, _e, text) in zip(seed.doc_ids, SPANS, strict=True)
        ]
        assert user1 == segment_extract_prompt(expected_lines, TEMPLATE_VIDEO)
        assert "[[" not in user1  # 模型看不到时间码（不自写时间码的前提）
        # 第二段：整合（嵌入第一段输出）
        assert sys2 == INTEGRATE_SYSTEM
        assert user2 == integrate_prompt([valid_video_points(seed.doc_ids)], TEMPLATE_VIDEO)

    def test_legacy_free_text_summary_is_unparseable_not_silently_used(
        self, tmp_path: Path
    ) -> None:
        """旧 v4 形态的自由文本输出在 v5 管道下不可解析 → 作废（不冒充
        结构化产物落库）。"""
        seed = seed_transcript_resource(tmp_path)
        provider = FakeLlmProvider([FABRICATED_SUMMARY, FABRICATED_SUMMARY])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert outcome.evidence_bound
        assert list(seed.capture_dir.glob("summary*")) == []


class TestBatching:
    def test_multi_batch_splits(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        # 限长 30 字 → 每个 span 独占一批（每行都超 30）
        payload = valid_video_points(seed.doc_ids)
        provider = FakeLlmProvider([payload, payload, payload, payload])
        outcome = run(seed, provider, max_span_chars=30)
        assert outcome.ok
        assert len(provider.calls) == 5  # 3 批提取 + 1 整合 + 1 语义复核（R03-T10）
        # 每批 user 只含本批 span（[doc:] 标识随行）
        texts = [s[2] for s in SPANS]
        for i, expected in enumerate(texts):
            user = provider.calls[i][1]
            assert expected in user
            assert all(t not in user for j, t in enumerate(texts) if j != i)
        # 整合段嵌入全部三批提取输出
        integrate_user = provider.calls[3][1]
        for _ in range(3):
            assert payload in integrate_user


class TestArticleTemplate:
    def test_article_renders_paragraph_positioning_without_timecodes(
        self, tmp_path: Path
    ) -> None:
        """文章无时间码照样可生成可定位摘要：段落定位、零时间码标记。"""
        seed = seed_article_resource(tmp_path)
        payload = valid_article_points(seed.doc_ids)
        provider = FakeLlmProvider([payload, payload])
        outcome = run(seed, provider)
        assert outcome.ok
        assert outcome.summary_path == f"captures/{seed.capture_id}/summary.md"
        assert provider.calls[0][0] == ARTICLE_EXTRACT_SYSTEM  # 文章模板
        text = (seed.library_root / "objects" / seed.resource_id / outcome.summary_path).read_text(
            encoding="utf-8"
        )
        assert "[[" not in text  # 无时间码不编造定位
        assert "段落 0" in text and "段落 1" in text
        assert "> 发布于 2026 年 5 月 21 日" in text
        assert "## 时间定位" not in text  # 文章模板无时间定位节
        assert outcome.citations_total >= 1  # 引文块即引用（可核验性成立）


class TestCache:
    def test_cache_hit_skips_llm_but_validation_runs(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        first = default_provider(seed)
        assert run(seed, first).ok
        # 第二跑：responses 为空 = 任何 LLM 调用都会 AssertionError
        second = FakeLlmProvider([])
        outcome = run(seed, second)
        assert outcome.ok
        assert len(second.calls) == 0  # 缓存命中：LLM 调用计数 0
        assert outcome.citations_total > 0  # 绑定+校验仍执行（计数有值）

    def test_cache_hit_restamps_timecodes_from_current_spans(self, tmp_path: Path) -> None:
        """缓存命中后重绑定重渲染：span 时间戳变化（文本不变 → 键不变）
        自动反映到新时间码（旧管道会因陈旧时间码作废，新管道自愈）。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        first = (
            seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id
        ) / "summary.md"
        first_text = first.read_text(encoding="utf-8")
        assert "[[00:00]]" in first_text
        # 挪到 1 小时处：文本不变（键不变），时间码应重渲染为新值
        seed.conn.execute(
            "UPDATE documents SET start_ms = start_ms + 3_600_000, "
            "end_ms = end_ms + 3_600_000 WHERE capture_id = ?",
            (seed.capture_id,),
        )
        seed.conn.commit()
        stale = FakeLlmProvider([])  # 缓存命中：不应有任何 LLM 调用
        outcome = run(seed, stale)
        assert len(stale.calls) == 0
        assert outcome.ok
        versioned = (
            seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id
            / f"summary-5-{hashlib.sha256(b'fake-llm-1').hexdigest()[:8]}.md"
        )
        assert versioned.is_file()
        assert "[[1:00:00]]" in versioned.read_text(encoding="utf-8")  # 1h 起用 h:mm:ss

    def test_failed_entry_marked_verification_failed_and_not_reused(self, tmp_path: Path) -> None:
        """失败摘要缓存条目带 verification_failed 标记、不作为有效摘要
        复用——重跑重新生成（LLM 再调用）并再次失败。"""
        seed = seed_transcript_resource(tmp_path)
        bad = points_payload(points=[{
            "point": "本次实验收益率是99.9%。",
            "doc_id": seed.doc_ids[0],
            "quote": "利率从 2.5% 降到 2.25%",
        }])
        first = FakeLlmProvider([bad, bad])
        outcome = run(seed, first)
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        cache_files = list((seed.library_root / "cache" / "summaries").glob("*.json"))
        assert cache_files
        cached = json.loads(cache_files[0].read_text(encoding="utf-8"))
        assert cached["verification_failed"] is True  # 失败标记在场
        # 重跑：失败条目不作为有效摘要复用 → 重新生成（再花 2 次调用）再失败
        second = FakeLlmProvider([bad, bad])
        outcome2 = run(seed, second)
        assert len(second.calls) == 2  # 未复用，重新生成
        assert not outcome2.ok
        cached2 = json.loads(cache_files[0].read_text(encoding="utf-8"))
        assert cached2["verification_failed"] is True

    def test_success_entry_not_marked_failed(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        cached = json.loads(
            list((seed.library_root / "cache" / "summaries").glob("*.json"))[0].read_text(
                encoding="utf-8"
            )
        )
        assert cached["verification_failed"] is False


class TestVoid:
    def test_unparseable_output_voids(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        provider = FakeLlmProvider(["这不是 JSON", "也不是"])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert outcome.citations_total == 0
        assert any("unparseable" in f for f in outcome.citation_failures)
        assert list(seed.capture_dir.glob("summary*")) == []
        row = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert row["n"] == 0

    def test_zero_points_voids(self, tmp_path: Path) -> None:
        """零要点 = 证据不足 → 保守作废（不落空壳摘要）。"""
        seed = seed_transcript_resource(tmp_path)
        provider = FakeLlmProvider([points_payload(), points_payload()])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert any("zero points" in f for f in outcome.citation_failures)
        assert list(seed.capture_dir.glob("summary*")) == []

    def test_number_flip_single_point_voids(self, tmp_path: Path) -> None:
        """R01 反例管道级：0.5%→99.9%（引文合法）→ 唯一要点被删 → 作废。"""
        seed = seed_transcript_resource(tmp_path)
        bad = points_payload(
            one_line="收益率实验。",
            points=[{
                "point": "本次实验收益率是99.9%。",
                "doc_id": seed.doc_ids[0],
                "quote": "利率从 2.5% 降到 2.25%",
            }],
        )
        outcome = run(seed, FakeLlmProvider([bad, bad]))
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert outcome.citations_total == 1 and outcome.citations_valid == 0
        assert any("number_mismatch" in d for d in outcome.dropped_points)
        assert list(seed.capture_dir.glob("summary*")) == []

    def test_nonexistent_doc_id_voids(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        bad = points_payload(points=[{
            "point": "不存在的段落支撑的要点。",
            "doc_id": "01DOESNOTEXIST0000000000",
            "quote": "利率从 2.5% 降到 2.25%",
        }])
        outcome = run(seed, FakeLlmProvider([bad, bad]))
        assert not outcome.ok
        assert any("doc_id_not_in_capture" in d for d in outcome.dropped_points)

    def test_wrong_capture_doc_ids_void(self, tmp_path: Path) -> None:
        """错 capture：同一资源两个 capture，摘要对最新 capture 做，要点
        全部引用旧 capture 的 doc_id → 绑定集合不含 → 全删 → 作废。"""
        seed = seed_transcript_resource(tmp_path)
        old_doc_ids = list(seed.doc_ids)
        # 追加更新的 capture（captured_at 更晚）+ 新 span
        new_capture = seed.conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) VALUES "
            "(?, ?, ?, NULL, '2026-10-05T00:00:00Z', 'client_required', 'manual_import', "
            "'manual', 'local_transcript', 1, '[]', NULL, ?) RETURNING capture_id",
            (
                "01NEWCAPTURE000000000000A",
                seed.resource_id,
                "https://example.com/new",
                "objects/xx/yy",
            ),
        ).fetchone()["capture_id"]
        for order, (_s, _e, text) in enumerate(SPANS):
            seed.conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (f"01NEWDOC{order:018d}", new_capture, order, _s, _e, text),
            )
        seed.conn.commit()
        # 要点全部引用旧 capture 的 doc（文本相同 → 引文/数字都合法，但绑定失败）
        payload = valid_video_points(old_doc_ids)
        outcome = run(seed, FakeLlmProvider([payload, payload]))
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert all("doc_id_not_in_capture" in d for d in outcome.dropped_points)
        new_dir = seed.library_root / "objects" / seed.resource_id / "captures" / new_capture
        assert list(new_dir.glob("summary*")) == []

    def test_model_written_timecode_voids(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        bad = points_payload(points=[{
            "point": "利率工具 [[00:10]]",
            "doc_id": seed.doc_ids[0],
            "quote": "利率从 2.5% 降到 2.25%",
        }])
        outcome = run(seed, FakeLlmProvider([bad, bad]))
        assert not outcome.ok
        assert any("model_wrote_timecode" in d for d in outcome.dropped_points)


class TestConservativeDrop:
    def test_bad_point_dropped_good_point_persists(self, tmp_path: Path) -> None:
        """保守失败=删点：坏要点删除（明细进 Outcome），好要点照常入库。"""
        seed = seed_transcript_resource(tmp_path)
        payload = points_payload(
            one_line="本期讨论货币政策工具与财政赤字。",
            points=[
                {
                    "point": "利率从 2.5% 降到 2.25%。",
                    "doc_id": seed.doc_ids[0],
                    "quote": "利率从 2.5% 降到 2.25%",
                },
                {
                    "point": "失业率达到 42%。",
                    "doc_id": seed.doc_ids[1],
                    "quote": "规模达到 3 万亿",
                },
            ],
        )
        outcome = run(seed, FakeLlmProvider([payload, payload]))
        assert outcome.ok
        assert len(outcome.dropped_points) == 1
        assert "number_mismatch" in outcome.dropped_points[0]
        text = (seed.library_root / "objects" / seed.resource_id / outcome.summary_path).read_text(
            encoding="utf-8"
        )
        assert "利率从 2.5%" in text
        assert "42%" not in text  # 坏要点不进正文
        assert "保守失败：1 条内容未通过证据绑定被删除" in text  # 如实注记

    def test_one_line_number_miss_dropped_not_voiding(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        payload = points_payload(
            one_line="本期讨论了 99.9% 的实验。",
            points=[{
                "point": "财政赤字规模达到 3 万亿。",
                "doc_id": seed.doc_ids[1],
                "quote": "规模达到 3 万亿",
            }],
        )
        outcome = run(seed, FakeLlmProvider([payload, payload]))
        assert outcome.ok  # 一句话未过只省略自身
        text = (seed.library_root / "objects" / seed.resource_id / outcome.summary_path).read_text(
            encoding="utf-8"
        )
        assert "一句话摘要未通过证据校验" in text
        assert "99.9" not in text


class TestRerunNoOverwrite:
    def test_existing_summary_md_gets_versioned_filename(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        first = run(seed, default_provider(seed))
        assert first.ok and first.summary_path.endswith("summary.md")
        original_bytes = (
            seed.library_root / "objects" / seed.resource_id / first.summary_path
        ).read_bytes()

        # 重跑（缓存命中，同内容）：summary.md 已存在 → 版本化文件名，不覆盖
        second = run(seed, FakeLlmProvider([]))
        assert second.ok
        model_hash8 = hashlib.sha256(b"fake-llm-1").hexdigest()[:8]
        assert second.summary_path == f"captures/{seed.capture_id}/summary-5-{model_hash8}.md"
        assert (
            seed.library_root / "objects" / seed.resource_id / first.summary_path
        ).read_bytes() == original_bytes
        versioned = seed.library_root / "objects" / seed.resource_id / second.summary_path
        assert versioned.read_text(encoding="utf-8").startswith("## 一句话摘要")
        # catalog 两条 summary 行（历史清单权威在 artifacts 表）
        rows = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert rows["n"] == 2
        # manifest 声明两个文件
        manifest = json.loads(
            (seed.library_root / "objects" / seed.resource_id / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        summary_paths = {a["path"] for a in manifest["artifacts"] if a["kind"] == "summary"}
        assert summary_paths == {first.summary_path, second.summary_path}

    def test_third_rerun_same_version_is_idempotent(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        assert run(seed, FakeLlmProvider([])).ok
        # 第三跑：版本化文件名已存在 = 幂等重跑 → 按盘上文件重建登记，不炸
        third = run(seed, FakeLlmProvider([]))
        assert third.ok
        rows = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert rows["n"] == 2  # 不叠加重复行


class TestFailures:
    def test_no_transcript_resource(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path, spans=())
        provider = FakeLlmProvider([])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "no_transcript"
        assert not outcome.evidence_bound  # 未到绑定环节
        assert len(provider.calls) == 0

    def test_unknown_resource_no_transcript(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=FakeLlmProvider([]),
            resource_id="01HZZZZZZZZZZZZZZZZZZZZZZZ",  # 不存在（合法 ULID 形态）
        )
        assert outcome.error_category == "no_transcript"

    def test_llm_error_sanitized_category_passthrough(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        outcome = run(seed, LlmErrorProvider("upstream_error", status=503))
        assert not outcome.ok
        assert outcome.error_category == "upstream_error"

    def test_empty_completion(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        provider = FakeLlmProvider(["  \n", "  \n"])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "empty_completion"


class TestModelComponent:
    def test_different_model_misses_cache(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        # 换模型（model_id 不同）→ 缓存键变化 → 重新生成（提取+整合+复核 3 次新调用）
        payload = valid_video_points(seed.doc_ids)
        other = FakeLlmProvider([payload, payload], model_id="fake-llm-2")
        outcome = run(seed, other)
        assert outcome.ok
        assert len(other.calls) == 3
        assert outcome.model_revision == "fake-llm-2"
        rows = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM artifacts WHERE capture_id = ? AND kind = 'summary'",
            (seed.capture_id,),
        ).fetchone()
        assert rows["n"] == 2


class TestLegacyArtifactsUntouched:
    def test_old_prompt_version_artifact_not_evidence_bound(self, tmp_path: Path) -> None:
        """旧摘要保留原校验信息：v4 条目不被改写、判别为未过新校验。"""
        seed = seed_transcript_resource(tmp_path)
        seed.conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256, "
            "model_revision, prompt_version) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "01LEGACYARTIFACT000000A",
                seed.capture_id,
                "summary",
                f"captures/{seed.capture_id}/summary-legacy.md",
                "text/markdown",
                10,
                "0" * 64,
                "old-model",
                "4",
            ),
        )
        seed.conn.commit()
        row = seed.conn.execute(
            "SELECT prompt_version FROM artifacts WHERE artifact_id = '01LEGACYARTIFACT000000A'"
        ).fetchone()
        assert row["prompt_version"] == "4"  # 未被改写
        assert not is_evidence_bound(row["prompt_version"])  # 未重验不得标新校验通过
        # 新跑不覆盖旧文件（版本化文件名）
        outcome = run(seed, default_provider(seed))
        assert outcome.ok
        assert outcome.summary_path.endswith("summary.md")
        again = seed.conn.execute(
            "SELECT prompt_version FROM artifacts WHERE artifact_id = '01LEGACYARTIFACT000000A'"
        ).fetchone()
        assert again["prompt_version"] == "4"


# ---------------------------------------------------------------------------
# R02-T08：代际标记（fresh 绕过）/ 显式 capture 选择 / 自动重采样记账
# ---------------------------------------------------------------------------


class TestGenerationMarker:
    def test_fresh_generation_bypasses_valid_cache_and_keeps_standard_entry(
        self, tmp_path: Path
    ) -> None:
        """fresh=代际键：有效标准条目被绕过（重新调 LLM），标准条目原样保留。"""
        seed = seed_transcript_resource(tmp_path)
        first = default_provider(seed)
        assert run(seed, first).ok
        assert len(first.calls) == 3  # 提取+整合+复核

        # fresh 代际重跑：同内容再给一份合法输出 → 再次调 LLM（+2 次调用）
        second = default_provider(seed)
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=second,
            resource_id=seed.resource_id,
            generation="gen-fresh-1",
        )
        assert outcome.ok
        assert len(second.calls) == 3  # 绕过生效：缓存没有免掉本次生成（含复核）

        # 标准键未被代际运行触碰：无 generation 参数的重跑仍命中缓存（零调用）
        third = FakeLlmProvider([])  # 空响应哨兵：任何调用即 AssertionError
        outcome3 = run(seed, third)
        assert outcome3.ok
        assert third.calls == []

    def test_standard_key_bytes_unchanged_by_generation_run(self, tmp_path: Path) -> None:
        """代际运行前后，标准键条目文件逐字节不变（旧通过版本保留）。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        standard = (
            seed.library_root / "cache" / "summaries"
            / f"{summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))}.json"
        )
        before = standard.read_bytes()
        summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=default_provider(seed),
            resource_id=seed.resource_id,
            generation="gen-fresh-2",
        )
        assert standard.read_bytes() == before

    def test_generation_none_key_equals_legacy_key(self, tmp_path: Path) -> None:
        """generation=None 的键与 T09 旧实现逐字一致（存量 v5 缓存不失效）。"""
        seed = seed_transcript_resource(tmp_path)
        key_file = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        legacy = hashlib.sha256(
            "\x1f".join(
                [
                    hashlib.sha256(
                        "\n".join(text for _s, _e, text in SPANS).encode("utf-8")
                    ).hexdigest(),
                    "fake-llm-1",
                    str(PROMPT_VERSION),
                ]
            ).encode("utf-8")
        ).hexdigest()
        assert key_file == legacy
        # 成功运行一次后，缓存文件就落在该键上（互证口径一致）
        assert run(seed, default_provider(seed)).ok
        assert (seed.library_root / "cache" / "summaries" / f"{key_file}.json").is_file()


class TestExplicitCaptureSelection:
    def test_capture_id_targets_that_capture_only(self, tmp_path: Path) -> None:
        """多 capture 资源：显式 capture_id 只摘要指定 capture（旧 capture 不动）。"""
        seed = seed_transcript_resource(tmp_path)
        old_capture = seed.capture_id
        # 造第二个 capture（更晚）带不同段落
        from siftark.jobs.ulid import new_ulid as _capture_ulid

        new_capture = _capture_ulid()
        seed.conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
            "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
            "coverage_complete, missing, published_at, dir) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_capture,
                seed.resource_id,
                "https://example.com/new",
                None,
                "2026-10-05T00:00:00Z",
                "public",
                "manual_import",
                "manual",
                "full_text",
                1,
                "[]",
                None,
                f"objects/{seed.resource_id}/captures/{new_capture}",
            ),
        )
        from smlib import ARTICLE_PARAGRAPHS

        from siftark.jobs.ulid import new_ulid as _ulid
        from siftark.objects.writer import CaptureWriter

        new_docs: list[str] = []
        for text in ARTICLE_PARAGRAPHS:
            doc_id = _ulid()
            new_docs.append(doc_id)
            seed.conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?,?,?,?,?,?)",
                (doc_id, new_capture, len(new_docs), None, None, text),
            )
        seed.conn.commit()
        # 真实管道口径：新 capture 写自己的 manifest（resource 级 manifest
        # 描述最新 capture——CaptureWriter 校验一致性）
        CaptureWriter(seed.library_root, seed.resource_id, new_capture).write_manifest(
            {
                "schema_version": 1,
                "resource_id": seed.resource_id,
                "capture_id": new_capture,
                "submitted_url": "https://example.com/new",
                "resolved_page_url": None,
                "canonical_identity": {"platform": "web", "native_id": "x", "part_id": None},
                "content_type": "article",
                "access_state": "public",
                "captured_at": "2026-10-05T00:00:00Z",
                "published_at": None,
                "provenance": {"adapter": "manual_import", "adapter_revision": "manual",
                               "method": "file_import"},
                "coverage": {"mode": "full_text", "complete": True, "missing": []},
                "permissions": {"asr": True, "vision": False, "cloud_processing": False},
                "artifacts": [],
                "relations": [],
            }
        )

        # 缺省（None）→ 最新 capture（新 capture，文章模板）
        latest = FakeLlmProvider(
            [valid_article_points(new_docs), valid_article_points(new_docs)]
        )
        outcome = run(seed, latest)
        assert outcome.ok
        assert outcome.summary_path.startswith(f"captures/{new_capture}/")

        # 显式旧 capture → 摘要落在旧 capture 上（其视频 span）
        old = FakeLlmProvider([valid_video_points(seed.doc_ids)] * 2)
        outcome_old = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=old,
            resource_id=seed.resource_id,
            capture_id=old_capture,
        )
        assert outcome_old.ok
        assert outcome_old.summary_path.startswith(f"captures/{old_capture}/")

    def test_capture_id_of_other_resource_rejected(self, tmp_path: Path) -> None:
        """capture 不属于该资源 → ValueError（编程错误，不折算假结果）。"""
        seed_a = seed_transcript_resource(tmp_path / "a")
        seed_b = seed_transcript_resource(tmp_path / "b")
        import pytest

        with pytest.raises(ValueError, match="不属于资源"):
            summarize_resource(
                seed_b.conn,
                library_root=seed_b.library_root,
                policy=seed_b.policy,
                provider=default_provider(seed_b),
                resource_id=seed_b.resource_id,
                capture_id=seed_a.capture_id,
            )


class TestAutoRegenerateAccounting:
    def test_bump_and_read_roundtrip(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        assert key is not None
        assert read_auto_regenerates(seed.library_root, key) == 0  # 无条目 → 0
        assert bump_auto_regenerates(seed.library_root, key) == 1  # 条目不存在 → 建最小记账条目
        assert read_auto_regenerates(seed.library_root, key) == 1
        assert bump_auto_regenerates(seed.library_root, key) == 2
        assert read_auto_regenerates(seed.library_root, key) == 2

    def test_pipeline_rewrite_preserves_counter(self, tmp_path: Path) -> None:
        """管道重写条目（成功/失败标记翻转）不重置 auto_regenerates 计数。"""
        seed = seed_transcript_resource(tmp_path)
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        bump_auto_regenerates(seed.library_root, key)
        bump_auto_regenerates(seed.library_root, key)
        assert run(seed, default_provider(seed)).ok  # 管道成功重写条目
        assert read_auto_regenerates(seed.library_root, key) == 2  # 计数仍在

    def test_summary_cache_key_none_without_spans(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        seed.conn.execute("DELETE FROM documents WHERE capture_id = ?", (seed.capture_id,))
        seed.conn.commit()
        assert summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([])) is None


# ---------------------------------------------------------------------------
# R03-T10：受控语义复核 / 输入分层 / extraction revision 缓存键 / 计费计数
# ---------------------------------------------------------------------------


class TestSemanticReviewPipeline:
    def test_review_runs_and_is_recorded(self, tmp_path: Path) -> None:
        """默认开：生成后同一 provider 复核一次（第 3 次调用），footnote
        如实标注已执行，结论进缓存条目（机器侧 sidecar）。"""
        seed = seed_transcript_resource(tmp_path)
        provider = default_provider(seed)
        outcome = run(seed, provider)
        assert outcome.ok
        assert len(provider.calls) == 3  # 提取 → 整合 → 复核
        assert provider.review_calls, "复核调用应发生"
        assert outcome.semantic_review == "ok"
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核已执行" in text
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        cached = json.loads(
            (seed.library_root / "cache" / "summaries" / f"{key}.json").read_text(encoding="utf-8")
        )
        assert cached["semantic_review"]["status"] == "ok"
        assert set(cached["semantic_review"]["verdicts"]) == {"p0", "p1", "one_line"}

    def test_cache_hit_replays_review_zero_calls(self, tmp_path: Path) -> None:
        """同内容重跑零新调用：缓存携带复核结论 → 确定性重放（含判定），
        状态仍 ok，不再调模型。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        second = FakeLlmProvider([])  # 空响应哨兵：任何调用即 AssertionError
        outcome = run(seed, second)
        assert outcome.ok
        assert second.calls == []
        assert outcome.semantic_review == "ok"
        assert outcome.cost_calls == 0

    def test_unfaithful_point_dropped_others_survive(self, tmp_path: Path) -> None:
        """复核判 p1 不忠实：该要点保守删除（semantic_review_unfaithful），
        p0 与 one_line 照常入库。"""
        seed = seed_transcript_resource(tmp_path)
        review = json.dumps(
            {
                "items": [
                    {"key": "p0", "faithful": "yes", "reason": "一致"},
                    {"key": "p1", "faithful": "no", "reason": "赤字主体被交换"},
                    {"key": "one_line", "faithful": "yes", "reason": "一致"},
                ]
            },
            ensure_ascii=False,
        )
        provider = FakeLlmProvider([*default_provider(seed).responses], review_responses=[review])
        outcome = run(seed, provider)
        assert outcome.ok
        assert outcome.semantic_review == "ok"
        assert any("semantic_review_unfaithful" in d for d in outcome.dropped_points)
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "财政赤字规模达到" not in text  # 被判不忠实的要点不入渲染
        assert "存在被判定不忠实" in text  # footnote 如实标注

    def test_all_points_unfaithful_voids(self, tmp_path: Path) -> None:
        """全部要点被判不忠实 → 整篇作废（保守失败，不落正式文件）。"""
        seed = seed_transcript_resource(tmp_path)
        review = json.dumps(
            {
                "items": [
                    {"key": "p0", "faithful": "no", "reason": "编造"},
                    {"key": "p1", "faithful": "no", "reason": "编造"},
                    {"key": "one_line", "faithful": "no", "reason": "编造"},
                ]
            },
            ensure_ascii=False,
        )
        provider = FakeLlmProvider([*default_provider(seed).responses], review_responses=[review])
        outcome = run(seed, provider)
        assert not outcome.ok
        assert outcome.error_category == "citation_failed"
        assert outcome.semantic_review == "ok"
        assert outcome.summary_path is None

    def test_unfaithful_one_line_omitted(self, tmp_path: Path) -> None:
        """一句话速览同受约束：复核判不忠实 → 省略 one_line（要点保留）。"""
        seed = seed_transcript_resource(tmp_path)
        review = json.dumps(
            {
                "items": [
                    {"key": "p0", "faithful": "yes", "reason": "一致"},
                    {"key": "p1", "faithful": "yes", "reason": "一致"},
                    {"key": "one_line", "faithful": "no", "reason": "速览与要点相反"},
                ]
            },
            ensure_ascii=False,
        )
        provider = FakeLlmProvider([*default_provider(seed).responses], review_responses=[review])
        outcome = run(seed, provider)
        assert outcome.ok
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "一句话摘要未通过证据校验，已省略" in text

    def test_disabled_no_review_call(self, tmp_path: Path) -> None:
        """semantic_review=False：零复核调用，footnote 标未启用。"""
        seed = seed_transcript_resource(tmp_path)
        provider = default_provider(seed)
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            semantic_review=False,
        )
        assert outcome.ok
        assert len(provider.calls) == 2  # 提取 → 整合（无复核）
        assert provider.review_calls == []
        assert outcome.semantic_review is None
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核未启用" in text

    def test_review_llm_error_skipped_points_kept(self, tmp_path: Path) -> None:
        """复核调用失败（LlmError）：跳过 + 如实标注，确定性结论保留
        （复核是增强层，不因它失败作废摘要）。"""
        from siftark.summarize.llm import LlmError

        class _ReviewFails(FakeLlmProvider):
            def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
                if system.startswith("你是摘要忠实性复核器"):
                    self.calls.append((system, user))
                    raise LlmError("upstream_error")
                return super().complete(system, user)

        seed = seed_transcript_resource(tmp_path)
        provider = _ReviewFails([*default_provider(seed).responses])
        outcome = run(seed, provider)
        assert outcome.ok
        assert outcome.semantic_review == "skipped"
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核跳过" in text and "仅经上述确定性校验" in text

    def test_review_unparsed_marked_pending(self, tmp_path: Path) -> None:
        """复核输出不可解析：状态 unparsed（待复核），不据此删点也不冒充
        已复核——footnote 如实标注。"""
        seed = seed_transcript_resource(tmp_path)
        provider = FakeLlmProvider(
            [*default_provider(seed).responses], review_responses=["不是 JSON"]
        )
        outcome = run(seed, provider)
        assert outcome.ok
        assert outcome.semantic_review == "unparsed"
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核输出不可用（待复核）" in text

    def test_legacy_cache_entry_without_review_zero_calls(self, tmp_path: Path) -> None:
        """无复核记录的旧缓存条目：命中后零新调用（不补调），状态如实
        skipped（缓存条目无复核记录），不冒充已复核。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        path = seed.library_root / "cache" / "summaries" / f"{key}.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["semantic_review"]  # 伪造 R03-T10 之前的条目形态
        path.write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
        second = FakeLlmProvider([])
        outcome = run(seed, second)
        assert outcome.ok
        assert second.calls == []
        assert outcome.semantic_review == "skipped"
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核跳过" in text

    def test_cost_calls_counted_and_recorder_invoked(self, tmp_path: Path) -> None:
        """计费计数：生成路径 = 提取+整合+复核（3），cost_recorder 收到
        一次总数；缓存命中 = 0（不调用 recorder）。"""
        seed = seed_transcript_resource(tmp_path)
        recorded: list[int] = []
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=default_provider(seed),
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert outcome.ok
        assert outcome.cost_calls == 3
        assert recorded == [3]
        recorded.clear()
        outcome2 = run(seed, FakeLlmProvider([]))
        assert outcome2.ok and outcome2.cost_calls == 0
        assert recorded == []


class TestLayeredInput:
    """§8 摘要输入预算（60000 字符）：超限分层（heading→各节首块优先）
    并记 input_coverage；未超限全量。"""

    @staticmethod
    def _seed_big(tmp_path: Path):
        """131 块 ≈ 6.5 万字符的文章 capture：块 0=heading，块 1 首节首块
        （带日期供要点引用），尾块带独有标记。"""
        # ~550 字符/块 → 131 块 ≈ 7 万字符（超 §8 预算）
        padding = "部署细节与背景说明。" * 55
        head = "本教程发布于 2026 年 5 月 21 日，面向初学者与运维人员。"
        paragraphs = ["第一章 部署总览", head + padding]
        paragraphs += [f"第 {i} 段内容。" + padding for i in range(2, 130)]
        paragraphs.append("尾段独有标记無月火水木金土。" + padding)
        seed = seed_article_resource(tmp_path, paragraphs=tuple(paragraphs))
        # 块 0 标 heading、块 1-2 同首节（section 路径 JSON）——直接 UPDATE
        seed.conn.execute(
            "UPDATE documents SET kind='heading', section='[\"第一章\"]' "
            "WHERE capture_id=? AND ord=0",
            (seed.capture_id,),
        )
        seed.conn.execute(
            "UPDATE documents SET section='[\"第一章\"]' WHERE capture_id=? AND ord IN (1,2)",
            (seed.capture_id,),
        )
        seed.conn.commit()
        return seed

    def test_over_budget_layers_heading_first(self, tmp_path: Path) -> None:
        from siftark.summarize.pipeline import SUMMARY_INPUT_CHAR_BUDGET

        class _AlwaysPayload(FakeLlmProvider):
            """任何生成调用都返回同一份合法 payload（分层后多批提取的
            简化桩；复核走默认脚本化放行）。"""

            def __init__(self, payload: str) -> None:
                super().__init__([payload])

            def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
                from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

                if system == SYSTEM_SEMANTIC_REVIEW:
                    return super().complete(system, user)
                self.calls.append((system, user))
                return self.responses[0]

        seed = self._seed_big(tmp_path)
        total = seed.conn.execute(
            "SELECT COUNT(*) AS n FROM documents WHERE capture_id=?", (seed.capture_id,)
        ).fetchone()["n"]
        payload = points_payload(
            one_line="教程发布与部署。",
            points=[
                {
                    "point": "教程发布于 2026-05-21。",
                    "doc_id": seed.doc_ids[1],
                    "quote": "本教程发布于 2026 年 5 月 21 日",
                }
            ],
        )
        provider = _AlwaysPayload(payload)
        outcome = run(seed, provider)
        assert outcome.ok
        used, total_blocks, chars = outcome.input_coverage
        assert total_blocks == total
        assert used < total_blocks  # 超预算 → 分层
        assert chars <= SUMMARY_INPUT_CHAR_BUDGET
        extract_user = provider.calls[0][1]
        assert "第一章 部署总览" in extract_user  # heading 优先保留
        assert "本教程发布于 2026 年 5 月 21 日" in extract_user  # 首节首块
        assert "尾段独有标记" not in extract_user  # 预算外尾块不进输入
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert f"输入分层：正文超出摘要输入预算，实际读取 {used}/{total_blocks} 个块" in text
        # 缓存条目（机器侧 sidecar）记录 input_coverage
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        cached = json.loads(
            (seed.library_root / "cache" / "summaries" / f"{key}.json").read_text(encoding="utf-8")
        )
        assert cached["input_coverage"] == {
            "blocks_used": used,
            "total_blocks": total_blocks,
            "chars": chars,
        }

    def test_within_budget_full_coverage_recorded(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)  # 三段小 capture
        outcome = run(seed, default_provider(seed))
        assert outcome.ok
        used, total_blocks, chars = outcome.input_coverage
        assert used == total_blocks == 3
        assert chars > 0
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert f"输入覆盖：读取全部 {total_blocks} 个块" in text


class TestExtractionRevisionCacheKey:
    """缓存键含 extraction revision（R03-T10）：revision 变更自动失效
    重新生成；历史摘要 artifact 不覆盖（新 revision 版本化并存）。"""

    @staticmethod
    def _set_extraction(seed, revision: int) -> None:
        """把该 capture 的 documents 挂到指定 revision 的当前 extraction
        集合（旧集合翻出 current）。"""
        derivation_id = f"der-{revision:04d}-{seed.capture_id[:8]}"
        seed.conn.execute(
            "UPDATE derived_sets SET is_current=0 WHERE capture_id=? AND kind='extraction'",
            (seed.capture_id,),
        )
        seed.conn.execute(
            "INSERT INTO derived_sets (derivation_id, capture_id, kind, revision, is_current) "
            "VALUES (?,?,'extraction',?,1)",
            (derivation_id, seed.capture_id, revision),
        )
        seed.conn.execute(
            "UPDATE documents SET derivation_id=? WHERE capture_id=?",
            (derivation_id, seed.capture_id),
        )
        seed.conn.commit()

    def test_revision_change_invalidates_and_coexists(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        # legacy（无派生集合）：首次生成，summary.md
        first = default_provider(seed)
        assert run(seed, first).ok
        capture_dir = (
            seed.library_root / "objects" / seed.resource_id / "captures" / seed.capture_id
        )
        assert (capture_dir / "summary.md").is_file()
        legacy_key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))

        # revision=1：键变化 → 重新生成；summary.md 已在 → 版本化并存
        self._set_extraction(seed, 1)
        key_rev1 = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        assert key_rev1 != legacy_key
        second = default_provider(seed)
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=second,
            resource_id=seed.resource_id,
        )
        assert outcome.ok
        assert len(second.calls) == 3  # 重新生成（含复核）
        assert outcome.summary_path.endswith("-x1.md")
        assert (capture_dir / "summary.md").is_file()  # 旧摘要不覆盖

        # 同 revision 重跑：命中缓存，零新调用
        third = FakeLlmProvider([])
        assert run(seed, third).ok
        assert third.calls == []

        # revision=2：再次失效；rev1 摘要仍在
        self._set_extraction(seed, 2)
        fourth = default_provider(seed)
        outcome2 = run(seed, fourth)
        assert outcome2.ok
        assert len(fourth.calls) == 3
        assert outcome2.summary_path.endswith("-x2.md")
        assert (capture_dir / "summary.md").is_file()
        rev1_name = [p for p in outcome.summary_path.split("/") if p][-1]
        assert (capture_dir / rev1_name).is_file()  # rev1 摘要并存



# ---------------------------------------------------------------------------
# R03-T10fix：计费计数口径（P1-1）与复核缓存重放指纹护栏（P1-3）
# ---------------------------------------------------------------------------


class TestCostAccountingFix:
    """P1-1：计费=实际发生/尝试的调用；失败/作废路径必落账；闸门前拦截
    （未授权复核）不计——调用从未上线。"""

    def test_void_path_reports_generation_cost(self, tmp_path: Path) -> None:
        """输出不可解析作废：提取+整合已真实付费 → cost_calls=2 且
        recorder 触发（旧口径 0/不触发——失败重试路径漏计）。"""
        seed = seed_transcript_resource(tmp_path)
        recorded: list[int] = []
        provider = FakeLlmProvider(["这不是结构化输出", "仍然不是"])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert not outcome.ok and outcome.error_category == "citation_failed"
        assert outcome.cost_calls == 2
        assert recorded == [2]

    def test_empty_completion_reports_cost(self, tmp_path: Path) -> None:
        seed = seed_transcript_resource(tmp_path)
        recorded: list[int] = []
        provider = FakeLlmProvider([default_provider(seed).responses[0], ""])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert not outcome.ok and outcome.error_category == "empty_completion"
        assert outcome.cost_calls == 2
        assert recorded == [2]

    def test_partial_llm_error_counts_completed_calls(self, tmp_path: Path) -> None:
        """_generate 中途 LlmError（提取成功、整合失败）：已发生/尝试的
        两次调用都落账（成功 1 + 尝试 1=2），失败 Outcome 携带计数。"""
        from siftark.summarize.llm import LlmError

        class _FailOnSecond(FakeLlmProvider):
            def __init__(self, responses: list[str]) -> None:
                super().__init__(responses)
                self._done = 0

            def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
                from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

                if system != SYSTEM_SEMANTIC_REVIEW:
                    self._done += 1
                    if self._done >= 2:
                        raise LlmError("upstream_error")
                return super().complete(system, user)

        seed = seed_transcript_resource(tmp_path)
        recorded: list[int] = []
        provider = _FailOnSecond([default_provider(seed).responses[0], "unused"])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert not outcome.ok and outcome.error_category == "upstream_error"
        assert outcome.cost_calls == 2  # 提取成功 1 + 整合尝试 1
        assert recorded == [2]

    def test_unauthorized_review_not_counted(self, tmp_path: Path) -> None:
        """P1-1①：复核调用被 cloud_processing 闸门拦（HTTP 零请求）——
        跳过不计费；生成两次照计。"""
        from siftark.policy import PermissionDenied

        class _ReviewDenied(FakeLlmProvider):
            def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
                from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

                if system == SYSTEM_SEMANTIC_REVIEW:
                    self.calls.append((system, user))
                    raise PermissionDenied("cloud_processing", "not granted")
                return super().complete(system, user)

        seed = seed_transcript_resource(tmp_path)
        recorded: list[int] = []
        provider = _ReviewDenied([*default_provider(seed).responses])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert outcome.ok
        assert outcome.semantic_review == "skipped"
        assert outcome.cost_calls == 2  # 仅生成；未授权复核不计
        assert recorded == [2]

    def test_review_unfaithful_void_reports_full_cost(self, tmp_path: Path) -> None:
        """复核全删作废：生成 2 + 复核 1 全落账（cost_calls=3）。"""
        seed = seed_transcript_resource(tmp_path)
        review = json.dumps(
            {
                "items": [
                    {"key": "p0", "faithful": "no", "reason": "编造"},
                    {"key": "one_line", "faithful": "no", "reason": "编造"},
                ]
            },
            ensure_ascii=False,
        )
        # 模型输出只给一条要点（全删 → 作废路径）
        payload = points_payload(
            one_line="本期讨论。",
            points=[
                {
                    "point": "利率从 2.5% 降到 2.25%。",
                    "doc_id": seed.doc_ids[0],
                    "quote": "利率从 2.5% 降到 2.25%",
                }
            ],
        )
        recorded: list[int] = []
        provider = FakeLlmProvider([payload, payload], review_responses=[review])
        outcome = summarize_resource(
            seed.conn,
            library_root=seed.library_root,
            policy=seed.policy,
            provider=provider,
            resource_id=seed.resource_id,
            cost_recorder=recorded.append,
        )
        assert not outcome.ok and outcome.error_category == "citation_failed"
        assert any("semantic_review_unfaithful" in d for d in outcome.dropped_points)
        assert outcome.cost_calls == 3
        assert recorded == [3]


class TestReviewReplayDigestGuard:
    """P1-3：复核缓存重放的指纹护栏——存档 ok 判定须与当前存活要点集
    (key, claim) 全文指纹对齐，不符即弃用（skipped，零新调用），绝不把
    旧判定错位挂到新要点上冒充已复核。"""

    def _cache_entry(self, seed):
        key = summary_cache_key(seed.conn, seed.capture_id, FakeLlmProvider([]))
        path = seed.library_root / "cache" / "summaries" / f"{key}.json"
        return path, json.loads(path.read_text(encoding="utf-8"))

    def test_digest_stored_on_generation(self, tmp_path: Path) -> None:
        """正常生成：缓存条目存 item_digest（64 位十六进制），同指纹重放
        命中 ok（零新调用）。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        _path, doc = self._cache_entry(seed)
        digest = doc["semantic_review"]["item_digest"]
        assert isinstance(digest, str) and len(digest) == 64
        second = FakeLlmProvider([])
        outcome = run(seed, second)
        assert outcome.ok and outcome.semantic_review == "ok"
        assert second.calls == []

    def test_tampered_digest_replay_degrades_to_skipped(self, tmp_path: Path) -> None:
        """指纹被伪造/规则演进导致存活集变化 → 重放弃用存量判定：
        skipped（指纹不匹配）、零新调用、确定性结论保留（不冒充已复核）。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        path, doc = self._cache_entry(seed)
        doc["semantic_review"]["item_digest"] = "deadbeef" * 8
        path.write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
        second = FakeLlmProvider([])  # 空响应哨兵：任何调用即 AssertionError
        outcome = run(seed, second)
        assert outcome.ok
        assert second.calls == []  # 零新调用（不补调）
        assert outcome.semantic_review == "skipped"
        text = (seed.capture_dir / Path(outcome.summary_path).name).read_text(encoding="utf-8")
        assert "语义复核跳过" in text
        assert "指纹不匹配" in text

    def test_missing_digest_on_ok_verdicts_rejected(self, tmp_path: Path) -> None:
        """ok 判定缺 item_digest（半旧形态条目）→ 同样弃用（无指纹即无
        对齐证据，不重放）。"""
        seed = seed_transcript_resource(tmp_path)
        assert run(seed, default_provider(seed)).ok
        path, doc = self._cache_entry(seed)
        del doc["semantic_review"]["item_digest"]
        path.write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
        second = FakeLlmProvider([])
        outcome = run(seed, second)
        assert outcome.ok and second.calls == []
        assert outcome.semantic_review == "skipped"
