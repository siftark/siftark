"""R02-T03：导入正文索引模块（service/indexing.py）测试。

全部离线：tmp_path 临时库（init_db）、fake embedder（ScriptedProvider 模式，
同 tests/search）、零网络、零真实库根、零凭证。

验收口径（任务卡 + r01-acceptance-map R01-2）：

- HTML/Markdown 正文经 ``write_document_spans`` 落 documents → FTS
  独有正文词命中、长文后半段命中；
- 重复执行（同段序列重写）documents 不增（doc_id 复用）；
- ord 基数 0、空段不占 ord；**P11 教训回归**：同 ord 文本变化绝不复用
  doc_id，重写后按 ord 拼接的全文与新序列逐字一致；
- 向量任务登记（jobs.kind=index）幂等；带 provider 时经 vecindex 执行
  （三预算切批/arena-off 属 vecindex 与 provider 的既有行为，此处只验
  落库与状态机）；
- 存量缺索引 dry-run 清单 + 幂等修复；修复前后原件 SHA256 相同；
  失败输入不污染索引（单条失败不牵连、不写半成品）。

orchestrator / web pipeline 的接线归主控（本卡禁止写这两个文件），此处
对导入路径的断言用与接线完全相同的调用序列模拟（extract_article /
markdown_paragraphs → write_document_spans）。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest

from siftark.adapters.web.extract import extract_article
from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps, FakeEmbeddingProvider
from siftark.search.keyword import search_keyword
from siftark.service.indexing import (
    DocSpan,
    IndexVectorResult,
    RepairReport,
    SpanWriteStats,
    UnknownCapture,
    dry_run_missing_indexes,
    index_capture_vector,
    markdown_paragraphs,
    repair_missing_indexes,
    write_document_spans,
)

DIM = EMBEDDING_DIM


class ScriptedProvider:
    """fake embedder（tests/search ScriptedProvider 模式；未登记文本回退
    sha256 确定向量，防 KeyError）。"""

    def __init__(self, mapping: dict[str, list[float]] | None = None) -> None:
        self._mapping = mapping or {}
        self._fallback = FakeEmbeddingProvider(dim=DIM)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted-test", model_name="hand-made", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self._mapping.get(text) or self._fallback.embed_texts([text])[0] for text in texts]


class ExplodingProvider:
    """一触即炸的 provider（执行失败 → job 落 retryable_failure）。"""

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="boom", model_name="boom-model", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        msg = "simulated embedder failure"
        raise RuntimeError(msg)


# ---------------------------------------------------------------------------
# 夹具与造数
# ---------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def seed_capture(
    c: sqlite3.Connection,
    *,
    resource_id: str = "res-1",
    capture_id: str = "cap-1",
    coverage_mode: str = "full_text",
    adapter: str = "ego_browser",
) -> None:
    """造一行 resources + captures（artifacts/documents 由各测试自便）。"""
    c.execute("BEGIN")
    c.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    c.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, coverage_mode, dir) "
        "VALUES (?, ?, ?, '2026-10-06T00:00:00Z', 'authenticated', ?, ?, ?)",
        (
            capture_id,
            resource_id,
            f"https://example.com/{resource_id}",
            adapter,
            coverage_mode,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    c.commit()


def doc_rows(c: sqlite3.Connection, capture_id: str) -> list[tuple[str, int, str]]:
    return [
        (r["doc_id"], r["ord"], r["text"])
        for r in c.execute(
            "SELECT doc_id, ord, text FROM documents WHERE capture_id=? ORDER BY ord",
            (capture_id,),
        )
    ]


def hit_doc_ids(c: sqlite3.Connection, query: str) -> set[str]:
    outcome = search_keyword(c, query)
    return {h.doc_id for h in outcome.hits if h.doc_id is not None}


# ---------------------------------------------------------------------------
# write_document_spans：契约 §2.2 冻结语义
# ---------------------------------------------------------------------------


class TestWriteDocumentSpans:
    def test_ord_zero_based_and_fts_hit(self, conn):
        seed_capture(conn)
        stats = write_document_spans(
            conn, "cap-1", ["第一段包含独有词青鸾峰。", "第二段正文。", "第三段结尾。"]
        )
        assert isinstance(stats, SpanWriteStats)
        assert stats.spans == 3
        assert stats.written == 3
        assert stats.reused == 0
        assert stats.deleted == 0
        rows = doc_rows(conn, "cap-1")
        assert [r[1] for r in rows] == [0, 1, 2]
        assert all(r[0] for r in rows)  # doc_id 全非空
        # FTS 触发器同步：独有正文词命中（R01-2 反例=documents=0 → 0 命中）
        assert hit_doc_ids(conn, "青鸾峰")

    def test_empty_segments_skipped_without_consuming_ord(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["首段", "", "末段"])
        rows = doc_rows(conn, "cap-1")
        assert [(r[1], r[2]) for r in rows] == [(0, "首段"), (1, "末段")]

    def test_identical_rewrite_is_noop(self, conn):
        """重复执行 documents 不增（验收行：doc_id 复用）。"""
        seed_capture(conn)
        segments = ["段落甲", "段落乙", "段落丙"]
        first = write_document_spans(conn, "cap-1", segments)
        ids_after_first = [r[0] for r in doc_rows(conn, "cap-1")]
        second = write_document_spans(conn, "cap-1", segments)
        assert second.reused == 3
        assert second.written == 0
        assert second.deleted == 0
        assert len(doc_rows(conn, "cap-1")) == 3
        assert [r[0] for r in doc_rows(conn, "cap-1")] == ids_after_first
        assert first.spans == second.spans == 3

    def test_doc_id_reuse_only_when_text_identical(self, conn):
        """doc_id 复用正反测试：仅 (capture_id, ord) 文本逐字未变才保留。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["甲段原文", "乙段原文", "丙段原文"])
        old_ids = {r[1]: r[0] for r in doc_rows(conn, "cap-1")}
        stats = write_document_spans(conn, "cap-1", ["甲段原文", "乙段已改写", "丙段原文"])
        assert stats.reused == 2
        assert stats.written == 1
        assert stats.deleted == 1
        new_rows = doc_rows(conn, "cap-1")
        new_ids = {r[1]: r[0] for r in new_rows}
        assert new_ids[0] == old_ids[0]  # 文本未变 → 复用
        assert new_ids[2] == old_ids[2]
        assert new_ids[1] != old_ids[1]  # 文本变化 → 删除重建（P11）
        assert len(new_rows) == 3
        # 旧文本不再命中、新文本命中（FTS 跟随正文版本）
        assert not hit_doc_ids(conn, "乙段原文")
        assert hit_doc_ids(conn, "乙段已改写")

    def test_p11_ord_collision_fulltext_concatenation(self, conn):
        """P11 教训回归：重写后按 ord 拼接的全文必须与新序列逐字一致。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧一", "旧二", "旧三", "旧四"])
        write_document_spans(conn, "cap-1", ["新一", "新二"])  # 缩短 + 改写
        rows = doc_rows(conn, "cap-1")
        assert "".join(r[2] for r in rows) == "新一新二"
        assert [r[1] for r in rows] == [0, 1]

    def test_replace_shrinks_sequence(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["一", "二", "三"])
        stats = write_document_spans(conn, "cap-1", ["一"])
        assert stats.reused == 1
        assert stats.deleted == 2
        assert len(doc_rows(conn, "cap-1")) == 1

    def test_replace_false_writes_into_empty_capture(self, conn):
        seed_capture(conn)
        stats = write_document_spans(conn, "cap-1", ["只有一段"], replace=False)
        assert stats.written == 1
        assert stats.deleted == 0
        assert len(doc_rows(conn, "cap-1")) == 1

    def test_replace_false_raises_when_spans_exist(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["已有段落"])
        with pytest.raises(ValueError, match="已有检索单元"):
            write_document_spans(conn, "cap-1", ["追加段落"], replace=False)

    def test_timed_spans_written_with_ord(self, conn):
        """转写段（start_ms/end_ms）同通道写入（bilibili/asr 复用形态）。"""
        seed_capture(conn)
        stats = write_document_spans(
            conn,
            "cap-1",
            [
                DocSpan(text="零秒开场白", start_ms=0, end_ms=1500),
                DocSpan(text="第二时间片", start_ms=1500, end_ms=4000),
            ],
        )
        assert stats.written == 2
        rows = conn.execute(
            "SELECT ord, start_ms, end_ms FROM documents WHERE capture_id=? ORDER BY ord",
            ("cap-1",),
        ).fetchall()
        assert [(r["ord"], r["start_ms"], r["end_ms"]) for r in rows] == [
            (0, 0, 1500),
            (1, 1500, 4000),
        ]

    def test_timed_span_text_unchanged_reuses_doc_id(self, conn):
        """时间码定位段同样适用 doc_id 复用规则（文本逐字未变才复用）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", [DocSpan(text="同一句话", start_ms=0, end_ms=100)])
        old_id = doc_rows(conn, "cap-1")[0][0]
        stats = write_document_spans(
            conn, "cap-1", [DocSpan(text="同一句话", start_ms=0, end_ms=100)]
        )
        assert stats.reused == 1
        assert doc_rows(conn, "cap-1")[0][0] == old_id

    def test_legacy_null_ord_and_duplicate_rows_rebuilt(self, conn):
        """历史脏行（NULL ord / 同 (ord,text) 重复行）：无从对位即删除重建，
        不复用、不叠加。"""
        seed_capture(conn)
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES ('doc-null', 'cap-1', NULL, NULL, NULL, '无序历史行')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES ('doc-dup-a', 'cap-1', 0, NULL, NULL, '首段')"
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES ('doc-dup-b', 'cap-1', 0, NULL, NULL, '首段')"
        )
        conn.commit()
        stats = write_document_spans(conn, "cap-1", ["首段", "次段"])
        assert stats.reused == 1  # 同 (ord, text) 三行只复用一条，其余删除
        assert stats.deleted == 2
        assert stats.written == 1
        rows = doc_rows(conn, "cap-1")
        assert [(r[1], r[2]) for r in rows] == [(0, "首段"), (1, "次段")]
        kept_ids = {r[0] for r in rows}
        assert "doc-null" not in kept_ids
        assert kept_ids & {"doc-dup-a", "doc-dup-b"}  # 重复行恰存活一条
        assert len(kept_ids & {"doc-dup-a", "doc-dup-b"}) == 1

    def test_standalone_call_commits(self, tmp_path):
        """独立调用自带事务：不依赖外部 COMMIT。"""
        c = init_db(tmp_path / "catalog.sqlite")
        seed_capture(c, capture_id="cap-s")
        write_document_spans(c, "cap-s", ["独立事务段落"])
        c.close()
        reopened = catalog_connect(tmp_path / "catalog.sqlite")
        assert len(doc_rows(reopened, "cap-s")) == 1
        reopened.close()

    def test_failure_rolls_back_standalone_write(self, conn, monkeypatch):
        """写中途失败 → 事务回滚，documents 零残留（失败输入不污染索引）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["既有段落一", "既有段落二"])
        before = doc_rows(conn, "cap-1")

        import siftark.service.indexing as indexing

        real_ulid = indexing.new_ulid
        calls = {"n": 0}

        def flaky_ulid() -> str:
            calls["n"] += 1
            if calls["n"] == 2:  # 第二条新 INSERT 时炸（第一条删不掉重写行）
                msg = "simulated insert failure"
                raise RuntimeError(msg)
            return real_ulid()

        monkeypatch.setattr(indexing, "new_ulid", flaky_ulid)
        with pytest.raises(RuntimeError, match="simulated insert failure"):
            write_document_spans(conn, "cap-1", ["改写段甲", "改写段乙", "改写段丙"])
        assert doc_rows(conn, "cap-1") == before  # 完整回滚，无半成品

    def test_joins_outer_transaction(self, conn):
        """外层事务内调用：加入外层（不自带 BEGIN/COMMIT），原子性由外层保证。"""
        seed_capture(conn, capture_id="cap-o")
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) VALUES "
            "('cap-o2', 'res-1', 'https://example.com/x', '2026-10-06T00:00:00Z', "
            "'public', 'web', 'full_text', 'objects/res-1/captures/cap-o2')"
        )
        write_document_spans(conn, "cap-o2", ["外层事务段落"])
        assert conn.in_transaction  # 未提前提交外层事务
        conn.rollback()  # 外层回滚 → span 写入一并回滚
        assert len(doc_rows(conn, "cap-o2")) == 0

    def test_unknown_capture_raises(self, conn):
        with pytest.raises(UnknownCapture):
            write_document_spans(conn, "no-such-capture", ["段落"])


# ---------------------------------------------------------------------------
# index_capture_vector：jobs.kind=index 增量任务
# ---------------------------------------------------------------------------


class TestIndexCaptureVector:
    def test_registers_queued_index_job(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["正文一段", "正文二段"])
        result = index_capture_vector(conn, "cap-1")
        assert isinstance(result, IndexVectorResult)
        assert result.registered is True
        assert result.reason is None
        assert result.indexed is None
        row = conn.execute(
            "SELECT resource_id, capture_id, kind, state FROM jobs WHERE job_id=?",
            (result.job_id,),
        ).fetchone()
        assert row["kind"] == "index"
        assert row["state"] == "queued"
        assert row["capture_id"] == "cap-1"
        assert row["resource_id"] == "res-1"

    def test_registration_idempotent_while_active(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["正文"])
        first = index_capture_vector(conn, "cap-1")
        second = index_capture_vector(conn, "cap-1")
        assert second.registered is False
        assert second.reason == "existing_active_job"
        assert second.job_id == first.job_id
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind='index' AND capture_id='cap-1'"
        ).fetchone()["n"]
        assert count == 1  # 不重复登记

    def test_new_job_registered_after_terminal(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["初版正文"])
        first = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert first.state == "completed"
        # 正文改写（新版本）→ 允许再登记新任务（跟随正文版本）
        write_document_spans(conn, "cap-1", ["改写后的正文"])
        second = index_capture_vector(conn, "cap-1")
        assert second.registered is True
        assert second.job_id != first.job_id

    def test_unknown_capture_raises(self, conn):
        with pytest.raises(UnknownCapture):
            index_capture_vector(conn, "no-such-capture")

    def test_no_documents_is_noop(self, conn):
        seed_capture(conn)
        result = index_capture_vector(conn, "cap-1")
        assert result.registered is False
        assert result.reason == "no_documents"
        assert result.job_id is None
        assert conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"] == 0

    def test_execute_with_provider_completes_and_indexes(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["向量索引段落甲", "向量索引段落乙"])
        result = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert result.state == "completed"
        assert result.indexed == 2
        job = conn.execute(
            "SELECT state, last_error FROM jobs WHERE job_id=?", (result.job_id,)
        ).fetchone()
        assert job["state"] == "completed"
        assert job["last_error"] is None
        vec_count = conn.execute(
            "SELECT COUNT(*) AS n FROM vec_docs WHERE doc_id IN "
            "(SELECT doc_id FROM documents WHERE capture_id='cap-1')"
        ).fetchone()["n"]
        assert vec_count == 2

    def test_execute_clears_stale_vectors_of_deleted_spans(self, conn):
        """向量跟随正文版本：改写删除的 doc_id 不在 vec_docs 留尸。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["旧版本段落一", "旧版本段落二"])
        index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        stale_ids = {r[0] for r in doc_rows(conn, "cap-1")}
        write_document_spans(conn, "cap-1", ["新版本段落唯一"])  # 全部重建
        result = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert result.state == "completed"
        remaining = {r["doc_id"] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()}
        assert remaining
        assert not (remaining & stale_ids)
        assert remaining == {r[0] for r in doc_rows(conn, "cap-1")}

    def test_execute_failure_lands_retryable_failure(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["会失败的一段"])
        with pytest.raises(RuntimeError, match="simulated embedder failure"):
            index_capture_vector(conn, "cap-1", provider=ExplodingProvider())
        job = conn.execute(
            "SELECT state, last_error, attempts FROM jobs WHERE kind='index'"
        ).fetchone()
        assert job["state"] == "retryable_failure"
        assert job["last_error"] == "internal_error"
        assert job["attempts"] == 1

    def test_active_nonqueued_job_not_executed(self, conn):
        """既有活跃但非 queued 的任务：如实返回不执行（执行属 runner/重试）。"""
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["正文段落"])
        first = index_capture_vector(conn, "cap-1")
        conn.execute("UPDATE jobs SET state='processing' WHERE job_id=?", (first.job_id,))
        conn.commit()
        result = index_capture_vector(conn, "cap-1", provider=ScriptedProvider())
        assert result.registered is False
        assert result.reason == "existing_active_job"
        assert result.indexed is None


