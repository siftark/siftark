"""vecindex 原语测试（任务卡 P3-3）：v3 迁移 + 索引构建 + KNN 查询，全离线。

向量用**手工构造的确定性 provider**（相近文本给相近向量——FakeEmbeddingProvider
的 sha256 向量无语义结构，只适合纯内存契约测试，见 test_embeddings.py）。
sqlite-vec 用**真扩展**（本机依赖已装；扩展级行为无法用假替身验证）。

sqlite-vec API 形态以实装源码为准（.venv/.../sqlite_vec/__init__.py，
0.1.9；以下断言全部先经探针实测再落测试）：

- KNN：``WHERE embedding MATCH ? ORDER BY distance LIMIT ?``；LIMIT
  （或 ``k = ?``）是硬性要求，缺了抛 OperationalError；
- UPSERT：``INSERT OR REPLACE`` 对已存在主键抛 UNIQUE 约束错误（vec0
  虚表不支持该 SQLite 语义）→ 生产码用 DELETE+INSERT 两步；
- 序列化：``serialize_float32`` = 小端 float32 原始字节。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
import sqlite_vec

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.search.embeddings import (
    EMBEDDING_DIM,
    EmbeddingCaps,
    FakeEmbeddingProvider,
)
from siftark.search.vecindex import (
    VEC_TABLE,
    VecIndexError,
    _should_flush,
    index_all,
    index_documents,
    load_vec_extension,
    open_vec,
    query_vec,
)

DIM = EMBEDDING_DIM


def _vec(*coords: float) -> list[float]:
    """稀疏坐标 → DIM 维稠密向量（未给的分量为 0）。"""
    out = [0.0] * DIM
    for i, x in enumerate(coords):
        out[i] = x
    return out


#: 语义对语料：A 对（量子计算）都近 u=(1,0,...)，B 对（红烧肉）都近
#: v=(0,1,...)；u⊥v 保证两组 L2 距离可分。查询侧文本也登记（映射到目标
#: 向量——查询文本不在 documents 里）。
_U = _vec(1.0)
_V = _vec(0.0, 1.0)
SCRIPT: dict[str, list[float]] = {
    "量子计算的基础原理是什么": _U,
    "量子比特与叠加态入门讲解": _vec(1.0, 0.01),
    "今天我们来做红烧肉": _V,
    "五花肉的选购与焯水技巧": _vec(0.01, 1.0),
    "量子力学科普": _U,  # 查询侧 → u
    "红烧肉的家常做法": _V,  # 查询侧 → v
}


class ScriptedProvider:
    """手工向量表 provider（未登记文本回退到 sha256 确定向量，防 KeyError）。"""

    def __init__(self, mapping: dict[str, list[float]]) -> None:
        self._mapping = mapping
        self._fallback = FakeEmbeddingProvider(dim=DIM)

    def caps(self) -> EmbeddingCaps:
        return EmbeddingCaps(provider_name="scripted-test", model_name="hand-made", dim=DIM)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [
            self._mapping.get(text) or self._fallback.embed_texts([text])[0]
            for text in texts
        ]


@pytest.fixture
def provider() -> ScriptedProvider:
    return ScriptedProvider(SCRIPT)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}


def _vec_row_count(conn: sqlite3.Connection) -> int:
    # vec_docs 与 VEC_TABLE 常量锁步（表名不能绑定参数，用字面 SQL）
    assert VEC_TABLE == "vec_docs"
    return int(conn.execute("SELECT COUNT(*) FROM vec_docs").fetchone()[0])


def _marker(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM catalog_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def _seed_docs(
    conn: sqlite3.Connection,
    *,
    capture_id: str = "capTEST0001",
    extra_capture_id: str | None = None,
) -> None:
    """造 1 资源 1-2 capture：主 capture 4 条语义对文档 + 1 条空白文档。"""
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES ('resVEC0001', 'web', 'native-vec', NULL, 'article')"
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, 'resVEC0001', 'https://example.com/vec', '2026-10-04T00:00:00Z',"
        " 'public', 'full_text', 'articles/vec')",
        (capture_id,),
    )
    texts = [
        "量子计算的基础原理是什么",
        "量子比特与叠加态入门讲解",
        "今天我们来做红烧肉",
        "五花肉的选购与焯水技巧",
        "   ",  # 空白文本：应被索引跳过
    ]
    for order, text in enumerate(texts):
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, ?, ?, NULL, NULL, ?)",
            (f"docVEC{order:04d}", capture_id, order, text),
        )
    if extra_capture_id is not None:
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES (?, 'resVEC0001', 'https://example.com/vec2', '2026-10-04T00:00:00Z',"
            " 'public', 'full_text', 'articles/vec2')",
            (extra_capture_id,),
        )
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES ('docOTHER01', ?, 0, NULL, NULL, '量子退相干时间尺度的测量')",
            (extra_capture_id,),
        )
    conn.commit()


class TestV3Migration:
    def test_fresh_db_reaches_v3_with_vec_table_and_ok_marker(self, tmp_path: Path):
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            # R02-T01 起一步建到 v4；v3 语义（vec 表 + ok marker）仍成立
            from siftark.catalog.schema import MIGRATIONS

            assert current_version(conn) == max(MIGRATIONS)  # R03-T02 起 v5
            assert VEC_TABLE in _table_names(conn)
            assert "catalog_meta" in _table_names(conn)
            assert _marker(conn, "vec_extension") == "ok"
        finally:
            conn.close()

    def test_v2_db_upgrades_to_v3_keeping_data(self, tmp_path: Path):
        db = tmp_path / "catalog.sqlite"
        conn = connect(db)
        try:
            migrate(conn, target=2)  # 忠实构造 v2 库（无 vec 表无 catalog_meta）
            assert VEC_TABLE not in _table_names(conn)
        finally:
            conn.close()
        conn = connect(db)
        try:
            _seed_docs(conn)
            migrate(conn)  # v2 → 最新（经 v3，R02-T01 起为 v4）
            from siftark.catalog.schema import MIGRATIONS

            assert current_version(conn) == max(MIGRATIONS)  # R03-T02 起 v5
            assert VEC_TABLE in _table_names(conn)
            assert _marker(conn, "vec_extension") == "ok"
            # v2 数据完好（迁移只加对象不动旧表）
            count = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            assert count == 5
        finally:
            conn.close()

    def test_no_extension_env_skips_vec_table_but_upgrades_version(
        self, tmp_path: Path, monkeypatch, provider: ScriptedProvider
    ):
        """无 sqlite-vec 环境的降级路径：user_version 照常升 3，marker 记 unavailable，
        vec 表缺失时 query/index 如实报 vec_table_missing。"""

        def boom() -> str:
            msg = "simulated: sqlite-vec not installed"
            raise RuntimeError(msg)

        monkeypatch.setattr(sqlite_vec, "loadable_path", boom)
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            from siftark.catalog.schema import MIGRATIONS

            assert current_version(conn) == max(MIGRATIONS)  # 升级不被可选组件阻塞
            assert VEC_TABLE not in _table_names(conn)
            assert _marker(conn, "vec_extension") == "unavailable"
            with pytest.raises(VecIndexError) as exc_info:
                query_vec(conn, provider, "量子力学科普")
            assert exc_info.value.category == "vec_table_missing"
            with pytest.raises(VecIndexError) as exc_info:
                index_documents(conn, provider)
            assert exc_info.value.category == "vec_table_missing"
        finally:
            conn.close()

    def test_degraded_v3_recovers_via_open_vec_then_indexing(
        self, tmp_path: Path, monkeypatch, provider: ScriptedProvider
    ):
        """I-1 回归：降级库（无表、marker unavailable）在「后来装好扩展」后，
        open_vec（reindex 入口的自愈路径）补建表 → 索引/查询恢复，无需重跑迁移。"""

        def boom() -> str:
            msg = "simulated: sqlite-vec not installed"
            raise RuntimeError(msg)

        monkeypatch.setattr(sqlite_vec, "loadable_path", boom)
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            from siftark.catalog.schema import MIGRATIONS

            assert current_version(conn) == max(MIGRATIONS)  # R03-T02 起 v5
            assert VEC_TABLE not in _table_names(conn)
            assert _marker(conn, "vec_extension") == "unavailable"
            with pytest.raises(VecIndexError) as exc_info:
                index_documents(conn, provider)
            # 修复后的指引文案：指向 reindex 自愈，而不是「重跑 init/迁移」
            assert "siftark reindex" in exc_info.value.detail

            monkeypatch.undo()  # 恢复真实 loadable_path（模拟扩展后来装好）
            open_vec(conn)  # 挂扩展 + IF NOT EXISTS 补建 vec_docs
            assert VEC_TABLE in _table_names(conn)
            _seed_docs(conn)
            assert index_all(conn, provider) == 4
            results = query_vec(conn, provider, "量子力学科普", top_k=2)
            assert [doc_id for doc_id, _ in results] == ["docVEC0000", "docVEC0001"]
        finally:
            conn.close()

    def test_extension_load_failure_reports_category(self, monkeypatch):
        def boom() -> str:
            msg = "simulated load failure"
            raise OSError(msg)

        monkeypatch.setattr(sqlite_vec, "loadable_path", boom)
        conn = sqlite3.connect(":memory:")
        try:
            with pytest.raises(VecIndexError) as exc_info:
                load_vec_extension(conn)
            assert exc_info.value.category == "extension_load_failed"
        finally:
            conn.close()

    def test_unknown_category_rejected(self):
        with pytest.raises(ValueError, match="unknown vec index error category"):
            VecIndexError("not_a_category")


class TestIndexAndQuery:
    @pytest.fixture
    def vec_db(self, tmp_path: Path):
        conn = init_db(tmp_path / "catalog.sqlite")
        _seed_docs(conn)
        yield conn
        conn.close()

    def test_semantic_pairs_rank_before_other_pair(self, vec_db, provider):
        indexed = index_all(vec_db, provider)
        assert indexed == 4  # 空白文档被跳过

        results = query_vec(vec_db, provider, "量子力学科普", top_k=4)
        assert [doc_id for doc_id, _ in results[:2]] == ["docVEC0000", "docVEC0001"]
        # distance 断言序：A 对（近查询向量 u）距离显著小于 B 对；组内更近者更前
        distances = [distance for _, distance in results]
        assert distances == sorted(distances)  # 升序（vec0 KNN 语义）
        assert distances[1] < distances[2]
        assert distances[0] < 0.05  # docVEC0000 向量即 u，L2 ≈ 0
        assert distances[2] > 1.0  # B 对与 u 的 L2 ≈ sqrt(2)

    def test_upsert_idempotent_second_run_keeps_row_count(self, vec_db, provider):
        first = index_all(vec_db, provider)
        rows_after_first = _vec_row_count(vec_db)
        second = index_all(vec_db, provider)
        assert second == first == 4
        assert _vec_row_count(vec_db) == rows_after_first == 4

    def test_rebuild_clears_stale_rows(self, vec_db, provider):
        index_all(vec_db, provider)
        vec_db.execute("DELETE FROM documents WHERE doc_id = 'docVEC0001'")
        vec_db.commit()
        # CORE-BUG-29：rebuild=False 也会顺带清理已删除文档对应的孤儿向量行
        assert index_all(vec_db, provider) == 3
        assert _vec_row_count(vec_db) == 3
        # rebuild：先全量 DELETE 再插，陈旧行清掉
        assert index_all(vec_db, provider, rebuild=True) == 3
        assert _vec_row_count(vec_db) == 3
        # 索引里只剩 3 行，B 对按距离排前（查询向量 = v）
        results = query_vec(vec_db, provider, "红烧肉的家常做法", top_k=2)
        assert [doc_id for doc_id, _ in results] == ["docVEC0002", "docVEC0003"]

    def test_capture_id_filter_indexes_only_that_capture(self, tmp_path: Path, provider):
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_docs(conn, extra_capture_id="capTEST0002")
            assert index_documents(conn, provider, capture_id="capTEST0002") == 1
            assert _vec_row_count(conn) == 1
            assert [doc_id for doc_id, _ in query_vec(conn, provider, "量子退相干", top_k=5)] == [
                "docOTHER01"
            ]
            # 过滤参数不影响库内其余 documents，只是没进索引
            assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 6
        finally:
            conn.close()

    def test_top_k_limits_result_length(self, vec_db, provider):
        index_all(vec_db, provider)
        assert len(query_vec(vec_db, provider, "量子力学科普", top_k=2)) == 2

    def test_blank_query_returns_empty(self, vec_db, provider):
        index_all(vec_db, provider)
        assert query_vec(vec_db, provider, "   ") == []

    def test_dim_mismatch_rejected_with_clear_message(self, vec_db):
        fake8 = FakeEmbeddingProvider()  # 默认 dim=8 ≠ 表维度 1024
        with pytest.raises(ValueError, match="1024"):
            index_all(vec_db, fake8)
        with pytest.raises(ValueError, match="1024"):
            query_vec(vec_db, fake8, "任意查询")

    def test_fresh_connection_lazy_loads_extension(self, tmp_path: Path, provider):
        """扩展注册是连接级状态：新连接不经 open_vec 也能查（入口懒挂载）。"""
        db = tmp_path / "catalog.sqlite"
        conn = init_db(db)
        _seed_docs(conn)
        index_all(conn, provider)
        conn.close()

        conn2 = connect(db)  # catalog.connect 不挂扩展（保持纯净）
        try:
            results = query_vec(conn2, provider, "量子力学科普", top_k=2)
            assert [doc_id for doc_id, _ in results] == ["docVEC0000", "docVEC0001"]
        finally:
            conn2.close()

    def test_index_documents_embeds_before_write_tx_and_keeps_history_on_capture_index(
        self, tmp_path: Path, provider
    ):
        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_docs(conn, extra_capture_id="capTEST0002")
            assert index_all(conn, provider) == 5

            # Delete one doc from documents; targeted capture_id index must NOT sweep global orphans
            # or touch historical capture vectors.
            conn.execute("DELETE FROM documents WHERE doc_id = 'docVEC0001'")
            conn.commit()

            tx_states: list[bool] = []

            class SpyProvider:
                def caps(self) -> EmbeddingCaps:
                    return provider.caps()

                def embed_texts(self, texts: list[str]) -> list[list[float]]:
                    tx_states.append(conn.in_transaction)
                    return provider.embed_texts(texts)

            assert index_documents(conn, SpyProvider(), capture_id="capTEST0002") == 1
            assert tx_states == [False]
            assert _vec_row_count(conn) == 5  # orphan + historical vectors untouched

            # Failing rebuild must NOT wipe existing vec_docs.
            class BoomProvider:
                def caps(self) -> EmbeddingCaps:
                    return provider.caps()

                def embed_texts(self, texts: list[str]) -> list[list[float]]:
                    assert conn.in_transaction is False
                    raise RuntimeError("boom")

            with pytest.raises(RuntimeError, match="boom"):
                index_all(conn, BoomProvider(), rebuild=True)
            assert _vec_row_count(conn) == 5

            # Explicit index_all performs the global orphan sweep.
            assert index_all(conn, provider) == 4
            assert _vec_row_count(conn) == 4
        finally:
            conn.close()

    def test_index_documents_aborts_with_source_changed_on_concurrent_mutation(
        self, tmp_path: Path
    ):
        from siftark.search.vecindex import SourceChanged, record_deleted_doc_ids

        db_path = tmp_path / "catalog.sqlite"
        conn = init_db(db_path)
        conn2 = connect(db_path)
        try:
            _seed_docs(conn, extra_capture_id="capTEST0002")
            prov = ScriptedProvider(SCRIPT)
            assert index_all(conn, prov) == 5
            record_deleted_doc_ids(conn, "capTEST0001", ["ghost001"])
            conn.commit()

            class MutatingProvider:
                def __init__(self, fn):
                    self._fn = fn
                    self._done = False

                def caps(self) -> EmbeddingCaps:
                    return prov.caps()

                def embed_texts(self, texts: list[str]) -> list[list[float]]:
                    if not self._done:
                        self._done = True
                        self._fn()
                    return prov.embed_texts(texts)

            # Full rebuild=True aborts instead of wiping concurrently indexed docs.
            def add_concurrent_doc():
                conn2.execute(
                    "INSERT INTO documents (doc_id, capture_id, ord, text) "
                    "VALUES ('docCONC01', 'capTEST0002', 1, '量子力学科普')"
                )
                conn2.commit()
                index_documents(conn2, prov, doc_ids=["docCONC01"])

            with pytest.raises(SourceChanged):
                index_all(conn, MutatingProvider(add_concurrent_doc), rebuild=True)
            ids_after_rebuild = {r[0] for r in conn.execute("SELECT doc_id FROM vec_docs")}
            assert "docCONC01" in ids_after_rebuild
            assert len(ids_after_rebuild) == 6
            assert (
                conn.execute(
                    "SELECT 1 FROM catalog_meta WHERE key = 'pending_vec_deletes:capTEST0001'"
                ).fetchone()
                is not None
            )

            # Incremental scoped index aborts if target document content changes mid-inference.
            def edit_target_doc():
                conn2.execute(
                    "UPDATE documents SET text = '量子力学并发修改' WHERE doc_id = 'docOTHER01'"
                )
                conn2.commit()

            with pytest.raises(SourceChanged):
                index_documents(
                    conn,
                    MutatingProvider(edit_target_doc),
                    capture_id="capTEST0002",
                )
            assert _vec_row_count(conn) == 6
        finally:
            conn2.close()
            conn.close()

    def test_prepare_capture_vectors_drains_recorded_deletes_without_sweeping_others(
        self, tmp_path: Path, provider
    ):
        from siftark.search.vecindex import (
            _MAX_PENDING_VEC_DELETES,
            PENDING_VEC_DELETES_PREFIX,
            index_current_capture,
            record_deleted_doc_ids,
        )

        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_docs(conn, extra_capture_id="capTEST0002")
            assert index_all(conn, provider) == 5

            # Unrecorded orphan from another capture must NOT be swept by capture publish.
            conn.execute("DELETE FROM documents WHERE doc_id = 'docVEC0001'")
            # Recorded delete for capTEST0002 that was physically removed IS drained.
            conn.execute("DELETE FROM documents WHERE doc_id = 'docOTHER01'")
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text) "
                "VALUES ('docOTHER02', 'capTEST0002', 0, '量子力学科普')"
            )
            # Also record a doc_id that still exists in documents (re-inserted) -> must survive!
            record_deleted_doc_ids(conn, "capTEST0002", ["docOTHER01", "docVEC0000", "docOTHER01"])
            conn.commit()

            assert index_current_capture(conn, provider, "capTEST0002") == 1
            remaining = {r[0] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()}
            assert "docOTHER01" not in remaining
            assert "docOTHER02" in remaining
            assert "docVEC0000" in remaining  # re-inserted / live doc protected by PK check
            assert "docVEC0001" in remaining  # unrelated orphan untouched (no full scan)
            assert (
                conn.execute(
                    "SELECT 1 FROM catalog_meta WHERE key = ?",
                    (f"{PENDING_VEC_DELETES_PREFIX}capTEST0002",),
                ).fetchone()
                is None
            )

            # Overflow sentinel keeps catalog_meta bounded and triggers one-shot sweep on publish.
            many_ids = [f"ghost{i:04d}" for i in range(_MAX_PENDING_VEC_DELETES + 5)]
            record_deleted_doc_ids(conn, "capTEST0002", many_ids)
            conn.commit()
            assert (
                conn.execute(
                    "SELECT 1 FROM catalog_meta WHERE key = ?",
                    (f"{PENDING_VEC_DELETES_PREFIX}capTEST0002",),
                ).fetchone()
                is None
            )
            assert index_current_capture(conn, provider, "capTEST0002") == 1
            remaining_after_overflow = {
                r[0] for r in conn.execute("SELECT doc_id FROM vec_docs").fetchall()
            }
            assert "docVEC0001" not in remaining_after_overflow
        finally:
            conn.close()


class TestQueryVecInMemory:
    def test_recall_at_20_meets_99_5_percent_on_unit_norm_vectors(self, tmp_path: Path):
        import numpy as np

        from siftark.search.vecindex import query_vec_in_memory

        rng = np.random.default_rng(42)
        num_docs = 600
        num_queries = 40
        # Clustered + bilingual-like unit-norm 1024-d vectors.
        centers = rng.normal(size=(8, DIM)).astype(np.float32)
        centers /= np.linalg.norm(centers, axis=1, keepdims=True)
        doc_vecs = np.empty((num_docs, DIM), dtype=np.float32)
        for i in range(num_docs):
            c = centers[i % 8]
            noise = rng.normal(scale=0.35, size=DIM).astype(np.float32)
            v = c + noise
            doc_vecs[i] = v / np.linalg.norm(v)

        query_vecs = np.empty((num_queries, DIM), dtype=np.float32)
        for q in range(num_queries):
            c = centers[q % 8]
            noise = rng.normal(scale=0.30, size=DIM).astype(np.float32)
            v = c + noise
            query_vecs[q] = v / np.linalg.norm(v)

        mapping = {f"doc-{i}": doc_vecs[i].tolist() for i in range(num_docs)}
        mapping.update({f"q-{q}": query_vecs[q].tolist() for q in range(num_queries)})
        prov = ScriptedProvider(mapping)

        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            conn.execute("BEGIN")
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
                " VALUES ('res1', 'web', 'n1', NULL, 'article')"
            )
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
                " access_state, coverage_mode, dir)"
                " VALUES ('cap1', 'res1', 'https://example.com', '2026-10-04T00:00:00Z',"
                " 'public', 'full_text', 'articles/1')"
            )
            for i in range(num_docs):
                conn.execute(
                    "INSERT INTO documents (doc_id, capture_id, ord, text)"
                    " VALUES (?, 'cap1', ?, ?)",
                    (f"doc-{i}", i, f"doc-{i}"),
                )
            conn.commit()
            assert index_all(conn, prov) == num_docs

            hits = 0
            total = 0
            for q in range(num_queries):
                exact = query_vec(conn, prov, f"q-{q}", top_k=20)
                approx = query_vec_in_memory(
                    conn, prov, f"q-{q}", top_k=20, allow_ephemeral=True
                )
                assert len(approx) == 20
                exact_ids = {d for d, _ in exact}
                approx_ids = {d for d, _ in approx}
                hits += len(exact_ids & approx_ids)
                total += len(exact_ids)
                # Distance semantics match sqlite-vec L2 closely.
                exact_dists = dict(exact)
                for doc_id, dist in approx:
                    if doc_id in exact_dists:
                        assert abs(dist - exact_dists[doc_id]) < 1e-3
            recall = hits / total
            assert recall >= 0.995, f"Recall@20={recall:.4f} < 0.995"
        finally:
            conn.close()

    def test_cache_invalidation_scoped_filter_and_fallbacks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from siftark.search import vecindex
        from siftark.search.vecindex import query_vec_in_memory

        db_path = tmp_path / "catalog.sqlite"
        conn = init_db(db_path)
        conn2 = connect(db_path)
        raw_conn = sqlite3.connect(db_path)
        raw_conn.row_factory = sqlite3.Row
        try:
            _seed_docs(conn, extra_capture_id="capTEST0002")
            prov = ScriptedProvider(SCRIPT)
            assert index_all(conn, prov) == 5

            load_calls = 0
            orig_load = vecindex._load_in_memory_index

            def counting_load(c, np_mod):
                nonlocal load_calls
                load_calls += 1
                return orig_load(c, np_mod)

            monkeypatch.setattr(vecindex, "_load_in_memory_index", counting_load)

            # Ephemeral connection without _siftark_persistent_ro skips in-memory cache.
            eph_res = query_vec_in_memory(conn, prov, "量子力学科普", top_k=3)
            assert load_calls == 0
            assert eph_res[0][0] == "docVEC0000"

            # First persistent/allowed query populates cache; second reuses without reloading.
            res1 = query_vec_in_memory(conn, prov, "量子力学科普", top_k=3, allow_ephemeral=True)
            res2 = query_vec_in_memory(
                conn, prov, "红烧肉的家常做法", top_k=3, allow_ephemeral=True
            )
            assert load_calls == 1
            assert res1[0][0] == "docVEC0000"
            assert res2[0][0] == "docVEC0002"

            # Scoped filter strictly isolates captures before top-k selection.
            scoped = query_vec_in_memory(
                conn,
                prov,
                "量子力学科普",
                top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            assert [d for d, _ in scoped] == ["docOTHER01"]
            assert load_calls == 1  # cache hit
            assert (
                query_vec_in_memory(
                    conn, prov, "量子力学科普", top_k=5,
                    allowed_capture_ids=frozenset(), allow_ephemeral=True,
                )
                == []
            )

            # Same-connection write invalidates via total_changes.
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text) "
                "VALUES ('docNEW01', 'capTEST0002', 1, '量子力学科普')"
            )
            conn.commit()
            index_documents(conn, prov, doc_ids=["docNEW01"])
            scoped_after = query_vec_in_memory(
                conn,
                prov,
                "量子力学科普",
                top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            assert load_calls == 2
            assert {d for d, _ in scoped_after} == {"docNEW01", "docOTHER01"}

            # Cross-connection write invalidates conn2 via data_version.
            before_c2 = query_vec_in_memory(
                conn2, prov, "量子力学科普", top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            assert load_calls == 3
            assert {d for d, _ in before_c2} == {"docNEW01", "docOTHER01"}
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text) "
                "VALUES ('docNEW02', 'capTEST0002', 2, '量子力学科普')"
            )
            conn.commit()
            index_documents(conn, prov, doc_ids=["docNEW02"])
            after_c2 = query_vec_in_memory(
                conn2, prov, "量子力学科普", top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            assert load_calls == 4
            assert {d for d, _ in after_c2} == {"docNEW01", "docNEW02", "docOTHER01"}

            # Active transaction bypasses cache and falls back cleanly (still scoped!).
            conn.execute("BEGIN")
            tx_res = query_vec_in_memory(
                conn, prov, "量子力学科普", top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            conn.rollback()
            assert load_calls == 4
            assert {d for d, _ in tx_res} == {"docNEW01", "docNEW02", "docOTHER01"}

            # Non-weakrefable plain sqlite3.Connection falls back cleanly (still scoped!).
            raw_res = query_vec_in_memory(
                raw_conn, prov, "量子力学科普", top_k=5,
                allowed_capture_ids=frozenset({"capTEST0002"}),
                allow_ephemeral=True,
            )
            assert load_calls == 4
            assert {d for d, _ in raw_res} == {"docNEW01", "docNEW02", "docOTHER01"}
        finally:
            raw_conn.close()
            conn2.close()
            conn.close()

    def test_non_finite_and_row_cap_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from siftark.search import vecindex
        from siftark.search.vecindex import query_vec_in_memory

        conn = init_db(tmp_path / "catalog.sqlite")
        try:
            _seed_docs(conn)
            prov = ScriptedProvider(SCRIPT)
            assert index_all(conn, prov) == 4

            # Row cap exceeded -> falls back cleanly to query_vec.
            monkeypatch.setattr(vecindex, "_MAX_IN_MEMORY_VECS", 2)
            fallback_called: list[int] = []
            orig_qv = vecindex.query_vec

            def spy_qv(*args, **kwargs):
                fallback_called.append(1)
                return orig_qv(*args, **kwargs)

            monkeypatch.setattr(vecindex, "query_vec", spy_qv)
            res = query_vec_in_memory(conn, prov, "量子力学科普", top_k=2, allow_ephemeral=True)
            assert len(fallback_called) == 1
            assert [d for d, _ in res] == ["docVEC0000", "docVEC0001"]

            # Non-finite query vector also falls back cleanly (no NaN crash).
            monkeypatch.setattr(vecindex, "_MAX_IN_MEMORY_VECS", 125_000)

            class NonFiniteQueryProvider:
                def caps(self) -> EmbeddingCaps:
                    return prov.caps()

                def embed_texts(self, texts: list[str]) -> list[list[float]]:
                    return [[float("nan")] * DIM for _ in texts]

            monkeypatch.setattr(vecindex, "query_vec", lambda *_a, **_kw: [("fallback-ok", 0.0)])
            assert query_vec_in_memory(
                conn, NonFiniteQueryProvider(), "q", top_k=2, allow_ephemeral=True
            ) == [("fallback-ok", 0.0)]
        finally:
            conn.close()


class TestBatchFlushRule:
    """填充放大切批（live 教训：52 短文混 2 段 ~5.6k 长文整批 SIGKILL）。"""

    @staticmethod
    def _batch(*lens: int) -> list[tuple[str, str]]:
        return [(f"d{i}", "x" * n) for i, n in enumerate(lens)]

    def test_short_texts_pack_to_64(self):
        batch = self._batch(*([200] * 63))
        assert _should_flush(batch, 200 * 63, 200) is False
        batch = self._batch(*([200] * 64))
        assert _should_flush(batch, 200 * 64, 200) is True  # 条数满

    def test_char_budget_64k(self):
        batch = self._batch(*([1000] * 40))  # 40k chars
        assert _should_flush(batch, 40_000, 30_000) is True  # 总字符超 64k

    def test_pad_amplification_splits_long_mix(self):
        # live 事故形态：50 条短文 + 1 条 5.6k 长文 → 51×5675 放大超限 → 切
        batch = self._batch(*([100] * 50), 5_675)
        assert _should_flush(batch, 100 * 50 + 5_675, 100) is True

    def test_single_long_text_alone_is_fine(self):
        # 单条 5.6k 长文实测可过；并入 1 短文 2×5675 < 24k → 不切
        batch = self._batch(5_675)
        assert _should_flush(batch, 5_675, 100) is False

    def test_few_longs_pack_under_pad_budget(self):
        # 3 条 5.6k 批并入 1 短文：4×5675 ≈ 22.7k < 24k → 不切
        batch = self._batch(5_675, 5_675, 5_675)
        assert _should_flush(batch, 3 * 5_675, 100) is False
        # 4 条 5.6k 批再并入长文：5×5675 ≈ 28k > 24k → 切
        batch4 = self._batch(5_675, 5_675, 5_675, 5_675)
        assert _should_flush(batch4, 4 * 5_675, 5_600) is True

    def test_medium_texts_not_amplified(self):
        # 批内最长 ≤1.5k 时不启用填充预算（40×1500=60k 字符走字符/条数预算）
        batch = self._batch(*([1_500] * 40))
        assert _should_flush(batch, 1_500 * 40, 1_400) is False
