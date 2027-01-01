"""检索统一出口验收测试（R03-T08）：V13 移除候选 / V14 联合过滤 / V15
向量降级与受控补候选 / V19 有界分页。

全部 SQL 直造 tmp 库（fixture 审计推荐形态——比 MockTransport 稳）；
FTS 触发器活（init_db 到 v5）。冻结反例基线见
``tests/fixtures/r03/acceptance-matrix.json`` 的 V13/V14/V15/V19 行。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.search import vecindex
from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingCaps
from siftark.search.hybrid import search_hybrid
from siftark.search.keyword import search_keyword
from siftark.search.retrieval import (
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    BadCursorError,
    ScopeMismatchError,
    search_scoped,
)
from siftark.search.scope import SearchScope, scope_from_legacy, scope_hash
from siftark.service import organize

DIM = EMBEDDING_DIM


# ---------------------------------------------------------------------------
# 造库 helpers（SQL 直造；FTS 触发器随 init_db 就位）
# ---------------------------------------------------------------------------


def _seed_doc(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    capture_id: str,
    text: str,
    ord: int = 0,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    captured_at: str = "2026-10-04T00:00:00Z",
    origin: str | None = None,
) -> str:
    """造一个 resource + capture + 单 doc，返回 doc_id。

    origin 经独立 UPDATE 写入（v2 老库没有该列——只有显式给 origin 的
    用例才写，且那些用例都在 v5 库上）。
    """
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
        " VALUES (?, ?, ?, NULL, ?, ?)",
        (resource_id, platform, f"https://example.com/{resource_id}", content_type, title),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir) VALUES (?, ?, ?, ?, 'public', 'full_text',"
        " 'objects/fake')",
        (capture_id, resource_id, f"https://example.com/{resource_id}", captured_at),
    )
    doc_id = new_ulid()
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, ?, NULL, NULL, ?)",
        (doc_id, capture_id, ord, text),
    )
    if origin is not None:
        conn.execute(
            "UPDATE documents SET origin = ? WHERE doc_id = ?",
            (origin, doc_id),
        )
    return doc_id


def _seed_extra_capture_doc(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    capture_id: str,
    text: str,
    ord: int = 0,
    captured_at: str = "2026-10-05T00:00:00Z",
) -> str:
    """给既有 resource 追加一个 capture + 单 doc（多 capture 历史场景）。"""
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir) VALUES (?, ?, ?, ?, 'public', 'full_text',"
        " 'objects/fake')",
        (capture_id, resource_id, f"https://example.com/{capture_id}", captured_at),
    )
    doc_id = new_ulid()
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, ?, NULL, NULL, ?)",
        (doc_id, capture_id, ord, text),
    )
    return doc_id


def _rids(conn: sqlite3.Connection, query: str, scope: SearchScope) -> set[str]:
    """search_scoped 命中的 resource_id 集（断言压缩用）。"""
    return {h.resource_id for h in search_scoped(conn, query, scope).hits}


def _add_tag(conn: sqlite3.Connection, resource_id: str, tag: str) -> None:
    conn.execute(
        "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES (?, ?, 'tag', ?)",
        (new_ulid(), resource_id, tag),
    )


def seed_v13_pool(
    conn: sqlite3.Connection, n: int = 55, marker: str = "V13候选池独有词"
) -> list[str]:
    """probes 同款候选池：n 个资源各 1 capture + 1 doc，全部含 marker。

    文本完全一致（仅资源序号进 resources.title，不进 documents）——FTS
    bm25 全并列，引擎按 resource_id/ord/doc_id 稳定排序，前后两次检索
    顺序一致（先取前 50 再移除的复现前提）。
    """
    ids: list[str] = []
    for i in range(n):
        ids.append(
            _seed_doc(
                conn,
                resource_id=f"resV13{i:04d}",
                capture_id=f"capV13{i:04d}",
                text=f"{marker}共享正文段落。",
            )
        )
    conn.commit()
    return ids


class _Scripted:
    """所有文本映射同一向量（等距 KNN——过滤语义全由 scope SQL 决定）。"""

    def embed_query(self, text: str) -> list[float]:
        return self._vec()

    def embed_texts(self, texts):
        return [self._vec() for _ in texts]

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted", model_name="scope-test", dim=DIM)

    @staticmethod
    def _vec() -> list[float]:
        return [1.0] + [0.0] * (DIM - 1)


class _TwoZone:
    """双区 embedder：含 ``LIVE`` 的文本 → 远向量，其余 → 与查询同向量。

    受控补候选测试的核心道具：已移除候选占据 KNN 前排（距离 0），
    有效候选在后排（距离 >0）——「取前 N → 过滤 → 空」的反例形态。
    """

    _near = [1.0] + [0.0] * (DIM - 1)
    _far = [2.0] + [0.0] * (DIM - 1)

    def embed_query(self, text: str) -> list[float]:
        return self._near

    def embed_texts(self, texts):
        return [self._far if "LIVE" in text else self._near for text in texts]

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="two-zone", model_name="zone-test", dim=DIM)


# ---------------------------------------------------------------------------
# V13：55 条命中前 50 已移除 → 剩 5 条全部可找回
# ---------------------------------------------------------------------------


class TestV13RemovedCandidates:
    @pytest.fixture
    def pool(self, tmp_path: Path) -> sqlite3.Connection:
        conn = init_db(tmp_path / "catalog.sqlite")
        seed_v13_pool(conn)
        return conn

    def test_frozen_bug_baseline_at_engine_level(self, pool) -> None:
        """基线复现：未接 scope 的引擎路径截断后才计数——hits=50、total=55
        （frozen bug 的前半：候选生成前不过滤，总命中被 50 上限遮蔽）。"""
        legacy = search_keyword(pool, "V13候选池独有词")
        assert len(legacy.hits) == 50 and legacy.total == 55
        removed_before = {h.resource_id for h in legacy.hits[:50]}
        for rid in sorted(removed_before):
            organize.soft_remove(pool, rid)
        # 旧行为（orchestrator 截断后过滤的反例在服务层；引擎层即此形态）：
        # 引擎默认上限 50 仍先取满已移除候选
        still = search_keyword(pool, "V13候选池独有词")
        assert len(still.hits) == 50
        assert {h.resource_id for h in still.hits} == removed_before

    def test_scoped_search_recovers_remaining_five(self, pool) -> None:
        """V13 核心：默认 scope（排除软移除）先移除前 50 再搜 → hits=5、
        total=5、全部来自剩余资源（候选生成前过滤，不再被移除候选挤掉）。"""
        legacy = search_keyword(pool, "V13候选池独有词")
        removed = {h.resource_id for h in legacy.hits[:50]}
        for rid in sorted(removed):
            organize.soft_remove(pool, rid)
        outcome = search_scoped(pool, "V13候选池独有词")
        assert outcome.total == 5
        assert len(outcome.hits) == 5
        got = {h.resource_id for h in outcome.hits}
        assert got == {f"resV13{i:04d}" for i in range(50, 55)}
        assert got.isdisjoint(removed)

    def test_explicit_removed_scope_loses_nothing(self, pool) -> None:
        """范围开关不丢数据：scope(removed=True) 显式含已移除 → 55 条
        全部可搜到（分页前总数 55，默认页 20 条 + 可续页读完）。"""
        legacy = search_keyword(pool, "V13候选池独有词")
        removed = {h.resource_id for h in legacy.hits[:50]}
        for rid in sorted(removed):
            organize.soft_remove(pool, rid)
        outcome = search_scoped(pool, "V13候选池独有词", SearchScope(removed=True))
        assert outcome.total == 55
        assert outcome.next_cursor is not None
        # 翻页读完 == 全量（首页 + 续页，V19 联动断言）
        seen: list[str] = [h.resource_id for h in outcome.hits]
        cursor = outcome.next_cursor
        while True:
            page = search_scoped(
                pool, "V13候选池独有词", SearchScope(removed=True), limit=40, cursor=cursor
            )
            seen.extend(h.resource_id for h in page.hits)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert len(seen) == 55 and set(seen) == (
            removed | {f"resV13{i:04d}" for i in range(50, 55)}
        )

    def test_restore_returns_hits(self, pool) -> None:
        """恢复（restore）后自动回到默认范围——稀疏行投影无独立状态可失同步。"""
        legacy = search_keyword(pool, "V13候选池独有词")
        removed = sorted({h.resource_id for h in legacy.hits[:50]})[:1]
        organize.soft_remove(pool, removed[0])
        assert search_scoped(pool, "V13候选池独有词").total == 54
        organize.restore(pool, removed[0])
        assert search_scoped(pool, "V13候选池独有词").total == 55


# ---------------------------------------------------------------------------
# V14：多 capture / 历史 / 标签 / 读状态 / 专题 / origins 联合过滤
# ---------------------------------------------------------------------------


@pytest.fixture
def combo(tmp_path: Path) -> dict:
    """V14 联合过滤语料（公共 marker=「样本正文」，FTS 连续子串全命中）：

    - r1（web/article，未读，标签「甲」）：旧 capture 历史句 + 新 capture
      当前句；专题 T1 成员；
    - r2（bilibili/video，已读，标签「乙」）：视频句；专题 T2 成员；
    - r3（web/article）：正文句，**软移除**；专题 T1 成员；
    - r4（web/article）：正文句 origin='asr'；r5：正文句 origin=NULL（source）；
    - r6：仅元数据（标题含 marker，无 documents）。
    """
    conn = init_db(tmp_path / "catalog.sqlite")
    doc_old = _seed_doc(
        conn,
        resource_id="resV14R1OLD",
        capture_id="capV14R1C1",
        text="V14历史版本独有句",
        captured_at="2026-10-01T00:00:00Z",
        title="V14甲资源",
    )
    doc_new = _seed_extra_capture_doc(
        conn,
        resource_id="resV14R1OLD",
        capture_id="capV14R1C2",
        text="V14当前版本样本正文句",
        captured_at="2026-10-02T00:00:00Z",
    )
    _add_tag(conn, "resV14R1OLD", "甲")
    doc_r2 = _seed_doc(
        conn,
        resource_id="resV14R2NEW",
        capture_id="capV14R2C1",
        text="V14北极狐视频样本正文句",
        platform="bilibili",
        content_type="video",
        captured_at="2026-10-02T00:00:00Z",
    )
    _add_tag(conn, "resV14R2NEW", "乙")
    organize.set_read_status(conn, "resV14R2NEW", "read")
    doc_r3 = _seed_doc(
        conn, resource_id="resV14R3RM", capture_id="capV14R3C1", text="V14已移除样本正文句"
    )
    organize.soft_remove(conn, "resV14R3RM")
    doc_r4 = _seed_doc(
        conn,
        resource_id="resV14R4ASR",
        capture_id="capV14R4C1",
        text="V14转写样本正文句",
        origin="asr",
    )
    doc_r5 = _seed_doc(
        conn,
        resource_id="resV14R5SRC",
        capture_id="capV14R5C1",
        text="V14来源样本正文句",
        origin=None,
    )
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
        " VALUES ('resV14R6META', 'web', 'https://example.com/m', NULL, 'article',"
        " 'V14仅元数据样本')"
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir) VALUES ('capV14R6C1', 'resV14R6META',"
        " 'https://example.com/m', '2026-10-02T00:00:00Z', 'public', 'metadata_only',"
        " 'objects/fake')"
    )
    for topic_id in ("topV14T1", "topV14T2"):
        conn.execute(
            "INSERT INTO topics (topic_id, title) VALUES (?, ?)",
            (topic_id, f"专题{topic_id}"),
        )
    for topic_id, member in (
        ("topV14T1", "resV14R1OLD"),
        ("topV14T1", "resV14R3RM"),
        ("topV14T2", "resV14R2NEW"),
    ):
        conn.execute(
            "INSERT INTO topic_members (topic_id, resource_id) VALUES (?, ?)",
            (topic_id, member),
        )
    conn.commit()
    return {
        "conn": conn,
        "doc_old": doc_old,
        "doc_new": doc_new,
        "doc_r2": doc_r2,
        "doc_r3": doc_r3,
        "doc_r4": doc_r4,
        "doc_r5": doc_r5,
    }


class TestV14CombinedFilters:
    def test_default_excludes_history_and_removed(self, combo) -> None:
        conn = combo["conn"]
        outcome = search_scoped(conn, "历史版本独有句")
        assert outcome.total == 0  # 旧 capture 默认不可见
        outcome = search_scoped(conn, "已移除样本正文")
        assert outcome.total == 0  # 软移除默认不可见
        outcome = search_scoped(conn, "当前版本样本正文")
        assert [h.doc_id for h in outcome.hits] == [combo["doc_new"]]

    def test_history_scope_finds_old_capture(self, combo) -> None:
        outcome = search_scoped(combo["conn"], "历史版本独有句", SearchScope(history=True))
        assert [h.doc_id for h in outcome.hits] == [combo["doc_old"]]

    def test_capture_pin_reads_pinned_capture(self, combo) -> None:
        """显式 capture_id：允许读非最新 capture（隐含 history 对该 capture 开放）。"""
        outcome = search_scoped(
            combo["conn"],
            "历史版本独有句",
            SearchScope(capture_id="capV14R1C1"),
        )
        assert [h.doc_id for h in outcome.hits] == [combo["doc_old"]]
        # 钉在新 capture 则历史句不可见（capture 过滤 + 该 capture 内无此句）
        outcome = search_scoped(
            combo["conn"], "历史版本独有句", SearchScope(capture_id="capV14R1C2")
        )
        assert outcome.total == 0

    def test_topic_scope(self, combo) -> None:
        conn = combo["conn"]
        base = {h.resource_id for h in search_scoped(conn, "样本正文").hits}
        assert base == {"resV14R1OLD", "resV14R2NEW", "resV14R4ASR", "resV14R5SRC"}
        # T1 = r1 + r3（r3 已移除 → 默认只剩 r1）
        outcome = search_scoped(conn, "样本正文", SearchScope(topic_id="topV14T1"))
        assert {h.resource_id for h in outcome.hits} == {"resV14R1OLD"}
        # 显式含已移除 → r1 + r3
        outcome = search_scoped(
            conn, "样本正文", SearchScope(topic_id="topV14T1", removed=True)
        )
        assert {h.resource_id for h in outcome.hits} == {"resV14R1OLD", "resV14R3RM"}
        # T2 = r2（bilibili 视频）
        outcome = search_scoped(conn, "样本正文", SearchScope(topic_id="topV14T2"))
        assert {h.resource_id for h in outcome.hits} == {"resV14R2NEW"}
        # 不存在的专题 → 空结果（如实，不放宽范围凑答案）
        assert search_scoped(conn, "样本正文", SearchScope(topic_id="topNONE")).total == 0

    def test_tags_read_status_platform_content_type(self, combo) -> None:
        conn = combo["conn"]
        assert _rids(conn, "样本正文", SearchScope(tags=("甲",))) == {"resV14R1OLD"}
        assert _rids(conn, "样本正文", SearchScope(tags=("乙",))) == {"resV14R2NEW"}
        # 多标签 AND：同时要甲和乙 → 无资源满足
        assert search_scoped(conn, "样本正文", SearchScope(tags=("甲", "乙"))).total == 0
        assert _rids(conn, "样本正文", SearchScope(read_status="read")) == {"resV14R2NEW"}
        assert _rids(conn, "样本正文", SearchScope(read_status="unread")) == {
            "resV14R1OLD", "resV14R4ASR", "resV14R5SRC",
        }
        assert _rids(conn, "样本正文", SearchScope(platforms=("bilibili",))) == {"resV14R2NEW"}
        assert _rids(conn, "样本正文", SearchScope(content_types=("video",))) == {"resV14R2NEW"}
        # 组合：bilibili + 已读 + 标签乙 → r2
        combined = SearchScope(platforms=("bilibili",), read_status="read", tags=("乙",))
        assert _rids(conn, "样本正文", combined) == {"resV14R2NEW"}

    def test_origins_null_is_source_and_metadata_gate(self, combo) -> None:
        conn = combo["conn"]
        # origins 只收 asr：仅 r4 命中
        outcome = search_scoped(conn, "样本正文", SearchScope(origins=("asr",)))
        assert {h.resource_id for h in outcome.hits} == {"resV14R4ASR"}
        # origins 只收 source：NULL 行按 source 对待（r1 新句/r2/r5）
        outcome = search_scoped(conn, "样本正文", SearchScope(origins=("source",)))
        assert {h.resource_id for h in outcome.hits} == {
            "resV14R1OLD", "resV14R2NEW", "resV14R5SRC",
        }
        # 多来源并集
        outcome = search_scoped(conn, "样本正文", SearchScope(origins=("source", "asr")))
        assert {h.resource_id for h in outcome.hits} == {
            "resV14R1OLD", "resV14R2NEW", "resV14R4ASR", "resV14R5SRC",
        }
        # 来源元数据通道路由（R03-T09 假门重构）：标题属 source 归属——
        # 默认范围可命中（r6 无正文）；origins={source} 保留；origins 只收
        # 个人元数据（user_note/user_title）时不出现来源元数据命中
        outcome = search_scoped(conn, "仅元数据样本")
        assert outcome.total == 1 and outcome.hits[0].channel == "metadata"
        assert outcome.hits[0].origin == "source"
        outcome = search_scoped(conn, "仅元数据样本", SearchScope(origins=("source",)))
        assert outcome.total == 1  # T08 假门已废止：source 归属通道保留
        outcome = search_scoped(
            conn, "仅元数据样本", SearchScope(origins=("user_note", "user_title"))
        )
        assert outcome.total == 0  # 个人元数据范围不含来源元数据命中

    def test_metadata_channel_respects_removal(self, combo) -> None:
        """元数据命中也走资源级 scope（软移除默认不可见——V13 元数据半边）。"""
        conn = combo["conn"]
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title)"
            " VALUES ('resV14R7RMETA', 'web', 'https://example.com/rm', NULL, 'article',"
            " 'V14已移除标题样本')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir) VALUES ('capV14R7C1', 'resV14R7RMETA',"
            " 'https://example.com/rm', '2026-10-02T00:00:00Z', 'public', 'metadata_only',"
            " 'objects/fake')"
        )
        conn.commit()
        organize.soft_remove(conn, "resV14R7RMETA")
        assert search_scoped(conn, "已移除标题样本").total == 0
        assert search_scoped(conn, "已移除标题样本", SearchScope(removed=True)).total == 1

    def test_engine_rejects_scope_with_legacy_params(self, combo) -> None:
        """scope 与旧 filters/include_history 互斥（显式报错不静默取舍）。"""
        conn = combo["conn"]
        with pytest.raises(ValueError, match="scope 与 filters"):
            search_keyword(conn, "样本正文", filters={"platform": "web"}, scope=SearchScope())
        with pytest.raises(ValueError, match="scope 与 include_history"):
            search_keyword(conn, "样本正文", include_history=True, scope=SearchScope())
        with pytest.raises(ValueError, match="scope 与 filters"):
            search_hybrid(
                conn, "样本正文", embedder=None, filters={"platform": "web"}, scope=SearchScope()
            )

    def test_legacy_filters_equivalent_to_scope(self, combo) -> None:
        """旧 platform/content_type filters 兼容：scope_from_legacy 映射后
        与旧路径结果一致（接线期行为不回归）。"""
        conn = combo["conn"]
        legacy = search_keyword(conn, "样本正文", filters={"platform": "bilibili"})
        scoped = search_scoped(conn, "样本正文", scope_from_legacy({"platform": "bilibili"}))
        assert [h.doc_id for h in scoped.hits] == [h.doc_id for h in legacy.hits]
        assert scoped.total == legacy.total == 1




# ---------------------------------------------------------------------------
# V15：向量待建/单条失败降级 + 受控补候选（不因向量缺省丢正文命中）
# ---------------------------------------------------------------------------


class TestV15VectorDegradeAndBackfill:
    def test_vec_table_missing_keyword_still_works(self, tmp_path: Path) -> None:
        """vec_docs 不存在（v3 迁移时无 sqlite-vec 被跳过的现代库形态——
        v5 库上 DROP vec_docs 忠实复现查询时点状态；scope 片段依赖 v4/v5
        表，未迁移旧版库不在 R03 检索支持面内）：scope 检索降级
        keyword_only(vec_table_missing)，正文命中不丢、mode 诚实（scope
        不因降级扩散）。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            conn.execute("DROP TABLE vec_docs")
            conn.commit()
            _seed_doc(
                conn, resource_id="resV15A001", capture_id="capV15A001", text="V15量子入门正文段落"
            )
            outcome = search_scoped(conn, "V15量子入门正文段落", embedder=_Scripted())
            assert outcome.mode == "keyword_only(vec_table_missing)"
            assert [h.doc_id for h in outcome.hits]
        finally:
            conn.close()

    def test_no_embedder_keyword_only(self, tmp_path: Path) -> None:
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_doc(
                conn, resource_id="resV15A002", capture_id="capV15A002", text="V15量子入门正文段落"
            )
            outcome = search_scoped(conn, "V15量子入门正文段落")
            assert outcome.mode == "fts"
            assert len(outcome.hits) == 1
        finally:
            conn.close()

    def test_embedder_exception_degrades_sanitized(self, tmp_path: Path) -> None:
        class Exploding(_Scripted):
            def embed_texts(self, texts):
                raise RuntimeError("boom with secret payload")

        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_doc(
                conn, resource_id="resV15A003", capture_id="capV15A003", text="V15量子入门正文段落"
            )
            outcome = search_scoped(conn, "V15量子入门正文段落", embedder=Exploding())
            assert outcome.mode.startswith("keyword_only(vec_query_failed")
            assert "RuntimeError" in outcome.mode and "boom" not in outcome.mode
            assert len(outcome.hits) == 1  # 正文命中不因向量失败丢失
        finally:
            conn.close()

    def test_controlled_backfill_beats_removed_vector_wall(self, tmp_path: Path) -> None:
        """受控补候选核心反例：50 个已移除候选占据 KNN 前排（默认 top_k=40
        全被移除候选占满），5 个有效候选在后排——继续取→过滤→耗尽，
        **不得**取前 40 过滤后返回空。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            vecindex.load_vec_extension(conn)
        except Exception:
            pytest.skip("本环境无 sqlite-vec（降级路径已在别处覆盖）")
        vecindex.ensure_vec_table(conn)
        live_docs: list[str] = []
        for i in range(50):
            _seed_doc(
                conn,
                resource_id=f"resV15RM{i:04d}",
                capture_id=f"capV15RM{i:04d}",
                text=f"已移除区样本，{i:04d} 号，填充。",
            )
        for i in range(5):
            live_docs.append(
                _seed_doc(
                    conn,
                    resource_id=f"resV15LV{i:04d}",
                    capture_id=f"capV15LV{i:04d}",
                    text=f"LIVE 保留区样本，{i:04d} 号，填充。",
                )
            )
        conn.commit()
        written = vecindex.index_documents(conn, _TwoZone())
        assert written == 55
        for i in range(50):
            organize.soft_remove(conn, f"resV15RM{i:04d}")
        # 查询词与正文无关键词重叠（纯向量通道）；等距同区向量 → KNN 顺序由
        # vec0 稳定给出：移除区（距离 0）全部排在保留区（距离 >0）之前
        outcome = search_scoped(conn, "完全无关的语义查询词组", embedder=_TwoZone())
        assert outcome.mode.startswith("hybrid_")
        assert outcome.total == 5
        assert {h.doc_id for h in outcome.hits} == set(live_docs)
        assert all(h.vec_distance is not None and h.vec_distance > 0 for h in outcome.hits)
        assert all("vector" in h.channels for h in outcome.hits)


# ---------------------------------------------------------------------------
# V19：有界分页（不漏不重复 / 坏 cursor / scope 变化 / 数据变化 shifted）
# ---------------------------------------------------------------------------

V19_MARKER = "V19长文分页样本词"


@pytest.fixture
def paged(tmp_path: Path) -> sqlite3.Connection:
    """40 资源 × 3 doc（同文本 → FTS 全并列，resource_id/ord/doc_id 稳定序），
    共 120 命中 > 50（证明无隐性 50 上限）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    for i in range(40):
        for order in range(3):
            if order == 0:
                _seed_doc(
                    conn,
                    resource_id=f"resV19{i:04d}",
                    capture_id=f"capV19{i:04d}",
                    text=V19_MARKER,
                    ord=0,
                )
            else:
                conn.execute(
                    "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
                    " VALUES (?, ?, ?, NULL, NULL, ?)",
                    (new_ulid(), f"capV19{i:04d}", order, V19_MARKER),
                )
    conn.commit()
    return conn