# ---------------------------------------------------------------------------
# markdown_paragraphs：手动导入 MD 的正文切分
# ---------------------------------------------------------------------------


class TestMarkdownParagraphs:
    def test_frontmatter_stripped_and_blank_line_split(self):
        text = (
            "---\n"
            'title: "某文章"\n'
            "author: null\n"
            "---\n"
            "\n"
            "第一段正文，包含\n"
            "内部换行保留。\n"
            "\n"
            "第二段正文。\n"
        )
        assert markdown_paragraphs(text) == [
            "第一段正文，包含\n内部换行保留。",
            "第二段正文。",
        ]

    def test_raw_body_without_frontmatter(self):
        """手动导入的裸 Markdown（无 frontmatter）原样切分。"""
        assert markdown_paragraphs("甲段。\n\n乙段。") == ["甲段。", "乙段。"]

    def test_frontmatter_only_is_empty(self):
        assert markdown_paragraphs('---\ntitle: "空壳"\n---\n') == []

    def test_unclosed_frontmatter_treated_as_body(self):
        """宽容：只有开头 --- 没有闭合线 → 全文当正文（宁多存不丢正文）。"""
        assert markdown_paragraphs("---\n没有闭合的正文\n") == ["---\n没有闭合的正文"]

    def test_bom_and_leading_blank_lines_tolerated(self):
        assert markdown_paragraphs("\ufeff\n\n正文段。\n") == ["正文段。"]


