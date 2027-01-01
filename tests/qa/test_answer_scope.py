"""QA 证据范围测试（R03-T08，V13 QA 半边）：证据绝不来自已移除资源。

frozen bug 基线（acceptance-matrix V13）：ask_library 直调 search_hybrid
绕过移除过滤 → 8/8 证据全部来自已移除。修复后：默认范围（排除软移除、
仅当前集合）下 QA 证据 0 条来自已移除；显式 removed 范围仍可取证；
同一 scope 下 QA 证据与 search_scoped 命中同范围（全入口同出口）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from qa_support import FakeLlm

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.qa.answer import ask_library
from siftark.search.retrieval import search_scoped
from siftark.search.scope import SearchScope
from siftark.service import organize

MARKER = "QA范围证据独有词"


def _seed(conn: sqlite3.Connection, resource_id: str, text: str, captured_at: str) -> str:
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir) VALUES (?, ?, ?, ?, 'public', 'full_text',"
        " 'objects/fake')",
        (f"cap{resource_id}", resource_id, f"https://example.com/{resource_id}", captured_at),
    )
    doc_id = new_ulid()
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, 0, NULL, NULL, ?)",
        (doc_id, f"cap{resource_id}", text),
    )
    return doc_id


@pytest.fixture
def pool(tmp_path: Path) -> tuple[sqlite3.Connection, set[str], set[str]]:
    """8 资源证据池（probes V13 配方缩样）：搜索命中前 6 移除，剩 2 有效。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    for i in range(8):
        _seed(conn, f"resQAS{i:04d}", f"{MARKER}第{i}号资源证据段落。", "2026-10-04T00:00:00Z")
    conn.commit()
    removed = {f"resQAS{i:04d}" for i in range(6)}
    for rid in sorted(removed):
        organize.soft_remove(conn, rid)
    return conn, removed, {f"resQAS{i:04d}" for i in range(6, 8)}


class TestQaEvidenceScope:
    def test_evidence_excludes_removed(self, pool) -> None:
        """V13 QA 核心：frozen bug 8/8 证据来自已移除 → 修复后 0 条。"""
        conn, removed, live = pool
        outcome = ask_library(conn, MARKER, llm=None)
        assert outcome.evidence, "剩余 2 条有效资源应可作证据"
        got = {span.resource_id for span in outcome.evidence}
        assert got == live
        assert got.isdisjoint(removed)

    def test_no_evidence_when_all_removed_honest(self, tmp_path: Path) -> None:
        """全部命中已移除：明确「无命中」文案，不放宽范围凑答案。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _seed(conn, "resQASALL1", f"{MARKER}全移除样本。", "2026-10-04T00:00:00Z")
        conn.commit()
        organize.soft_remove(conn, "resQASALL1")
        outcome = ask_library(conn, MARKER, llm=FakeLlm("不该出现 [来源1]。"))
        assert outcome.evidence == ()
        assert outcome.answer_md is None
        assert "本地库无命中" in outcome.next_action

    def test_explicit_removed_scope_still_collects(self, pool) -> None:
        """范围开关不丢数据：显式 removed=True → 已移除资源也可取证
        （每资源 ≤2 段、总量 limit_spans 内，含已移除）。"""
        conn, removed, live = pool
        outcome = ask_library(conn, MARKER, llm=None, scope=SearchScope(removed=True))
        got = {span.resource_id for span in outcome.evidence}
        assert got == removed | live

    def test_answer_generation_with_clean_evidence(self, pool) -> None:
        """fake LLM 全链：证据干净（0 已移除）时回答可生成且通过校验。"""
        conn, _removed, live = pool
        llm = FakeLlm(f"与{MARKER}相关的要点见证据 [来源1] [来源2]。")
        outcome = ask_library(conn, MARKER, llm=llm)
        assert outcome.answer_md is not None
        assert outcome.error_category is None
        assert {span.resource_id for span in outcome.evidence} == live
        assert len(llm.calls) == 1

    def test_default_excludes_history_evidence(self, tmp_path: Path) -> None:
        """当前集合默认：旧 capture 文本不作证；history=True 才可取证。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        _seed(conn, "resQAHIST01", "QAHIST历史版本证据句", "2026-10-01T00:00:00Z")
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir) VALUES ('capQAHIST02', 'resQAHIST01',"
            " 'https://example.com/h2', '2026-10-02T00:00:00Z', 'public', 'full_text',"
            " 'objects/fake')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, 'capQAHIST02', 0, NULL, NULL, 'QAHIST当前版本证据句')",
            (new_ulid(),),
        )
        conn.commit()
        default = ask_library(conn, "QAHIST历史版本证据句", llm=None)
        assert default.evidence == ()
        assert "本地库无命中" in default.next_action
        historical = ask_library(
            conn, "QAHIST历史版本证据句", llm=None, scope=SearchScope(history=True)
        )
        assert [span.doc_id for span in historical.evidence]

    def test_qa_same_scope_as_search_exit(self, pool) -> None:
        """全入口同范围：同一 scope 下，QA 证据资源集 == 统一出口命中的
        正文命中资源集（qa/answer 不再自建第二条检索路径）。"""
        conn, removed, live = pool
        scope = SearchScope(removed=True)
        retrieval = search_scoped(conn, MARKER, scope, limit=8)
        body_resources = {h.resource_id for h in retrieval.hits if h.doc_id is not None}
        outcome = ask_library(conn, MARKER, llm=None, scope=scope)
        assert {span.resource_id for span in outcome.evidence} == body_resources
        assert removed | live == body_resources

    def test_scope_passthrough_restriction(self, pool) -> None:
        """scope 透传可收窄：平台过滤在 QA 证据上同样生效（不越范围取证）。"""
        conn, _removed, live = pool
        # 把一条有效资源改成 bilibili 平台
        target = sorted(live)[0]
        conn.execute(
            "UPDATE resources SET platform='bilibili' WHERE resource_id=?", (target,)
        )
        conn.commit()
        outcome = ask_library(
            conn, MARKER, llm=None, scope=SearchScope(platforms=("bilibili",))
        )
        assert {span.resource_id for span in outcome.evidence} == {target}