class TestV19Pagination:
    def test_walk_all_pages_no_gap_no_dup(self, paged) -> None:
        """收集全部页 == 全量一次查询（不漏不重复）；next_cursor 链到尾。
        全量对照 = 引擎不截断取回（total_limit=None）。"""
        engine_full = search_keyword(paged, V19_MARKER, total_limit=None)
        assert len(engine_full.hits) == 120  # > 50：无隐性上限
        full = search_scoped(paged, V19_MARKER, limit=MAX_SEARCH_LIMIT)
        assert full.total == 120
        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = search_scoped(paged, V19_MARKER, limit=20, cursor=cursor)
            assert page.total == 120  # total = 分页前命中总数，逐页一致
            seen.extend(h.doc_id for h in page.hits)
            pages += 1
            cursor = page.next_cursor
            if cursor is None:
                break
        assert pages == 6
        assert len(seen) == len(set(seen)) == 120
        assert set(seen) == {h.doc_id for h in engine_full.hits}

    def test_bad_cursors_raise_sanitized(self, paged) -> None:
        for bad in ("!!!not-base64!!!", "MTIz", "", "e30="):
            with pytest.raises(BadCursorError):
                search_scoped(paged, V19_MARKER, cursor=bad)
        # 合法 base64 且 JSON 正确但字段坏（负 offset / 版本不对 / 缺键）
        import base64

        def _cursor(payload: dict) -> str:
            return base64.urlsafe_b64encode(
                json.dumps(payload).encode("utf-8")
            ).decode("ascii")

        h = scope_hash(SearchScope())
        for payload in (
            {"v": 1, "scope_hash": h, "offset": -1, "sort_key": None},
            {"v": 2, "scope_hash": h, "offset": 0, "sort_key": None},
            {"scope_hash": h, "offset": 0},
            {"v": 1, "scope_hash": h, "offset": 0, "sort_key": 3},
        ):
            with pytest.raises(BadCursorError):
                search_scoped(paged, V19_MARKER, cursor=_cursor(payload))

    def test_scope_change_cannot_continue(self, paged) -> None:
        """scope 变化续页 → 400 类脱敏错误（ScopeMismatchError）。"""
        first = search_scoped(paged, V19_MARKER, limit=20)
        assert first.next_cursor
        with pytest.raises(ScopeMismatchError):
            search_scoped(paged, V19_MARKER, SearchScope(history=True), cursor=first.next_cursor)

    def test_offset_overflow_is_error_not_empty(self, paged) -> None:
        """hits=() 而 total>0 且锚点未漂移 = 翻页参数错误（明确报错，
        非「无资料」）。"""
        import base64

        forged = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "v": 1,
                    "scope_hash": scope_hash(SearchScope()),
                    "offset": 999_999,
                    "sort_key": None,
                }
            ).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(BadCursorError):
            search_scoped(paged, V19_MARKER, cursor=forged)

    def test_data_change_shifted_not_error(self, paged) -> None:
        """续页时数据变化：锚点漂移 → consistency='shifted' 提示，不报错。"""
        first = search_scoped(paged, V19_MARKER, limit=20)
        anchor_doc = first.hits[-1].doc_id
        assert first.consistency is None
        # 插入一个 resource_id 排在最前的同文本资源 → 全部命中位置后移
        _seed_doc(paged, resource_id="resV18NEW000", capture_id="capV18NEW000", text=V19_MARKER)
        paged.commit()
        second = search_scoped(paged, V19_MARKER, limit=20, cursor=first.next_cursor)
        assert second.consistency == "shifted"
        assert second.total == 121  # 120 + 新插入 1 命中（数据变化如实计数）
        # 锚点已不在原位置：shifted 如实提示，页照常返回
        assert anchor_doc in {h.doc_id for h in second.hits} or second.hits

    def test_anchor_intact_pages_consistent(self, paged) -> None:
        """数据未变：续页 consistency=None（锚点仍在预期位置）。"""
        first = search_scoped(paged, V19_MARKER, limit=20)
        second = search_scoped(paged, V19_MARKER, limit=20, cursor=first.next_cursor)
        assert second.consistency is None
        assert second.hits[0].doc_id != first.hits[-1].doc_id  # 无重叠

    def test_limit_bounds(self, paged) -> None:
        for bad in (0, -1, MAX_SEARCH_LIMIT + 1, "20"):  # type: ignore[arg-type]
            with pytest.raises(ValueError, match="limit"):
                search_scoped(paged, V19_MARKER, limit=bad)
        assert len(search_scoped(paged, V19_MARKER, limit=MAX_SEARCH_LIMIT).hits) == 100
        assert DEFAULT_SEARCH_LIMIT == 20

    def test_empty_query_returns_empty_outcome(self, paged) -> None:
        outcome = search_scoped(paged, "  ")
        assert outcome.hits == () and outcome.total == 0
        assert outcome.next_cursor is None