# ---------------------------------------------------------------------------
# 导入路径模拟（R01-2 验收断言；接线后 orchestrator 走同一调用序列）
# ---------------------------------------------------------------------------

_VALID_HTML = """<!DOCTYPE html>
<html><head><title>登录墙后的文章</title></head>
<body><article><h1>登录墙后的文章</h1>
<p>这是用户经 ego-browser 登录态取得的文章正文第一段，包含独有词玄圃芝田，
足够长以便可读性算法定位到这里而不是页脚导航。</p>
<p>第二段正文，包含足够信息量：版本号 v2.3.1 与型号 X-100 都应进入全文归档。</p>
</article></body></html>
"""


class TestImportPathSimulation:
    def test_html_import_body_searchable(self, conn):
        """HTML 导入：extract_article 段落 → 独有正文词 FTS 命中。"""
        seed_capture(conn, capture_id="cap-html")
        article = extract_article(_VALID_HTML, "https://example.com/a")
        assert article is not None and article.paragraphs
        stats = write_document_spans(conn, "cap-html", article.paragraphs)
        assert stats.written >= 2
        hits = hit_doc_ids(conn, "玄圃芝田")
        assert hits
        assert hits <= {r[0] for r in doc_rows(conn, "cap-html")}

    def test_markdown_import_long_tail_searchable(self, conn, tmp_path):
        """MD 导入：长文后半段独有词命中（R01-2 旧行为=documents 0）。"""
        seed_capture(conn, capture_id="cap-md")
        paragraphs = [f"第{i}段常规内容，讨论本地优先知识库的整理方法。" for i in range(1, 40)]
        paragraphs.append("最后一段藏有独有词紫电青霜，必须可以检索到。")
        md_text = "\n\n".join(paragraphs) + "\n"
        f = tmp_path / "saved.md"
        f.write_text(md_text, encoding="utf-8")

        body = markdown_paragraphs(f.read_text(encoding="utf-8"))
        assert len(body) == 40
        stats = write_document_spans(conn, "cap-md", body)
        assert stats.written == 40
        rows = doc_rows(conn, "cap-md")
        assert rows[-1][1] == 39  # 长文末段保序
        assert hit_doc_ids(conn, "紫电青霜")

    def test_repeated_import_documents_stable(self, conn, tmp_path):
        """重复执行（同正文重导）documents 不增、doc_id 稳定。"""
        seed_capture(conn, capture_id="cap-md2")
        md_text = "段落一。\n\n段落二。\n"
        body = markdown_paragraphs(md_text)
        write_document_spans(conn, "cap-md2", body)
        first_ids = [r[0] for r in doc_rows(conn, "cap-md2")]
        stats = write_document_spans(conn, "cap-md2", markdown_paragraphs(md_text))
        assert stats.written == 0
        assert stats.reused == 2
        assert [r[0] for r in doc_rows(conn, "cap-md2")] == first_ids


