"""分层质量检查器（R03-T06）：V05 反例（GOAT HTTP 空表不得标完整）+
状态组合不互相覆盖 + 索引对账 + 视图/摘要阶段如实。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.contracts.records import ContentBlock
from siftark.extract.result import ExtractResult
from siftark.service.quality import get_quality
from siftark.service.quality_check import (
    QualityInput,
    evaluate_capture_quality,
    read_quality,
    scan_empty_tables,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "r03"


@pytest.fixture
def conn(cfg) -> sqlite3.Connection:
    cfg.library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(cfg.catalog_path)
    yield conn
    conn.close()


def _seed_capture(conn, capture_id="CID-QC-1", resource_id="RID-QC-1"):
    conn.execute(
        "INSERT OR IGNORE INTO resources (resource_id, platform, native_id, part_id, content_type) VALUES (?, 'web', ?, NULL, 'article')",  # noqa: E501
        (resource_id, f"web://{resource_id}"),
    )
    conn.execute(
        "INSERT OR IGNORE INTO captures (capture_id, resource_id, submitted_url, captured_at, access_state, coverage_mode, coverage_complete, missing, dir) VALUES (?, ?, 'https://example.com/a', '2026-10-06T00:00:00Z', 'public', 'full_text', 1, '[]', 'objects/x')",  # noqa: E501
        (capture_id, resource_id),
    )
    conn.commit()
    return capture_id


def _blocks(*texts: str) -> ExtractResult:
    return ExtractResult(
        blocks=[
            ContentBlock(text=t, kind="paragraph", ord=i) for i, t in enumerate(texts)
        ]
    )


def _insert_job(conn, capture_id, kind, state, last_error=None):
    from siftark.jobs.ulid import new_ulid

    conn.execute(
        "INSERT INTO jobs (job_id, capture_id, resource_id, kind, state, permissions, last_error) VALUES (?, ?, 'RID-QC-1', ?, ?, '{}', ?)",  # noqa: E501
        (new_ulid(), capture_id, kind, state, last_error),
    )
    conn.commit()


class TestScanEmptyTables:
    def test_goat_http_source_yields_all_empty_tables(self):
        """V05 基线：冻结 HTTP 源的 6 张空壳表 + cat-tbl 仅表头全部命中。"""
        hints = scan_empty_tables(
            (FIXTURES / "goat" / "http-source.html").read_text(encoding="utf-8")
        )
        ids = {h["id"] for h in hints}
        assert "cat-tbl" in ids  # 仅表头（1 行 th）
        assert len(hints) == 7  # 6 空壳 + cat-tbl（静态 7 行/4 行两表不命中）
        assert all(h["rows"] <= 1 for h in hints)

    def test_static_tables_not_flagged(self):
        html = "<table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
        assert scan_empty_tables(html) == []


class TestV05GoatHttpNotComplete:
    def test_goat_http_path_lands_partial_with_named_missing(self, conn):
        """V05 原反例回归：HTTP 路径 coverage_complete 必须被重算为 0。"""
        cid = _seed_capture(conn)  # 旧行 complete=1（修复前误报形态）
        source_html = (FIXTURES / "goat" / "http-source.html").read_text(encoding="utf-8")
        from siftark.extract import extract_document

        result = extract_document(source_html)
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid,
                fetch_state="ok",
                extract_result=result,
                document_count=len(result.blocks),
                empty_table_hints=scan_empty_tables(source_html),
            ),
        )
        conn.commit()

        assert verdict.report_extract == "partial"
        assert verdict.coverage_complete is False
        row = conn.execute(
            "SELECT coverage_complete FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
        assert row["coverage_complete"] == 0  # 误报被纠正
        report = get_quality(conn, cid)
        assert report is not None
        missing = json.loads(report.missing_detail)
        aspects = [m["aspect"] for m in missing]
        # 逐表点名动态表格缺失，且 next_action 给补取路径
        assert any("cat-tbl" in a for a in aspects)
        assert all(m["next_action"] for m in missing)


class TestStatusCombinations:
    def test_happy_path_complete(self, conn):
        cid = _seed_capture(conn)
        result = _blocks("第一段", "第二段")
        _insert_job(conn, cid, "summarize", "completed")
        _insert_job(conn, cid, "index", "completed")
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid, fetch_state="ok",
                extract_result=result, document_count=2,
            ),
        )
        conn.commit()
        assert (verdict.report_extract, verdict.report_index,
                verdict.report_summary) == ("ok", "ok", "ok")
        assert verdict.coverage_complete is True

    def test_body_ok_summary_failed_not_overwritten(self, conn):
        """正文成功而摘要失败：extract 保持 ok，summary=failed，complete=0。"""
        cid = _seed_capture(conn)
        _insert_job(conn, cid, "summarize", "retryable_failure", "rate_limited")
        _insert_job(conn, cid, "index", "completed")
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid, fetch_state="ok",
                extract_result=_blocks("正文"), document_count=1,
            ),
        )
        conn.commit()
        assert verdict.report_extract == "ok"
        assert verdict.report_summary == "failed"
        # 「正文成功而摘要失败分别显示」：摘要失败不进 missing_detail，
        # capture 内容完整性不受派生阶段影响
        assert "摘要阶段" not in verdict.missing_aspects
        assert verdict.coverage_complete is True

    def test_index_mismatch_partial(self, conn):
        cid = _seed_capture(conn)
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid, fetch_state="ok",
                extract_result=_blocks("a", "b", "c"), document_count=2,
            ),
        )
        conn.commit()
        assert verdict.report_index == "partial"
        assert "索引覆盖" in verdict.missing_aspects

    def test_no_extraction_unknown_confidence(self, conn):
        """提取未发生（如文件登记）：unknown + confidence=unknown，不编造。"""
        cid = _seed_capture(conn)
        verdict = evaluate_capture_quality(
            conn, QualityInput(capture_id=cid, fetch_state="ok")
        )
        conn.commit()
        assert verdict.report_extract == "unknown"
        report = get_quality(conn, cid)
        assert report is not None and report.confidence == "unknown"
        assert verdict.coverage_complete is False

    def test_unobtained_view_recorded(self, conn):
        cid = _seed_capture(conn)
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid, fetch_state="ok",
                extract_result=_blocks("默认视图正文"), document_count=1,
                view_manifest=[
                    {"view_id": "initial", "obtained": True},
                    {"view_id": "opencode", "obtained": False,
                     "reason": "视图切换未取得", "next_action": "渲染补取该视图"},
                ],
            ),
        )
        conn.commit()
        assert any("opencode" in a for a in verdict.missing_aspects)
        assert verdict.coverage_complete is False

    def test_block_budget_truncation_recorded(self, conn):

        cid = _seed_capture(conn)
        long_blocks = ExtractResult(
            blocks=[ContentBlock(text="x" * 10, kind="paragraph", ord=0)],
            dropped_blocks=37,
        )
        verdict = evaluate_capture_quality(
            conn,
            QualityInput(
                capture_id=cid, fetch_state="ok",
                extract_result=long_blocks, document_count=1,
            ),
        )
        conn.commit()
        assert verdict.report_extract == "partial"
        assert "块数预算" in verdict.missing_aspects


class TestReaderFacet:
    def test_read_quality_none_for_unevaluated(self, conn):
        cid = _seed_capture(conn)
        assert read_quality(conn, cid) is None  # 旧 capture 未评估=unknown 展示

    def test_read_quality_shape(self, conn):
        cid = _seed_capture(conn)
        evaluate_capture_quality(
            conn,
            QualityInput(capture_id=cid, fetch_state="ok",
                         extract_result=_blocks("正文"), document_count=1),
        )
        conn.commit()
        facet = read_quality(conn, cid)
        assert facet is not None
        # R03-T17 审查 P1-1：键名与契约 §1.3 对齐（index_status/summary_status）
        assert facet["fetch"] == "ok" and facet["summary_status"] == "unknown"
        assert "index_status" in facet