# ---------------------------------------------------------------------------
# 向量通道范围一致性（scope 对四通道一视同仁）
# ---------------------------------------------------------------------------


class TestVectorChannelScope:
    def test_vector_backfill_respects_history_scope(self, tmp_path: Path) -> None:
        """向量补充行遵守当前集合范围：旧 capture 的向量即使在库中也不回。"""
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            vecindex.load_vec_extension(conn)
        except Exception:
            pytest.skip("本环境无 sqlite-vec")
        vecindex.ensure_vec_table(conn)
        _seed_doc(
            conn,
            resource_id="resVS0000001",
            capture_id="capVSOLD0001",
            text="历史向量版本独有句",
            captured_at="2026-10-01T00:00:00Z",
        )
        _seed_extra_capture_doc(
            conn,
            resource_id="resVS0000001",
            capture_id="capVSNEW0001",
            text="当前向量版本正文句",
            captured_at="2026-10-02T00:00:00Z",
        )
        conn.commit()
        vecindex.index_documents(conn, _Scripted())
        outcome = search_scoped(conn, "完全无关的查询词组xyz", embedder=_Scripted())
        doc_ids = {h.doc_id for h in outcome.hits if h.doc_id is not None}
        rows = {
            str(r["doc_id"]): str(r["capture_id"])
            for r in conn.execute("SELECT doc_id, capture_id FROM documents")
        }
        assert doc_ids and {rows[d] for d in doc_ids} == {"capVSNEW0001"}
        # 显式历史范围 → 旧 capture 也回来
        outcome = search_scoped(
            conn, "完全无关的查询词组xyz", SearchScope(history=True), embedder=_Scripted()
        )
        doc_ids = {h.doc_id for h in outcome.hits if h.doc_id is not None}
        assert {rows[d] for d in doc_ids} == {"capVSOLD0001", "capVSNEW0001"}