# ---------------------------------------------------------------------------
# dry_run_missing_indexes / repair_missing_indexes
# ---------------------------------------------------------------------------


@dataclass
class FakeCapture:
    resource_id: str
    capture_id: str
    body: str | None  # None=盘上文件缺失；""=空壳；str=正文
    with_spans: bool = False
    with_source_text: bool = True


def build_library(root: Path, captures: list[FakeCapture]) -> None:
    """造一个最小库：catalog + objects/<rid>/captures/<cid>/source-text.md。"""
    root.mkdir(parents=True, exist_ok=True)
    conn = init_db(root / "catalog.sqlite")
    try:
        for fc in captures:
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id, "
                "content_type) VALUES (?, 'web', ?, NULL, 'article')",
                (fc.resource_id, f"https://example.com/{fc.resource_id}"),
            )
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
                "access_state, adapter, coverage_mode, dir) VALUES "
                "(?, ?, ?, '2026-10-06T00:00:00Z', 'authenticated', 'ego_browser', "
                "'full_text', ?)",
                (
                    fc.capture_id,
                    fc.resource_id,
                    f"https://example.com/{fc.resource_id}",
                    f"objects/{fc.resource_id}/captures/{fc.capture_id}",
                ),
            )
            if fc.with_source_text:
                rel = f"captures/{fc.capture_id}/source-text.md"
                digest = "0" * 64
                if fc.body is not None:
                    p = root / "objects" / fc.resource_id / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    data = fc.body.encode("utf-8")
                    p.write_bytes(data)
                    digest = hashlib.sha256(data).hexdigest()
                conn.execute(
                    "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, "
                    "bytes, sha256) VALUES (?, ?, 'source_text', ?, 'text/markdown', ?, ?)",
                    (f"art-{fc.capture_id}", fc.capture_id, rel, len(fc.body or ""), digest),
                )
            if fc.with_spans:
                for order, para in enumerate(markdown_paragraphs(fc.body or "")):
                    conn.execute(
                        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, "
                        "text) VALUES (?, ?, ?, NULL, NULL, ?)",
                        (f"doc-{fc.capture_id}-{order}", fc.capture_id, order, para),
                    )
            conn.commit()
        conn.commit()
    finally:
        conn.close()


