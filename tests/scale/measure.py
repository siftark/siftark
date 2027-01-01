"""R03-T23 规模与并发测量（V30）——pytest 可跑，``CLIP_SCALE=1`` 才启用。

测量面（任务简报第 2 条；性能数值**只记录不断言**，正确性断言常规）：

1. 关键词检索 / 混合检索（无真实 embedder：生产 fastembed 模型不加载——
   混合路径用 FakeEmbeddingProvider 确定性向量测 SQL 融合面，如实标注）；
2. 过滤分页（read_api.list_resources 翻到底，断言不漏不重）；
3. 目录读取（reader_nav.outline / read_documents 分页）；
4. 专题（create/add_member/topic_resource_ids/list/details + 专题范围检索）；
5. 选定导出（export.build_bundle 10 资源，含长文 500 块截断面）；
6. 派生索引（indexing.write_blocks 重建一代 + same-basis no-op）；
7. 生产向量路径抽样（index_capture_vector 含全库孤儿清理，3 capture 样本）；
8. 并发注入：双客户端连接并发读写（busy 计数）、StageWorker 双实例抢
   同批 job（断言零重复执行）、owner 崩溃租约过期回收、备份窗行为
   （只读已有实现行为）、分页中插入新资源（consistency 如实核对）。

计时口径：``time.perf_counter_ns``；p50/p95=最近邻法分位数；峰值内存=
``resource.getrusage(RUSAGE_SELF).ru_maxrss`` 差值（macOS 字节、高水位
只增不减——差值 0 = 未推高历史峰值，非零分配）。冷启动=每次重复新开
catalog 连接；已加载=同连接复用（丢弃首次预热）。

SQL 纪律：全部单行字面量 + ``?`` 绑定（无 f-string/拼接 SQL）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from libgen import scale_token

from conftest import SIZES, sample, scale_enabled
from siftark.catalog import connect as catalog_connect
from siftark.contracts import ContentBlock
from siftark.export import build_bundle
from siftark.export.selection import ExportScope
from siftark.jobs import JobQueue, new_ulid
from siftark.jobs.queue import utc_now_iso
from siftark.jobs.states import JobState
from siftark.jobs.worker import StageWorker
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.search.retrieval import search_scoped
from siftark.search.scope import SearchScope
from siftark.search.vecindex import open_vec
from siftark.service import ClipService, LibraryConfig, read_api
from siftark.service import topics as topic_service
from siftark.service.indexing import (
    index_capture_vector,
    summary_input_blocks,
    write_blocks,
)
from siftark.service.read_api import list_resources, read_outline
from siftark.service.reader_nav import DEFAULT_READ_LIMIT

#: 检索测量重复次数（p95 有意义的最低档）
SEARCH_REPEATS = 7

#: 重操作重复次数
HEAVY_REPEATS = 5

#: 门禁：CLIP_SCALE=1 才启用（默认 CI 收集即 skip，不拖 CI）。
#: **函数级**装饰（经 test_scale.py shim 重导出时模块级 pytestmark 不随
#: 函数对象转移，函数级 mark 会转移——两种收集入口同一门禁）。
pytestmark = pytest.mark.skipif(
    not scale_enabled(),
    reason="CLIP_SCALE=1 才启用规模测量（默认不拖 CI）",
)

scale_gate = pytest.mark.skipif(
    not scale_enabled(),
    reason="CLIP_SCALE=1 才启用规模测量（默认不拖 CI）",
)


# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------


class CountingEmbedder(FakeEmbeddingProvider):
    """FakeEmbeddingProvider 的调用计数包装（重复执行断言的探针）。"""

    def __init__(self) -> None:
        super().__init__(dim=1024)
        self.calls: list[int] = []

    def embed_texts(self, texts):  # noqa: ANN001 — 基类签名
        self.calls.append(len(texts))
        return super().embed_texts(texts)


def _open(root: Path) -> sqlite3.Connection:
    return catalog_connect(Path(root) / "catalog.sqlite")


def _resource_index_map(conn: sqlite3.Connection) -> dict[int, str]:
    """一次全表读 → {资源序号: resource_id}（避免逐资源 LIKE 的 O(n²)）。"""
    mapping: dict[int, str] = {}
    for row in conn.execute("SELECT resource_id, native_id FROM resources"):
        native = str(row["native_id"])
        token = native.rsplit("/", 1)[-1]
        if token.startswith("sc") and token[2:].isdigit():
            mapping[int(token[2:])] = str(row["resource_id"])
    return mapping


def _find_resource_id(conn: sqlite3.Connection, i: int) -> str:
    row = conn.execute(
        "SELECT resource_id FROM resources WHERE native_id LIKE ? LIMIT 1",
        (f"%{scale_token(i)}%",),
    ).fetchone()
    assert row is not None, f"资源 {i} 未找到（fixture 漂移）"
    return str(row["resource_id"])


def _find_capture_id(conn: sqlite3.Connection, i: int, *, latest: bool = True) -> str:
    sql = (
        "SELECT c.capture_id AS capture_id FROM captures c JOIN resources r ON r.resource_id = c.resource_id WHERE r.native_id LIKE ? ORDER BY c.captured_at DESC, c.capture_id LIMIT 1"  # noqa: E501
        if latest
        else "SELECT c.capture_id AS capture_id FROM captures c JOIN resources r ON r.resource_id = c.resource_id WHERE r.native_id LIKE ? ORDER BY c.captured_at ASC, c.capture_id LIMIT 1"  # noqa: E501
    )
    row = conn.execute(sql, (f"%{scale_token(i)}%",)).fetchone()
    assert row is not None
    return str(row["capture_id"])


def _record_metrics(stats: dict, keep_returns: int = 0) -> dict:
    """sample() 结果 → 可记录形态（剥掉大对象，保留少量返回值摘要）。"""
    out = {k: v for k, v in stats.items() if k != "_returns"}
    if keep_returns:
        out["returns"] = stats["_returns"][:keep_returns]
    return out


def _insert_resource_and_capture(
    conn: sqlite3.Connection,
    *,
    key: str,
    title: str,
    captured_at: str,
) -> tuple[str, str]:
    """测试内直接造一个资源+capture（单行字面 SQL；调用方管事务）。"""
    rid, cid = new_ulid(), new_ulid()
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title, save_intent) VALUES (?, 'web', ?, NULL, 'article', ?, NULL)",  # noqa: E501
        (rid, f"https://scale.example.com/{key}", title),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, captured_at, access_state, adapter, adapter_revision, coverage_mode, coverage_complete, missing, published_at, dir) VALUES (?, ?, ?, NULL, ?, 'public', 'backfill', 'r03-t23', 'full_text', 1, '[]', NULL, 'articles/fake.md')",  # noqa: E501
        (cid, rid, f"https://scale.example.com/{key}", captured_at),
    )
    return rid, cid


def _insert_index_job(
    conn: sqlite3.Connection, resource_id: str, capture_id: str
) -> str:
    job_id = new_ulid()
    conn.execute(
        "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) VALUES (?, ?, ?, 'index', 'queued', '{}')",  # noqa: E501
        (job_id, resource_id, capture_id),
    )
    return job_id


# ---------------------------------------------------------------------------
# 1. 关键词检索（冷/热分开）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_search_keyword_sizes(size, scale_session):
    root, stats = scale_session.library(size)
    queries = {
        "unique_token": scale_token(7),
        "two_char_word": "索引",
        "code_probe": "scale_probe_7",
        "table_col": "基准=索引",
    }
    correctness: dict[str, object] = {}

    for name, query in queries.items():

        def _cold(q: str = query) -> object:
            conn = _open(root)
            try:
                return search_scoped(conn, q)
            finally:
                conn.close()

        cold = sample(_cold, repeats=SEARCH_REPEATS)
        scale_session.record(f"search_keyword/{size}/{name}/cold", _record_metrics(cold))
        first = cold["_returns"][0]
        correctness[f"{name}_total_cold"] = first.total
        correctness[f"{name}_mode"] = first.mode

    conn = _open(root)
    try:
        for name, query in queries.items():
            search_scoped(conn, query)  # 预热
            warm = sample(
                lambda q=query: search_scoped(conn, q), repeats=SEARCH_REPEATS, warm=True
            )
            scale_session.record(f"search_keyword/{size}/{name}/warm", _record_metrics(warm))
            correctness[f"{name}_total_warm"] = warm["_returns"][-1].total
    finally:
        conn.close()

    # 正确性断言（常规跑）：唯一 token 召回且命中带 doc_id；两字词走 LIKE
    # 通道（mode=like）非零；代码/表格列可检索。
    assert correctness["unique_token_total_cold"] >= 1, correctness
    assert correctness["two_char_word_mode"] == "like", correctness
    assert correctness["two_char_word_total_cold"] >= 1, correctness
    assert correctness["code_probe_total_cold"] >= 1, correctness
    assert correctness["table_col_total_cold"] >= 1, correctness

    conn = _open(root)
    try:
        outcome = search_scoped(conn, scale_token(7))
        assert outcome.hits and all(h.doc_id for h in outcome.hits)
    finally:
        conn.close()
    scale_session.record(
        f"search_keyword/{size}/library_shape", {"documents": stats.documents}
    )


# ---------------------------------------------------------------------------
# 2. 混合检索（FakeEmbedder——SQL 融合路径；真实模型未加载，如实标注）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_search_hybrid_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    provider = CountingEmbedder()
    conn = _open(root)
    try:
        open_vec(conn)
        search_scoped(conn, "索引", embedder=provider)  # 预热
        warm = sample(
            lambda: search_scoped(conn, "索引", embedder=provider),
            repeats=SEARCH_REPEATS,
            warm=True,
        )
        scale_session.record(f"search_hybrid/{size}/warm", _record_metrics(warm))
        outcome = warm["_returns"][-1]
        # 正确性：fake 向量无语义，但 keyword 通道仍应带回命中且不降级为
        # keyword_only(no_embedder)（embedder 已注入、vec 表已挂载）。
        assert outcome.total >= 1
        assert outcome.mode != "keyword_only(no_embedder)", outcome.mode
    finally:
        conn.close()

    def _cold() -> object:
        conn = _open(root)
        try:
            open_vec(conn)
            return search_scoped(conn, "索引", embedder=CountingEmbedder())
        finally:
            conn.close()

    cold = sample(_cold, repeats=SEARCH_REPEATS)
    scale_session.record(
        f"search_hybrid/{size}/cold",
        {
            **_record_metrics(cold),
            "note": "fake-embedder（SQL 融合路径），真实嵌入模型未加载",
        },
    )
    assert cold["_returns"][0].total >= 1


# ---------------------------------------------------------------------------
# 3. 过滤分页（翻到底 + 不漏不重）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_list_resources_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    filters = {"platform": ("web",)}

    def _first_page() -> object:
        conn = _open(root)
        try:
            return list_resources(conn, limit=50, filters=filters)
        finally:
            conn.close()

    cold = sample(_first_page, repeats=HEAVY_REPEATS)
    scale_session.record(f"list_resources/{size}/first_page_cold", _record_metrics(cold))

    conn = _open(root)
    try:
        list_resources(conn, limit=50, filters=filters)  # 预热
        warm = sample(
            lambda: list_resources(conn, limit=50, filters=filters),
            repeats=HEAVY_REPEATS,
            warm=True,
        )
        scale_session.record(f"list_resources/{size}/first_page_warm", _record_metrics(warm))
        page1 = warm["_returns"][-1]

        # 续页（带 cursor）单页成本
        if page1.next_cursor is not None:
            cursor = page1.next_cursor
            warm2 = sample(
                lambda: list_resources(conn, cursor=cursor, limit=50, filters=filters),
                repeats=HEAVY_REPEATS,
                warm=True,
            )
            scale_session.record(
                f"list_resources/{size}/second_page_cursor", _record_metrics(warm2)
            )

        # 翻到底：不漏不重（正确性断言常规跑）
        t0 = time.perf_counter_ns()
        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = list_resources(conn, cursor=cursor, limit=50, filters=filters)
            seen.extend(item.resource_id for item in page.items)
            pages += 1
            if page.next_cursor is None:
                walk_total = page.total
                break
            cursor = page.next_cursor
        walk_seconds = (time.perf_counter_ns() - t0) / 1e9
        scale_session.record(
            f"list_resources/{size}/walk_all",
            {"seconds": round(walk_seconds, 6), "pages": pages, "items": len(seen)},
        )
        assert len(seen) == len(set(seen)), "分页出现重复资源"
        assert walk_total == len(seen), f"分页漏项：total={walk_total} walked={len(seen)}"
        # 与 SQL 直计对账（同过滤语义：platform=web 且未软移除）
        sql_n = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM resources r WHERE r.platform = 'web' AND NOT EXISTS (SELECT 1 FROM resource_user_state s WHERE s.resource_id = r.resource_id AND s.removed_at IS NOT NULL)"  # noqa: E501
            ).fetchone()["n"]
        )
        assert sql_n == len(seen), f"分页与 SQL 计数不符：{sql_n} != {len(seen)}"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. 目录读取 + 正文分页（长文 500+ 段）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_outline_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    conn = _open(root)
    try:
        cap = _find_capture_id(conn, 7)
        rid = _find_resource_id(conn, 7)

        outline_sample = sample(
            lambda: read_outline(conn, rid, capture_id=cap), repeats=HEAVY_REPEATS
        )
        scale_session.record(f"outline/{size}/long_article", _record_metrics(outline_sample))
        first = outline_sample["_returns"][0]
        assert first.flat_blocks_count >= 500, first.flat_blocks_count

        # 正文分页翻到底（默认 20 块/页）——长文完整可读
        t0 = time.perf_counter_ns()
        blocks = 0
        cursor = None
        pages = 0
        while True:
            page = read_api.read_documents(conn, rid, cap, cursor=cursor, limit=DEFAULT_READ_LIMIT)
            blocks += len(page.blocks)
            pages += 1
            if not page.next_cursor:
                break
            cursor = page.next_cursor
        read_all = (time.perf_counter_ns() - t0) / 1e9
        scale_session.record(
            f"read_documents/{size}/long_article_walk",
            {"seconds": round(read_all, 6), "blocks": blocks, "pages": pages},
        )
        assert blocks >= 500
        page_sample = sample(
            lambda: read_api.read_documents(conn, rid, cap, limit=DEFAULT_READ_LIMIT),
            repeats=HEAVY_REPEATS,
            warm=True,
        )
        scale_session.record(f"read_documents/{size}/first_page", _record_metrics(page_sample))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. 专题（建 + 全量加成员 + 范围清单 + 列表/详情 + 专题范围检索）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_topics_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    conn = _open(root)
    try:
        index_map = _resource_index_map(conn)
        assert len(index_map) >= size - 1  # 并发测试可能已加资源；此处取全量
        conn.execute("BEGIN")
        topic = topic_service.create_topic(
            conn, title=f"规模测量专题-{size}", description="R03-T23 测量专用"
        )
        t0 = time.perf_counter_ns()
        for i in range(size):
            topic_service.add_member(conn, topic.topic_id, index_map[i], reason=f"测量成员{i}")
        conn.commit()
        add_all = (time.perf_counter_ns() - t0) / 1e9
        scale_session.record(
            f"topics/{size}/add_member_all", {"seconds": round(add_all, 6), "members": size}
        )

        ids_sample = sample(
            lambda: topic_service.topic_resource_ids(conn, topic.topic_id),
            repeats=SEARCH_REPEATS,
            warm=True,
        )
        scale_session.record(f"topics/{size}/resource_ids", _record_metrics(ids_sample))
        got = ids_sample["_returns"][-1]
        expected_active = size - sum(1 for i in range(size) if i % 20 == 11)
        assert len(got) == expected_active, f"专题清单与软移除口径不符：{len(got)}"

        details_sample = sample(
            lambda: topic_service.topic_details(conn, topic.topic_id),
            repeats=HEAVY_REPEATS,
            warm=True,
        )
        scale_session.record(f"topics/{size}/details", _record_metrics(details_sample))
        listing_sample = sample(
            lambda: topic_service.list_topics(conn),
            repeats=HEAVY_REPEATS,
            warm=True,
        )
        scale_session.record(f"topics/{size}/list", _record_metrics(listing_sample))

        # 专题范围检索：成员内 token 可召回（正确性常规断言）
        member_token = scale_token(0)
        scoped = search_scoped(conn, member_token, scope=SearchScope(topic_id=topic.topic_id))
        assert scoped.total >= 1, "专题范围内 token 未召回"
        scale_session.record(
            f"topics/{size}/scoped_search",
            {"query": member_token, "total": scoped.total, "mode": scoped.mode},
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. 选定导出（10 资源，含长文）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_export_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    conn = _open(root)
    try:
        targets = [_find_resource_id(conn, i) for i in range(1, 11)]
        scope = ExportScope(resource_ids=targets)
        now = "2026-10-06T12:00:00.000Z"

        def _bundle() -> object:
            return build_bundle(
                conn,
                scope,
                library_root=root,
                include_summary=True,
                include_blocks=True,
                cite_blocks=True,
                now=now,
            )

        export_sample = sample(_bundle, repeats=HEAVY_REPEATS, warm=True)
        scale_session.record(f"export/{size}/bundle_10", _record_metrics(export_sample))
        bundle = export_sample["_returns"][0]
        assert bundle.scope.count == 10
        assert bundle.items, "导出为空"
        long_cap = _find_capture_id(conn, 7)
        long_item = next(
            (it for it in bundle.items if it.capture_id == long_cap),
            None,
        )
        assert long_item is not None, "长文资源未进导出"
        assert long_item.origin_blocks, "长文导出零块"
        scale_session.record(
            f"export/{size}/shape",
            {
                "items": len(bundle.items),
                "long_item_blocks": len(long_item.origin_blocks),
                "missing": len(bundle.missing_report),
            },
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. 派生索引：write_blocks 重建一代 + same-basis no-op（正确性常规断言）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_write_blocks_rebuild_sizes(size, scale_session):
    root, _stats = scale_session.library(size)
    conn = _open(root)
    try:
        cap = _find_capture_id(conn, 7)

        def _current_blocks() -> list[ContentBlock]:
            rows = summary_input_blocks(conn, cap)
            blocks = []
            for row in rows:
                section = tuple(json.loads(row["section"])) if row["section"] else ()
                meta = json.loads(row["meta"]) if row["meta"] else {}
                blocks.append(
                    ContentBlock(
                        text=row["text"],
                        kind=row["kind"] or "paragraph",
                        origin=row["origin"] or "source",
                        section=section,
                        anchor=row["anchor"],
                        ord=int(row["ord"] or 0),
                        start_ms=row["start_ms"],
                        end_ms=row["end_ms"],
                        meta=meta,
                    )
                )
            return blocks

        base_blocks = _current_blocks()
        assert len(base_blocks) >= 500

        durations: list[float] = []
        reused_counts: list[int] = []
        for k in range(HEAVY_REPEATS):
            mutated = list(base_blocks)
            last = mutated[-1]
            mutated[-1] = ContentBlock(
                text=last.text + f"（重建 {k}）",
                kind=last.kind,
                origin=last.origin,
                section=last.section,
                anchor=last.anchor,
                ord=last.ord,
                meta=dict(last.meta),
            )
            t0 = time.perf_counter_ns()
            conn.execute("BEGIN")
            try:
                stats_k = write_blocks(conn, cap, mutated, basis=f"rebuild-{k}")
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            durations.append((time.perf_counter_ns() - t0) / 1e9)
            assert stats_k.blocks == len(mutated)
            assert stats_k.no_op is False
            # doc_id 复用正确性：560+ 块只动最后 1 块 → written == 1
            assert stats_k.written == 1, stats_k
            reused_counts.append(stats_k.reused)
        ordered = sorted(durations)
        scale_session.record(
            f"write_blocks/{size}/rebuild_generation",
            {
                "n": HEAVY_REPEATS,
                "p50": round(ordered[len(ordered) // 2], 6),
                "p95": round(ordered[-1], 6),
                "blocks": len(base_blocks),
                "reused": reused_counts[-1],
            },
        )

        # same-basis 短路：同内容 + 同 basis 二跑 = no-op（零写入零翻转）
        conn.execute("BEGIN")
        stats_same = write_blocks(conn, cap, _current_blocks(), basis="rebuild-final")
        conn.commit()
        conn.execute("BEGIN")
        stats_noop = write_blocks(conn, cap, _current_blocks(), basis="rebuild-final")
        conn.commit()
        assert stats_same.no_op is False and stats_noop.no_op is True, (
            f"same-basis 短路失效：{stats_same} / {stats_noop}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 8. 生产向量路径抽样（index_capture_vector：全库孤儿清理成本样本）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_measure_index_capture_vector_sample_sizes(size, scale_session):
    root, stats = scale_session.library(size)
    conn = _open(root)
    provider = CountingEmbedder()
    try:
        targets = {
            "small": _find_capture_id(conn, 1),
            "two_gen_current": _find_capture_id(conn, 3),
            "long_article": _find_capture_id(conn, 7),
        }
        per_capture: dict[str, float] = {}
        for name, cap in targets.items():
            t0 = time.perf_counter_ns()
            result = index_capture_vector(conn, cap, provider=provider)
            per_capture[name] = round((time.perf_counter_ns() - t0) / 1e9, 6)
            assert result.state == "completed", result
        vec_rows = int(
            conn.execute("SELECT COUNT(*) AS n FROM vec_docs").fetchone()["n"]
        )
        scale_session.record(
            f"index_capture_vector/{size}/sample",
            {
                "per_capture_seconds": per_capture,
                "vec_rows_total": vec_rows,
                "library_documents": stats.documents,
                "note": "含全库孤儿/历史向量清理（DELETE ... NOT IN 全量子查询）",
            },
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 9. 分页中修改（独立小库，不污染共享库）
# ---------------------------------------------------------------------------


@scale_gate
def test_pagination_mid_modify_consistency(scale_session, tmp_path):
    from libgen import build_scale_library

    root = tmp_path / "lib-midmodify"
    root.mkdir()
    build_scale_library(root, 50)
    conn = _open(root)
    try:
        filters = {"platform": ("web",)}
        page1 = list_resources(conn, limit=10, filters=filters)
        assert page1.next_cursor is not None
        # 翻页过程中插入新资源（updated_at 最新 → 排到队首，后续行整体下移）
        conn.execute("BEGIN")
        rid, cid = _insert_resource_and_capture(
            conn,
            key="midmodify-insert",
            title="插入的新资源",
            captured_at="2026-12-31T00:00:00.000Z",
        )
        conn.commit()
        page2 = list_resources(conn, cursor=page1.next_cursor, limit=10, filters=filters)
        # 如实核对：插入使锚位漂移 → consistency='shifted'（不报错、不冒充一致）
        assert page2.consistency in (None, "shifted"), page2.consistency
        scale_session.record(
            "pagination_mid_modify/list_resources",
            {"consistency": page2.consistency, "expectation": "shifted"},
        )

        # 检索续页同理：多命中查询（两字词）翻页中途补一条可命中新块
        s1 = search_scoped(conn, "索引")
        if s1.next_cursor is not None:
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text, kind, origin, section, anchor, meta, derivation_id) VALUES (?, ?, 5, NULL, NULL, ?, 'paragraph', 'source', NULL, NULL, NULL, NULL)",  # noqa: E501
                (new_ulid(), cid, "补段：索引写入观测的新增命中。"),
            )
            conn.commit()
            s2 = search_scoped(conn, "索引", cursor=s1.next_cursor)
            assert s2.consistency in (None, "shifted"), s2.consistency
            scale_session.record(
                "pagination_mid_modify/search_scoped", {"consistency": s2.consistency}
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 10. 双客户端并发读写（rollback-journal 的 busy 行为，如实记录）
# ---------------------------------------------------------------------------


@scale_gate
def test_concurrent_two_clients(scale_session):
    size = 500
    root, _stats = scale_session.library(size)
    stop = threading.Event()
    report: dict[str, int] = {
        "writer_busy": 0,
        "reader_busy": 0,
        "writer_rows": 0,
        "reader_iterations": 0,
        "reader_errors": 0,
    }
    lock = threading.Lock()

    def _bump(key: str) -> None:
        with lock:
            report[key] += 1

    def _writer() -> None:
        conn = _open(root)
        try:
            for k in range(50):
                try:
                    conn.execute("BEGIN")
                    rid, cid = _insert_resource_and_capture(
                        conn,
                        key=f"conc-{k}",
                        title=f"并发写入{k}",
                        captured_at="2026-10-06T02:00:00.000Z",
                    )
                    for p in range(3):
                        conn.execute(
                            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text, kind, origin, section, anchor, meta, derivation_id) VALUES (?, ?, ?, NULL, NULL, ?, 'paragraph', 'source', NULL, NULL, NULL, NULL)",  # noqa: E501
                            (new_ulid(), cid, p, f"并发样本段{p}：检索并发写入观测。"),
                        )
                    conn.commit()
                    _bump("writer_rows")
                except sqlite3.OperationalError as exc:
                    conn.rollback()
                    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                        _bump("writer_busy")
                    else:
                        raise
        finally:
            conn.close()
            stop.set()

    def _reader() -> None:
        conn = _open(root)
        try:
            while not stop.is_set():
                try:
                    search_scoped(conn, "并发")
                    list_resources(conn, limit=50, filters={"platform": ("web",)})
                    _bump("reader_iterations")
                except sqlite3.OperationalError as exc:
                    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                        _bump("reader_busy")
                    else:
                        _bump("reader_errors")
                        raise
        finally:
            conn.close()

    t0 = time.perf_counter_ns()
    wt = threading.Thread(target=_writer, name="scale-writer")
    rt = threading.Thread(target=_reader, name="scale-reader", daemon=True)
    wt.start()
    rt.start()
    wt.join(timeout=120)
    rt.join(timeout=10)
    elapsed = (time.perf_counter_ns() - t0) / 1e9
    assert not wt.is_alive(), "写线程未在 120s 内完成（疑似死锁）"
    assert report["writer_rows"] == 50, report
    assert report["reader_errors"] == 0, report

    conn = _open(root)
    try:
        n = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM resources WHERE native_id LIKE '%scale.example.com/conc-%'"  # noqa: E501
            ).fetchone()["n"]
        )
        assert n == 50, f"并发写丢失：{n}"
    finally:
        conn.close()
    scale_session.record(
        "concurrency/two_clients",
        {**report, "wall_seconds": round(elapsed, 3), "size": size},
    )


# ---------------------------------------------------------------------------
# 11. StageWorker 双实例抢同批 job（claim 原子性：零重复执行）
# ---------------------------------------------------------------------------


def _pick_small_captures(conn: sqlite3.Connection, n: int) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT c.capture_id AS capture_id, c.resource_id AS resource_id FROM captures c WHERE (SELECT COUNT(*) FROM documents d WHERE d.capture_id = c.capture_id) <= 50 ORDER BY c.captured_at LIMIT ?",  # noqa: E501
        (n,),
    ).fetchall()
    assert len(rows) == n
    return rows


@scale_gate
def test_worker_dual_instance_no_duplicate(scale_session):
    size = 50
    root, _stats = scale_session.library(size)
    svc = ClipService(LibraryConfig(library_root=Path(root)))
    conn = _open(root)
    job_ids: list[str] = []
    try:
        rows = _pick_small_captures(conn, 12)
        conn.execute("BEGIN")
        for row in rows:
            job_ids.append(_insert_index_job(conn, str(row["resource_id"]), str(row["capture_id"])))
        conn.commit()
    finally:
        conn.close()

    embedder = CountingEmbedder()
    events: list = []
    events_lock = threading.Lock()
    thread_errors: dict[str, str] = {}

    def _collect(event) -> None:
        with events_lock:
            events.append(event)

    w1 = StageWorker(
        svc, embedder=embedder, owner="w-dual-1", lease_seconds=60.0, on_event=_collect
    )
    w2 = StageWorker(
        svc, embedder=embedder, owner="w-dual-2", lease_seconds=60.0, on_event=_collect
    )
    barrier = threading.Barrier(2)

    def _run(worker: StageWorker, tag: str) -> None:
        try:
            barrier.wait(timeout=10)
            worker.run_once(limit=16)
        except Exception as exc:  # noqa: BLE001 — 如实记录线程内异常（测量面）
            thread_errors[tag] = f"{type(exc).__name__}: {exc}"

    t1 = threading.Thread(target=_run, args=(w1, "w1"), name="scale-w1")
    t2 = threading.Thread(target=_run, args=(w2, "w2"), name="scale-w2")
    t0 = time.perf_counter_ns()
    t1.start()
    t2.start()
    t1.join(timeout=120)
    t2.join(timeout=120)
    elapsed = (time.perf_counter_ns() - t0) / 1e9
    assert not t1.is_alive() and not t2.is_alive(), "worker 线程未退出（疑似死锁）"

    # 竞争线程若因锁重试耗尽而中断，主线程补跑清空剩余 job——
    # 零重复执行断言与「线程是否被 busy 杀死」的观测分开（后者是测量发现）
    for _ in range(4):
        more = w1.run_once(limit=16)
        if not any(e.outcome not in ("waiting_auth", "waiting_embedder") for e in more):
            break

    with events_lock:
        collected = list(events)
    completed = [e for e in collected if e.outcome == "completed"]
    done_ids = [e.job_id for e in completed]
    # Preserve contention facts before assertions, including a failed run.
    conn = _open(root)
    try:
        states = [
            dict(conn.execute(
                "SELECT job_id, state, attempts, owner, last_error FROM jobs WHERE job_id=?",
                (job_id,),
            ).fetchone())
            for job_id in job_ids
        ]
    finally:
        conn.close()
    scale_session.record(
        "concurrency/worker_dual_diagnostic",
        {
            "job_states": states,
            "events": [[e.job_id, e.outcome, e.detail] for e in collected],
            "thread_errors": thread_errors or None,
            "embedding_calls": embedder.calls,
        },
    )
    assert sorted(done_ids) == sorted(job_ids), (
        f"完成集合与入队集合不符：done={len(done_ids)} jobs={len(job_ids)}"
    )
    assert len(done_ids) == len(set(done_ids)), "同一 job 被双实例重复执行"
    # 嵌入调用计数 = 执行次数（每 capture 单批）：12 job 恰 12 次执行
    assert len(embedder.calls) == 12, f"embed 调用 {len(embedder.calls)} != 12（重复执行）"

    conn = _open(root)
    try:
        for job_id in job_ids:
            row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            assert row is not None and str(row["state"]) == "completed", row
    finally:
        conn.close()
    scale_session.record(
        "concurrency/worker_dual_claim",
        {
            "jobs": 12,
            "completed_events": len(completed),
            "duplicate_executions": 0,
            "thread_errors": thread_errors or None,
            "wall_seconds": round(elapsed, 3),
        },
    )
    # 测量记录（不断言）：锁重试耗尽杀死 worker 线程是待主控修复的发现，
    # 不在本卡拦绿——零重复/零死锁才是本断言面。
    if thread_errors:
        print(f"[T23 finding] worker 线程被锁重试耗尽中断：{thread_errors}")


# ---------------------------------------------------------------------------
# 12. owner 崩溃 → 租约过期回收（queued 夺取 + 状态机中段恢复）
# ---------------------------------------------------------------------------


@scale_gate
def test_worker_crash_lease_recovery(scale_session):
    size = 50
    root, _stats = scale_session.library(size)
    svc = ClipService(LibraryConfig(library_root=Path(root)))
    conn = _open(root)
    job_ids: list[str] = []
    try:
        rows = _pick_small_captures(conn, 2)
        conn.execute("BEGIN")
        for row in rows:
            job_ids.append(_insert_index_job(conn, str(row["resource_id"]), str(row["capture_id"])))
        conn.commit()

        # 崩溃模拟：认领后推进到 processing 中段、租约极短 → owner 消失
        queue = JobQueue(conn, svc.engine)
        claimed = queue.claim("index", "w-crashed", lease_seconds=0.05, now=utc_now_iso())
        assert claimed is not None
        assert claimed.job_id in job_ids
        queue.transition(claimed.job_id, JobState.PROBING)
        queue.transition(claimed.job_id, JobState.METADATA_SAVED)
        queue.transition(claimed.job_id, JobState.PROCESSING)
        # 不 release、不落终态 —— 模拟进程退出
    finally:
        conn.close()

    time.sleep(0.12)  # 租约过期

    embedder = CountingEmbedder()
    w2 = StageWorker(svc, embedder=embedder, owner="w-recover", lease_seconds=60.0)
    events = w2.run_once(limit=8)
    outcomes = [(e.job_id, e.outcome) for e in events]
    recovered = [e for e in events if e.outcome == "recovered"]
    assert recovered, f"崩溃 job 未被恢复扫描捡起：{outcomes}"
    assert len(embedder.calls) == 2, f"执行次数 {len(embedder.calls)} != 2（重复执行）"

    conn = _open(root)
    try:
        for job_id in job_ids:
            row = conn.execute("SELECT state FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            assert row is not None and str(row["state"]) == "completed", row
    finally:
        conn.close()
    scale_session.record(
        "concurrency/crash_lease_recovery",
        {"events": outcomes, "duplicate_executions": 0, "final": "completed"},
    )


# ---------------------------------------------------------------------------
# 13. 备份窗行为（只读已有实现行为，如实记录）
# ---------------------------------------------------------------------------


@scale_gate
def test_backup_window_behavior(scale_session):
    size = 50
    root, _stats = scale_session.library(size)
    svc = ClipService(LibraryConfig(library_root=Path(root)))

    # 基线读：窗未开时立即可读
    t0 = time.perf_counter_ns()
    with svc.catalog_connection() as conn:
        n = int(conn.execute("SELECT COUNT(*) AS n FROM resources").fetchone()["n"])
    baseline_ms = (time.perf_counter_ns() - t0) / 1e6
    assert n >= size

    # 窗内新会话等待，窗结束放行
    svc.begin_backup_window()
    result: dict[str, float] = {}

    def _blocked_read() -> None:
        t1 = time.perf_counter_ns()
        with svc.catalog_connection() as conn:
            conn.execute("SELECT COUNT(*) AS n FROM resources").fetchone()
        result["wait_ms"] = (time.perf_counter_ns() - t1) / 1e6

    thread = threading.Thread(target=_blocked_read, name="scale-window-read")
    thread.start()
    time.sleep(0.3)
    svc.end_backup_window()
    thread.join(timeout=10)
    assert not thread.is_alive(), "窗已关但读会话未放行"
    assert result["wait_ms"] >= 250, result

    # 窗开启方等待在飞会话退出
    window_ms: dict[str, float] = {}

    def _open_window() -> None:
        t2 = time.perf_counter_ns()
        svc.begin_backup_window(drain_timeout=5.0)
        window_ms["drain_ms"] = (time.perf_counter_ns() - t2) / 1e6

    opener = threading.Thread(target=_open_window, name="scale-window-open")
    with svc.catalog_connection() as conn:
        conn.execute("SELECT COUNT(*) AS n FROM resources").fetchone()
        opener.start()
        time.sleep(0.3)
    # with 退出 = 在飞会话退出 → begin_window 应立即返回
    opener.join(timeout=10)
    assert not opener.is_alive(), "begin_window 未在在飞会话退出后返回"
    assert window_ms["drain_ms"] >= 250, window_ms
    svc.end_backup_window()

    scale_session.record(
        "concurrency/backup_window",
        {
            "baseline_read_ms": round(baseline_ms, 3),
            "blocked_read_wait_ms": round(result["wait_ms"], 3),
            "begin_window_drain_ms": round(window_ms["drain_ms"], 3),
            "note": "WriteCoordinator 为进程内协调；跨进程备份窗不在其范围（src docstring 如实声明）",  # noqa: E501
        },
    )


# ---------------------------------------------------------------------------
# 14. 规模下的范围正确性（软移除/历史版本/token 召回）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", SIZES)
@scale_gate
def test_scope_correctness_at_scale(size, scale_session):
    root, _stats = scale_session.library(size)
    conn = _open(root)
    try:
        removed_i = 11  # i%20==11 → 软移除样本
        two_gen_i = 3  # i%5==3 → 两代差分样本
        if size <= removed_i or size <= two_gen_i:
            pytest.skip("档位小于样本序号")
        removed_token = scale_token(removed_i)
        current = search_scoped(conn, removed_token)
        assert current.total == 0, "软移除资源进入默认范围"
        with_removed = search_scoped(conn, removed_token, scope=SearchScope(removed=True))
        assert with_removed.total >= 1, "removed=True 未找回软移除资源"

        gen_token = scale_token(two_gen_i)
        cur = search_scoped(conn, gen_token)
        hist = search_scoped(conn, gen_token, scope=SearchScope(history=True))
        assert cur.total >= 1
        assert hist.total >= cur.total, "历史范围应 ≥ 当前范围命中"
        scale_session.record(
            f"scope_correctness/{size}",
            {
                "removed_default": current.total,
                "removed_explicit": with_removed.total,
                "two_gen_current": cur.total,
                "two_gen_history": hist.total,
            },
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 收尾：会话测量结果汇总打印（人工核对 + evidence 素材）
# ---------------------------------------------------------------------------


@scale_gate
def test_zzz_summary_dump(scale_session, scale_libs):
    """最后跑：把会话结果打成可读汇总（结果已由 scale_session 记录）。"""
    lines = ["=== R03-T23 scale session summary ==="]
    for size, (_root, stats) in sorted(scale_session.libs.items()):
        lines.append(f"lib {size}: {stats.as_dict()}")
    for key in sorted(scale_session.results["measures"]):
        lines.append(f"{key}: {scale_session.results['measures'][key][-1]}")
    print("\n".join(lines))