# ---------------------------------------------------------------------------
# vecindex.index_documents 公开 doc_ids 参数（T07 concern #3 回收）
# ---------------------------------------------------------------------------


class TestIndexDocumentsDocIds:
    @pytest.fixture
    def vecdb(self, tmp_path: Path) -> sqlite3.Connection:
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            vecindex.load_vec_extension(conn)
        except Exception:
            pytest.skip("本环境无 sqlite-vec")
        vecindex.ensure_vec_table(conn)
        _seed_doc(
            conn, resource_id="resIDX000001", capture_id="capIDX000001", text="索引样本段落一"
        )
        _seed_extra_capture_doc(
            conn, resource_id="resIDX000001", capture_id="capIDX000002", text="索引样本段落二"
        )
        _seed_doc(
            conn, resource_id="resIDX000002", capture_id="capIDX000003", text="索引样本段落三"
        )
        conn.commit()
        return conn

    def _indexed_ids(self, conn) -> set[str]:
        return {str(r["doc_id"]) for r in conn.execute("SELECT doc_id FROM vec_docs")}

    def _all_doc_ids(self, conn, capture_id: str | None = None) -> list[str]:
        if capture_id:
            rows = conn.execute(
                "SELECT doc_id FROM documents WHERE capture_id=? ORDER BY doc_id",
                (capture_id,),
            )
        else:
            rows = conn.execute("SELECT doc_id FROM documents ORDER BY doc_id")
        return [str(r["doc_id"]) for r in rows]

    def test_doc_ids_restricts_indexing(self, vecdb) -> None:
        targets = self._all_doc_ids(vecdb)[:2]
        written = vecindex.index_documents(vecdb, _Scripted(), doc_ids=targets)
        assert written == 2
        assert self._indexed_ids(vecdb) == set(targets)

    def test_doc_ids_with_capture_id_combines(self, vecdb) -> None:
        cap1_docs = self._all_doc_ids(vecdb, "capIDX000001")
        cap2_docs = self._all_doc_ids(vecdb, "capIDX000002")
        written = vecindex.index_documents(
            vecdb, _Scripted(), capture_id="capIDX000001", doc_ids=cap1_docs + cap2_docs
        )
        assert written == len(cap1_docs)  # capture 过滤收窄掉 cap2 的 doc
        assert self._indexed_ids(vecdb) == set(cap1_docs)

    def test_doc_ids_unknown_ids_skipped_idempotent(self, vecdb) -> None:
        targets = self._all_doc_ids(vecdb)[:1]
        assert vecindex.index_documents(vecdb, _Scripted(), doc_ids=targets + ["不存在的doc"]) == 1
        assert vecindex.index_documents(vecdb, _Scripted(), doc_ids=targets) == 1  # 幂等

    def test_empty_doc_ids_noop(self, vecdb) -> None:
        assert vecindex.index_documents(vecdb, _Scripted(), doc_ids=[]) == 0
        assert self._indexed_ids(vecdb) == set()

    def test_doc_ids_dedup_and_strip(self, vecdb) -> None:
        target = self._all_doc_ids(vecdb)[0]
        given = [f"  {target}  ", target, " "]
        written = vecindex.index_documents(vecdb, _Scripted(), doc_ids=given)
        assert written == 1
        assert self._indexed_ids(vecdb) == {target}