def tree_sha256(root: Path) -> dict[str, str]:
    """**原件**指纹（objects/ 资料包全部文件；catalog.sqlite 是 catalog 行
    不是原件，修复合法写库不计入）。验收：修复前后逐字节一致。"""
    out: dict[str, str] = {}
    objects = root / "objects"
    for p in sorted(objects.rglob("*")) if objects.is_dir() else []:
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


_BODY_A = "存量文章甲的首段，包含独有词云梦泽。\n\n第二段补叙。\n"
_BODY_B = "存量文章乙正文，独有词洞庭波。\n"


class TestDryRunMissingIndexes:
    def test_lists_only_repairable_captures(self, tmp_path):
        root = tmp_path / "lib"
        build_library(
            root,
            [
                FakeCapture("res-a", "cap-a", _BODY_A),  # 缺 documents → 应列出
                FakeCapture("res-b", "cap-b", _BODY_B, with_spans=True),  # 已有 → 不列
                FakeCapture(
                    "res-c", "cap-c", None, with_source_text=False
                ),  # 无正文 artifact → 不列
                FakeCapture("res-d", "cap-d", None),  # 文件缺失 → 列出但不可修
            ],
        )
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            items = dry_run_missing_indexes(root)
        finally:
            conn.close()
        by_capture = {i.capture_id: i for i in items}
        assert set(by_capture) == {"cap-a", "cap-d"}
        ok_item = by_capture["cap-a"]
        assert ok_item.status == "ok"
        assert ok_item.paragraphs == 2
        assert ok_item.artifact_path.is_file()
        assert ok_item.artifact_sha256 == hashlib.sha256(_BODY_A.encode()).hexdigest()
        assert ok_item.coverage_mode == "full_text"
        assert by_capture["cap-d"].status == "file_missing"

    def test_empty_body_listed_as_empty(self, tmp_path):
        root = tmp_path / "lib"
        build_library(root, [FakeCapture("res-e", "cap-e", "---\ntitle: 空壳\n---\n")])
        items = dry_run_missing_indexes(root)
        assert len(items) == 1
        assert items[0].status == "empty_body"
        assert items[0].paragraphs == 0

    def test_missing_catalog_raises(self, tmp_path):
        from siftark.service.indexing import IndexingError

        with pytest.raises(IndexingError, match="catalog_missing"):
            dry_run_missing_indexes(tmp_path / "nonexistent")


class TestRepairMissingIndexes:
    def test_repair_writes_spans_and_registers_index_job(self, tmp_path):
        root = tmp_path / "lib"
        build_library(root, [FakeCapture("res-a", "cap-a", _BODY_A)])
        before = tree_sha256(root)
        report = repair_missing_indexes(root)
        assert isinstance(report, RepairReport)
        assert len(report.repaired) == 1
        outcome = report.repaired[0]
        assert outcome.item.capture_id == "cap-a"
        assert outcome.spans == 2
        # 修复后可检索（R01-2 核心断言）
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            assert hit_doc_ids(conn, "云梦泽")
            job = conn.execute("SELECT kind, state FROM jobs WHERE capture_id='cap-a'").fetchone()
            assert job["kind"] == "index"
            assert job["state"] == "queued"
        finally:
            conn.close()
        assert tree_sha256(root) == before  # 原件不改写（SHA256 相同）

    def test_repair_idempotent(self, tmp_path):
        root = tmp_path / "lib"
        build_library(root, [FakeCapture("res-a", "cap-a", _BODY_A)])
        first = repair_missing_indexes(root)
        assert len(first.repaired) == 1
        second = repair_missing_indexes(root)
        assert second.repaired == ()
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE capture_id='cap-a'"
            ).fetchone()["n"]
            assert count == 2  # 重复执行 documents 不增
            jobs = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE capture_id='cap-a'"
            ).fetchone()["n"]
            assert jobs == 1
        finally:
            conn.close()

    def test_repair_skips_unreadable_and_missing(self, tmp_path):
        root = tmp_path / "lib"
        build_library(
            root,
            [
                FakeCapture("res-a", "cap-a", _BODY_A),
                FakeCapture("res-d", "cap-d", None),  # 文件缺失
            ],
        )
        report = repair_missing_indexes(root)
        assert {o.item.capture_id for o in report.repaired} == {"cap-a"}
        assert {o.item.capture_id for o in report.skipped} == {"cap-d"}
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE capture_id='cap-d'"
            ).fetchone()["n"]
            assert n == 0
        finally:
            conn.close()

    def test_repair_failure_isolated_and_no_partial_writes(self, tmp_path, monkeypatch):
        """单条失败不牵连其余，且失败者零 documents（不污染索引）。"""
        root = tmp_path / "lib"
        build_library(
            root,
            [
                FakeCapture("res-a", "cap-a", _BODY_A),
                FakeCapture("res-b", "cap-b", _BODY_B),
            ],
        )
        import siftark.service.indexing as indexing

        real_write = indexing.write_document_spans

        def flaky_write(conn, capture_id, segments, *, replace=True):
            if capture_id == "cap-a":
                msg = "simulated repair failure"
                raise RuntimeError(msg)
            return real_write(conn, capture_id, segments, replace=replace)

        monkeypatch.setattr(indexing, "write_document_spans", flaky_write)
        report = repair_missing_indexes(root)
        assert len(report.failed) == 1
        assert report.failed[0].item.capture_id == "cap-a"
        assert report.failed[0].reason == "internal_error"
        assert len(report.repaired) == 1
        assert report.repaired[0].item.capture_id == "cap-b"
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM documents WHERE capture_id='cap-a'"
            ).fetchone()["n"]
            assert n == 0
            assert hit_doc_ids(conn, "洞庭波")
        finally:
            conn.close()

    def test_repair_preserves_files_verbatim(self, tmp_path):
        """验收行：修复前后原件 SHA256 相同（含 manifest 等一切盘上文件）。"""
        root = tmp_path / "lib"
        build_library(
            root,
            [FakeCapture("res-a", "cap-a", _BODY_A), FakeCapture("res-b", "cap-b", _BODY_B)],
        )
        (root / "objects" / "res-a" / "manifest.json").write_text("{}", encoding="utf-8")
        before = tree_sha256(root)
        repair_missing_indexes(root)
        assert tree_sha256(root) == before
