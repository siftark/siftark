"""sqlite-vec 向量索引原语（任务卡 P3-3）：扩展挂载 / 建表 / 构建 / KNN 查询。

只交付「向量索引的构建与查询原语」；与 keyword 通道的融合归 P3-4（本卡
不动 service.search 对外行为）。deep_read/文章落库后**不自动**建索引——
模型加载重，索引构建是显式动作（:func:`index_documents` /
:func:`index_all`，CLI 入口 P3-4/5 接）。

sqlite-vec API 实装说明（读已装包源码
``.venv/lib/python3.12/site-packages/sqlite_vec/__init__.py``（0.1.9）
+ 本机探针实测，**不凭记忆**）：

- ``sqlite_vec.loadable_path()`` → 扩展动态库路径；
  ``conn.enable_load_extension(True); conn.load_extension(loadable_path())``
  （挂完恢复 ``enable_load_extension(False)``）；
- ``sqlite_vec.serialize_float32(list[float]) -> bytes`` =
  ``struct.pack("%sf" % n, *vec)`` 的小端 float32 原始字节（实测与
  ``struct.pack("<8f", ...)`` 逐字节相等）——vec0 的 MATCH 绑定的就是
  这个 blob；
- vec0 KNN 语法：``WHERE embedding MATCH ? ORDER BY distance LIMIT ?``
  （MATCH 参数绑序列化 blob、LIMIT 参数绑整数；实测返回
  ``(doc_id, distance)`` 行）。**LIMIT（或 ``k = ?``）是硬性要求**——
  缺了直接 ``OperationalError: A LIMIT or 'k = ?' constraint is required
  on vec0 knn queries``（实测）；
- **UPSERT 形态**：``INSERT OR REPLACE`` 在 0.1.9 的 vec0 虚表上不可用
  ——对已存在的主键落到 ``UNIQUE constraint failed on ... primary key``
  （实测）。UPSERT 以 ``DELETE ... WHERE doc_id = ?`` + ``INSERT`` 两步
  实现（UPDATE 亦实测可用，但两步式对「无则插、有则换」语义更直白）；
- vec0 默认距离 **L2**（建表列可指定 ``distance_metric=cosine``，0.1.9
  实测支持）。本表按任务卡 DDL 用默认 L2：``distance`` 越小越近，
  **不是相似度分数，不冒充 score**——归一化与融合交 P3-4。换距离度量
  = 建表参数变化 = 索引重建（Q11：索引是可重建派生物）。

连接工厂纪律：catalog.connect **不动**（保持纯净），扩展由本模块按需挂
（谁用谁挂——``open_vec`` 或 query/index 入口的懒挂载）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
from typing import Any

from siftark.search.embeddings import EMBEDDING_DIM, EmbeddingProvider, clean_text

__all__ = [
    "VEC_DOCS_DDL",
    "VEC_TABLE",
    "VEC_ERROR_CATEGORIES",
    "VecIndexError",
    "ensure_vec_table",
    "index_all",
    "index_current_capture",
    "prepare_capture_vectors",
    "SourceChanged",
    "index_documents",
    "load_vec_extension",
    "open_vec",
    "query_vec",
    "query_vec_in_memory",
    "record_deleted_doc_ids",
]

#: 向量表名（v3 迁移创建的 vec0 虚表）
VEC_TABLE = "vec_docs"
_VEC_GENERATION_KEY = "vec_generation"
PENDING_VEC_DELETES_PREFIX = "pending_vec_deletes:"
_PENDING_VEC_DELETES_OVERFLOW_KEY = "pending_vec_deletes_overflow"
_MAX_PENDING_VEC_DELETES = 4096
_MAX_IN_MEMORY_VECS = 125_000
_IN_MEMORY_CHUNK_ROWS = 4096

#: v3 建表 DDL（任务卡原文形态；维度 1024 = embeddings.EMBEDDING_DIM，
#: bge-m3 / Qwen3-Embedding-0.6B / e5-large 同为 1024——换同维度模型零改动，
#: 换异维度模型 = 重建索引）
VEC_DOCS_DDL = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {VEC_TABLE} "
    f"USING vec0(doc_id TEXT PRIMARY KEY, embedding float[{EMBEDDING_DIM}])"
)

#: VecIndexError.category 的封闭集合
VEC_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {
        "extension_load_failed",  # sqlite-vec 扩展挂载失败（未装/不可加载）
        "vec_table_missing",  # vec_docs 不存在（无扩展环境的 v3 迁移跳过过）
    }
)


class VecIndexError(RuntimeError):
    """向量索引失败的脱敏异常（category + 固定文案，不携带向量内容）。"""

    def __init__(self, category: str, detail: str = "") -> None:
        if category not in VEC_ERROR_CATEGORIES:
            raise ValueError(f"unknown vec index error category: {category!r}")
        self.category = category
        self.detail = detail
        parts = [f"vec index error (category={category}"]
        if detail:
            parts.append(f"detail={detail}")
        super().__init__("; ".join(parts) + ")")


def load_vec_extension(conn: sqlite3.Connection) -> None:
    """把 sqlite-vec 扩展挂到连接上（挂完关闭扩展加载开关）。

    挂载失败（未安装 sqlite-vec / 动态库不可加载 / 测试 monkeypatch
    loadable_path 抛错）→ :class:`VecIndexError` ``extension_load_failed``。
    扩展注册是**连接级**状态（不落库文件）：每个要碰 vec_docs 的新连接
    都得重新挂（open_vec / query/index 入口的懒挂载即为此）。
    """
    try:
        # Importing sqlite_vec eagerly also starts NumPy's BLAS thread pool.
        # A browser clip needs only ordinary SQLite and never loads the model.
        import sqlite_vec

        conn.enable_load_extension(True)
        try:
            conn.load_extension(sqlite_vec.loadable_path())
        finally:
            conn.enable_load_extension(False)
    except Exception as exc:  # noqa: BLE001 —— 任何挂载失败都归一为脱敏类别
        raise VecIndexError("extension_load_failed", detail=type(exc).__name__) from exc


def _extension_ready(conn: sqlite3.Connection) -> bool:
    """扩展是否已挂（vec_version() 是 sqlite-vec 的身份函数，已挂才可调用）。"""
    try:
        conn.execute("SELECT vec_version()").fetchone()
    except sqlite3.Error:
        return False
    return True


def _ensure_extension(conn: sqlite3.Connection) -> None:
    """确保扩展已挂（幂等：已挂的连接不重复挂）。"""
    if not _extension_ready(conn):
        load_vec_extension(conn)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    """表（含 vec0 虚表，sqlite_master 里 type='table'）是否存在。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _require_vec_table(conn: sqlite3.Connection) -> None:
    """vec_docs 存在性前置校验（先于扩展挂载——无扩展环境也能给出如实的
    vec_table_missing，而不是误导性的 extension_load_failed）。"""
    if not _table_exists(conn, VEC_TABLE):
        raise VecIndexError(
            "vec_table_missing",
            detail=f"{VEC_TABLE} 不存在（v3 迁移时无 sqlite-vec 扩展被跳过）；"
            "装好 sqlite-vec 后跑 siftark reindex 即自愈补建"
            "（open_vec 挂扩展+建表，无需重跑迁移），并重建索引",
        )


def _require_dim(provider: EmbeddingProvider) -> None:
    """provider 维度与表维度一致性前置校验（维度不符是接线错误，ValueError）。"""
    dim = provider.caps().dim
    if dim != EMBEDDING_DIM:
        msg = (
            f"provider 维度 {dim} 与 {VEC_TABLE} 列维度 {EMBEDDING_DIM} 不符："
            "换异维度模型必须重建向量表（同 1024 维模型互换无需改动）"
        )
        raise ValueError(msg)


def ensure_vec_table(conn: sqlite3.Connection) -> None:
    """建 vec_docs 虚表（``IF NOT EXISTS`` 幂等；要求扩展已挂）。

    v3 迁移与 :func:`open_vec` 共用。事务控制留给调用方：迁移内随外层
    BEGIN/COMMIT 一起提交；独立调用时 CREATE 走自动提交。
    """
    conn.execute(VEC_DOCS_DDL)


def open_vec(conn: sqlite3.Connection) -> sqlite3.Connection:
    """一站式挂载：挂扩展 + 确保 vec 表存在（谁用谁挂），返回原连接。

    catalog.connect 保持纯净不挂扩展；需要向量能力的调用方在自己拿到
    连接后显式过这一步（或依赖 index/query 入口的懒挂载）。
    """
    load_vec_extension(conn)
    ensure_vec_table(conn)
    return conn


def _should_flush(batch: list[tuple[str, str]], batch_chars: int, next_len: int) -> bool:
    """批切分判定（纯函数，live 内存教训的落地，见 index_documents 注释）。

    三条预算任一超限即切批：总字符 64k / 条数 64 / 填充放大 24k
    （并入下一条后的批内最长 >1.5k 字符时才启用：``条数 × 批内最长``
    ——批按最长序列 pad，短文混长文批的注意力中间量按该乘积放大）。
    """
    if batch_chars + next_len > 64_000:
        return True
    if len(batch) >= 64:
        return True
    new_max = max(max(len(text) for _doc, text in batch), next_len)
    return new_max > 1_500 and (len(batch) + 1) * new_max > 24_000


def index_documents(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    *,
    capture_id: str | None = None,
    rebuild: bool = False,
    doc_ids: Sequence[str] | None = None,
) -> int:
    """把 documents 落进向量索引，返回本次索引行数。

    - 读 documents（``capture_id`` / ``doc_ids`` 过滤可选，二者可叠加；
      ``doc_ids`` 是 R03-T08 公开的**显式集合参数**——调用方自己收窄选取
      （如「当前派生集合」）时不再需要在调用侧复刻批切分/UPSERT 私有
      实现；按 doc_id 排序保证确定性）→ 批量 embed → 逐行 UPSERT（实装为
      ``DELETE`` + ``INSERT`` 两步：``INSERT OR REPLACE`` 在 vec0 0.1.9
      上实测触发 UNIQUE 约束错误，见模块 docstring；幂等：二跑行数不变）；
    - ``rebuild=True`` 先 ``DELETE`` 全量再插（清陈旧行——documents 删除
      后旧向量会留到下一次 rebuild，索引是可重建派生物，Q11）；
    - **doc 文本 strip 后为空 → 跳过**（不进索引，也不报错）；``doc_ids``
      里不存在的 doc_id 同样静默跳过（UPSERT 语义：只保证给定集合已入
      索引，不负责报账库中不存在的 id——调用方自行核对来源）；
    - 显式动作，不挂在 deep_read/落库管线上（模型加载重）；结束统一
      commit。
    """
    _require_vec_table(conn)
    _ensure_extension(conn)
    _require_dim(provider)

    # 选取分支（固定字面量语句 + 占位符；doc_ids 归一：strip/去空/保序去重）
    clean_ids: tuple[str, ...] = ()
    if doc_ids is not None:
        seen: dict[str, None] = {}
        for raw in doc_ids:
            if isinstance(raw, str) and raw.strip():
                seen.setdefault(raw.strip(), None)
        clean_ids = tuple(seen)
    if doc_ids is not None and not clean_ids:
        if rebuild:
            assert VEC_TABLE == "vec_docs"
            conn.execute("DELETE FROM vec_docs")
            _clear_all_pending_vec_deletes(conn)
            conn.commit()
        return 0
    if doc_ids is not None and capture_id is not None:
        id_placeholders = ",".join("?" * len(clean_ids))
        sql = f"SELECT doc_id, text FROM documents WHERE capture_id = ? AND doc_id IN ({id_placeholders}) ORDER BY doc_id"  # noqa: E501
        params: tuple[str, ...] = (capture_id, *clean_ids)
    elif doc_ids is not None:
        id_placeholders = ",".join("?" * len(clean_ids))
        sql = f"SELECT doc_id, text FROM documents WHERE doc_id IN ({id_placeholders}) ORDER BY doc_id"  # noqa: E501
        params = clean_ids
    elif capture_id:
        sql = "SELECT doc_id, text FROM documents WHERE capture_id = ? ORDER BY doc_id"
        params = (capture_id,)
    else:
        sql = "SELECT doc_id, text FROM documents ORDER BY doc_id"
        params = ()
    rows = conn.execute(sql, params).fetchall()
    source_snapshot = [(str(row[0]), str(row[1])) for row in rows]

    # Compute embeddings before opening the write transaction so slow or failed
    # inference never leaves vec_docs wiped or holds SQLite write locks.
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as packed:
        ids: list[str] = []
        for doc_id, vector in _encoded_rows(provider, rows):
            ids.append(doc_id)
            packed.write(vector)

        started_tx = False
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            current_snapshot = [
                (str(row[0]), str(row[1])) for row in conn.execute(sql, params).fetchall()
            ]
            if current_snapshot != source_snapshot:
                raise SourceChanged
            assert VEC_TABLE == "vec_docs"
            if rebuild:
                conn.execute("DELETE FROM vec_docs")
                _clear_all_pending_vec_deletes(conn)
            elif capture_id is None and doc_ids is None:
                # Full orphan sweep only in explicit full-index calls (index_all).
                conn.execute(
                    "DELETE FROM vec_docs WHERE NOT EXISTS "
                    "(SELECT 1 FROM documents d WHERE d.doc_id = vec_docs.doc_id)"
                )
                _clear_all_pending_vec_deletes(conn)
            packed.seek(0)
            for doc_id in ids:
                _store_vector(conn, doc_id, packed.read(EMBEDDING_DIM * 4))
            _bump_vec_generation(conn)
            conn.commit()
        except BaseException:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise
    return len(ids)


class SourceChanged(Exception):
    """The current document set changed during offline inference."""


def index_current_capture(
    conn: sqlite3.Connection, provider: EmbeddingProvider, capture_id: str
) -> int:
    """Build outside the write lock, then replace only the still-current document set."""
    with prepare_capture_vectors(conn, provider, capture_id) as publish, conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        return publish()


@contextmanager
def prepare_capture_vectors(
    conn: sqlite3.Connection, provider: EmbeddingProvider, capture_id: str
) -> Iterator[Callable[[], int]]:
    """Yield a one-shot publish step so the job and vectors share a short transaction."""
    open_vec(conn)
    _require_dim(provider)
    sql_docs = """SELECT doc_id, text FROM documents WHERE capture_id=?
        AND (derivation_id IS NULL OR derivation_id IN (
            SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1
        )) ORDER BY doc_id"""
    source = conn.execute(sql_docs, (capture_id,)).fetchall()
    # At most 8 MiB of packed vectors in RAM. Larger results use a private temporary
    # file for the lifetime of this operation. Source text is never written there.
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as packed:
        ids = []
        for doc_id, vector in _encoded_rows(provider, source):
            ids.append(doc_id)
            packed.write(vector)

        def publish() -> int:
            if not conn.in_transaction:
                raise RuntimeError("Publishing vectors requires a write transaction")
            if source != conn.execute(sql_docs, (capture_id,)).fetchall():
                raise SourceChanged
            # Targeted cleanup only: drain recorded deleted IDs for this capture
            # (PK-checked) and drop superseded derivation vectors. Historical
            # capture vectors stay intact for include_history=True.
            _drain_deleted_vectors(conn, capture_id)
            conn.execute(
                "DELETE FROM vec_docs WHERE doc_id IN (SELECT doc_id FROM documents "
                "WHERE capture_id=? AND derivation_id IS NOT NULL AND derivation_id NOT IN "
                "(SELECT derivation_id FROM derived_sets WHERE kind='extraction' "
                "AND is_current=1))",
                (capture_id,),
            )
            packed.seek(0)
            for doc_id in ids:
                _store_vector(conn, doc_id, packed.read(EMBEDDING_DIM * 4))
            _bump_vec_generation(conn)
            return len(ids)

        yield publish


def record_deleted_doc_ids(
    conn: sqlite3.Connection, capture_id: str, doc_ids: Sequence[str]
) -> None:
    """Record physically deleted document IDs per capture in catalog_meta (no DDL/vec import)."""
    cleaned = tuple(dict.fromkeys(d for d in doc_ids if isinstance(d, str) and d))
    if not cleaned or not _table_exists(conn, "catalog_meta"):
        return
    key = f"{PENDING_VEC_DELETES_PREFIX}{capture_id}"
    row = conn.execute("SELECT value FROM catalog_meta WHERE key = ?", (key,)).fetchone()
    existing: list[str] = []
    if row is not None:
        try:
            loaded = json.loads(row[0])
            if isinstance(loaded, list) and all(isinstance(x, str) for x in loaded):
                existing = loaded
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES (?, '1')",
                    (_PENDING_VEC_DELETES_OVERFLOW_KEY,),
                )
                conn.execute("DELETE FROM catalog_meta WHERE key = ?", (key,))
                return
        except (TypeError, ValueError):
            conn.execute(
                "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES (?, '1')",
                (_PENDING_VEC_DELETES_OVERFLOW_KEY,),
            )
            conn.execute("DELETE FROM catalog_meta WHERE key = ?", (key,))
            return
    merged = list(dict.fromkeys((*existing, *cleaned)))
    if len(merged) > _MAX_PENDING_VEC_DELETES:
        conn.execute(
            "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES (?, '1')",
            (_PENDING_VEC_DELETES_OVERFLOW_KEY,),
        )
        conn.execute("DELETE FROM catalog_meta WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES (?, ?)",
        (key, json.dumps(merged, separators=(",", ":"))),
    )


def _clear_all_pending_vec_deletes(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "catalog_meta"):
        return
    conn.execute(
        "DELETE FROM catalog_meta WHERE key = ? OR key LIKE ?",
        (_PENDING_VEC_DELETES_OVERFLOW_KEY, f"{PENDING_VEC_DELETES_PREFIX}%"),
    )


def _drain_deleted_vectors(conn: sqlite3.Connection, capture_id: str) -> None:
    if not _table_exists(conn, "catalog_meta"):
        return
    key = f"{PENDING_VEC_DELETES_PREFIX}{capture_id}"
    overflow = conn.execute(
        "SELECT 1 FROM catalog_meta WHERE key = ?", (_PENDING_VEC_DELETES_OVERFLOW_KEY,)
    ).fetchone()
    if overflow is not None:
        assert VEC_TABLE == "vec_docs"
        conn.execute(
            "DELETE FROM vec_docs WHERE NOT EXISTS "
            "(SELECT 1 FROM documents d WHERE d.doc_id = vec_docs.doc_id)"
        )
        _clear_all_pending_vec_deletes(conn)
        return
    row = conn.execute("SELECT value FROM catalog_meta WHERE key = ?", (key,)).fetchone()
    if row is None:
        return
    try:
        pending_ids = json.loads(row[0])
        if not isinstance(pending_ids, list) or not all(isinstance(x, str) for x in pending_ids):
            raise ValueError("invalid_pending_list")
    except (TypeError, ValueError):
        assert VEC_TABLE == "vec_docs"
        conn.execute(
            "DELETE FROM vec_docs WHERE NOT EXISTS "
            "(SELECT 1 FROM documents d WHERE d.doc_id = vec_docs.doc_id)"
        )
        conn.execute("DELETE FROM catalog_meta WHERE key = ?", (key,))
        return
    assert VEC_TABLE == "vec_docs"
    for doc_id in pending_ids:
        if not doc_id:
            continue
        # Verify via PK lookup that the ID wasn't re-inserted before deleting its vector.
        still_present = conn.execute(
            "SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if still_present is None:
            conn.execute("DELETE FROM vec_docs WHERE doc_id = ?", (doc_id,))
    conn.execute("DELETE FROM catalog_meta WHERE key = ?", (key,))


def _bump_vec_generation(conn: sqlite3.Connection) -> None:
    """Increment monotonic vector generation counter in catalog_meta (no-op if absent/read-only)."""
    if not _table_exists(conn, "catalog_meta"):
        return
    with suppress(sqlite3.OperationalError):
        conn.execute(
            "INSERT INTO catalog_meta (key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET "
            "value = CAST(COALESCE(CAST(value AS INTEGER), 0) + 1 AS TEXT)",
            (_VEC_GENERATION_KEY,),
        )


def _store_vector(conn: sqlite3.Connection, doc_id: str, vector: bytes) -> None:
    # sqlite-vec does not implement INSERT OR REPLACE.
    conn.execute("DELETE FROM vec_docs WHERE doc_id = ?", (doc_id,))
    conn.execute("INSERT INTO vec_docs (doc_id, embedding) VALUES (?, ?)", (doc_id, vector))


def _encoded_rows(
    provider: EmbeddingProvider, rows: list[sqlite3.Row]
) -> Iterator[tuple[str, bytes]]:
    """Use the same count, total length and padding budgets for both index paths."""
    import sqlite_vec

    def encode(batch: list[tuple[str, str]]) -> Iterator[tuple[str, bytes]]:
        vectors = provider.embed_texts([text for _, text in batch])
        for (doc_id, _), vector in zip(batch, vectors, strict=True):
            if len(vector) != EMBEDDING_DIM:
                raise ValueError("Unexpected embedding dimension")
            yield doc_id, sqlite_vec.serialize_float32(vector)

    batch: list[tuple[str, str]] = []
    batch_chars = 0
    for row in rows:
        text = row["text"]
        if not clean_text(text):
            continue
        if batch and _should_flush(batch, batch_chars, len(text)):
            yield from encode(batch)
            batch, batch_chars = [], 0
        batch.append((row["doc_id"], text))
        batch_chars += len(text)
    if batch:
        yield from encode(batch)


def index_all(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    *,
    rebuild: bool = False,
) -> int:
    """全量索引（无 capture 过滤；CLI 入口 P3-4/5 接这里）。"""
    return index_documents(conn, provider, rebuild=rebuild)


def query_vec(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    text: str,
    *,
    top_k: int = 20,
) -> list[tuple[str, float]]:
    """向量 KNN 查询：返回 ``(doc_id, distance)``，按 distance 升序。

    - 查询向量经 provider 生成 → serialize_float32 → vec0 KNN
      （``WHERE embedding MATCH ? ORDER BY distance LIMIT ?``，实装语法
      见模块 docstring）；
    - **distance 不是 score**：L2 距离越小越近（口径归 P3-4 归一）；
    - 空查询（strip 后为空）→ 空结果（与 keyword 引擎空查询口径一致，
      不拿零向量去排无意义的序）；
    - vec 表缺失 → ``vec_table_missing``；扩展挂不上 →
      ``extension_load_failed``。
    """
    _require_vec_table(conn)
    _ensure_extension(conn)
    _require_dim(provider)

    stripped = clean_text(text)
    if not stripped:
        return []
    import sqlite_vec

    vector = provider.embed_texts([stripped])[0]
    rows = conn.execute(
        f"SELECT doc_id, distance FROM {VEC_TABLE} "
        "WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
        (sqlite_vec.serialize_float32(vector), top_k),
    ).fetchall()
    return [(row["doc_id"], float(row["distance"])) for row in rows]


@dataclass(frozen=True)
class _InMemoryVecIndex:
    """Compact float16[1024] vec_docs snapshot (no vec0 rescore needed for >=99.8% Recall@20)."""

    doc_ids: tuple[str, ...]
    unique_capture_ids: tuple[str, ...]
    doc_capture_idx: Any  # np.ndarray[int32], shape (N,)
    vectors_f16: Any  # np.ndarray[float16], shape (N, EMBEDDING_DIM)
    sq_norms: Any  # np.ndarray[float32], shape (N,)


_IN_MEMORY_CACHE_LOCK = threading.Lock()
_IN_MEMORY_CACHE: weakref.WeakKeyDictionary[
    sqlite3.Connection,
    tuple[tuple[object, ...], tuple[object, ...] | None, _InMemoryVecIndex],
] = weakref.WeakKeyDictionary()


def _vec_content_signature(
    conn: sqlite3.Connection,
    db_id: tuple[object, ...],
    schema_version: int,
) -> tuple[object, ...] | None:
    """Lightweight content/vector generation signature immune to unrelated table writes.

    Returns ``None`` if shadow/content metadata cannot be read safely (caller falls
    back to strict fast_key invalidation). Works identically on read-only connections.
    """
    try:
        vec_sig: tuple[object, ...]
        if _table_exists(conn, f"{VEC_TABLE}_rowids"):
            row = conn.execute(
                f"SELECT COUNT(*), MAX(rowid), MIN(rowid) FROM {VEC_TABLE}_rowids"
            ).fetchone()
            vec_sig = (int(row[0]), row[1], row[2])
        else:
            return None
        doc_row = conn.execute("SELECT COUNT(*), MAX(rowid), MIN(rowid) FROM documents").fetchone()
        doc_sig = (int(doc_row[0]), doc_row[1], doc_row[2])
        vec_gen: str | None = None
        if _table_exists(conn, "catalog_meta"):
            gen_row = conn.execute(
                "SELECT value FROM catalog_meta WHERE key = ?", (_VEC_GENERATION_KEY,)
            ).fetchone()
            if gen_row is not None:
                vec_gen = str(gen_row[0])
        return (db_id, schema_version, vec_sig, doc_sig, vec_gen)
    except sqlite3.Error:
        return None


def _db_identity(conn: sqlite3.Connection) -> tuple[object, ...]:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            db_file = row[2]
            if not db_file:
                return ("memory",)
            try:
                st = os.stat(db_file)
            except OSError:
                return ("path", db_file)
            return ("file", st.st_dev, st.st_ino)
    return ("unknown",)


def _load_in_memory_index(conn: sqlite3.Connection, np: Any) -> _InMemoryVecIndex | None:
    """Stream vec_docs joined with documents.capture_id into compact float16 arrays."""
    _ensure_extension(conn)
    assert VEC_TABLE == "vec_docs"
    count = int(conn.execute("SELECT COUNT(*) FROM vec_docs").fetchone()[0])
    if count > _MAX_IN_MEMORY_VECS:
        return None
    if count == 0:
        return _InMemoryVecIndex(
            doc_ids=(),
            unique_capture_ids=(),
            doc_capture_idx=np.empty(0, dtype=np.int32),
            vectors_f16=np.empty((0, EMBEDDING_DIM), dtype=np.float16),
            sq_norms=np.empty(0, dtype=np.float32),
        )
    expected_bytes = EMBEDDING_DIM * 4
    cursor = conn.execute(
        "SELECT v.doc_id, d.capture_id, v.embedding "
        "FROM vec_docs v JOIN documents d ON d.doc_id = v.doc_id"
    )
    doc_ids: list[str] = []
    cap_to_idx: dict[str, int] = {}
    unique_caps: list[str] = []
    doc_cap_idx = np.empty(count, dtype=np.int32)
    vectors_f16 = np.empty((count, EMBEDDING_DIM), dtype=np.float16)
    sq_norms = np.empty(count, dtype=np.float32)

    pos = 0
    while True:
        batch = cursor.fetchmany(_IN_MEMORY_CHUNK_ROWS)
        if not batch:
            break
        batch_len = len(batch)
        if pos + batch_len > count:
            return None
        chunk_blobs: list[bytes] = []
        for offset, row in enumerate(batch):
            blob = row[2]
            if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) != expected_bytes:
                return None
            chunk_blobs.append(blob if isinstance(blob, bytes) else bytes(blob))
            doc_ids.append(str(row[0]))
            cid = str(row[1])
            cidx = cap_to_idx.get(cid)
            if cidx is None:
                cidx = len(unique_caps)
                cap_to_idx[cid] = cidx
                unique_caps.append(cid)
            doc_cap_idx[pos + offset] = cidx
        chunk = np.frombuffer(b"".join(chunk_blobs), dtype=np.float32).reshape(
            batch_len, EMBEDDING_DIM
        )
        if not np.isfinite(chunk).all():
            return None
        chunk_sq = np.einsum("ij,ij->i", chunk, chunk, dtype=np.float32)
        if not np.isfinite(chunk_sq).all():
            return None
        chunk_f16 = chunk.astype(np.float16)
        if not np.isfinite(chunk_f16).all():
            return None
        sq_norms[pos : pos + batch_len] = chunk_sq
        vectors_f16[pos : pos + batch_len] = chunk_f16
        pos += batch_len

    if pos == 0:
        return _InMemoryVecIndex(
            doc_ids=(),
            unique_capture_ids=(),
            doc_capture_idx=np.empty(0, dtype=np.int32),
            vectors_f16=np.empty((0, EMBEDDING_DIM), dtype=np.float16),
            sq_norms=np.empty(0, dtype=np.float32),
        )
    if pos < count:
        doc_cap_idx = doc_cap_idx[:pos].copy()
        vectors_f16 = vectors_f16[:pos].copy()
        sq_norms = sq_norms[:pos].copy()

    return _InMemoryVecIndex(
        doc_ids=tuple(doc_ids),
        unique_capture_ids=tuple(unique_caps),
        doc_capture_idx=doc_cap_idx,
        vectors_f16=vectors_f16,
        sq_norms=sq_norms,
    )


def _fallback_query_vec(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    text: str,
    *,
    top_k: int,
    allowed_capture_ids: frozenset[str] | None,
) -> list[tuple[str, float]]:
    if allowed_capture_ids is None:
        return query_vec(conn, provider, text, top_k=top_k)
    if not allowed_capture_ids or top_k <= 0:
        return []
    max_k = max(2000, top_k)
    k = min(max_k, max(top_k * 4, top_k))
    while True:
        pairs = query_vec(conn, provider, text, top_k=k)
        if not pairs:
            return []
        ids = [doc_id for doc_id, _ in pairs]
        allowed: set[str] = set()
        for i in range(0, len(ids), 256):
            chunk = ids[i : i + 256]
            placeholders = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT doc_id, capture_id FROM documents WHERE doc_id IN ({placeholders})",
                tuple(chunk),
            ).fetchall()
            for row in rows:
                if str(row[1]) in allowed_capture_ids:
                    allowed.add(str(row[0]))
        filtered = [(doc_id, dist) for doc_id, dist in pairs if doc_id in allowed]
        if len(filtered) >= top_k or len(pairs) < k or k >= max_k:
            return filtered[:top_k]
        k = min(k * 2, max_k)


def query_vec_in_memory(
    conn: sqlite3.Connection,
    provider: EmbeddingProvider,
    text: str,
    *,
    top_k: int = 20,
    allowed_capture_ids: frozenset[str] | None = None,
    allow_ephemeral: bool = False,
) -> list[tuple[str, float]]:
    """Optional float16[1024] in-memory KNN fast path with L2 distance semantics.

    Uses float16 instead of int8 because sqlite-vec 0.1.9 ``WHERE doc_id IN (...)``
    rescans chunks (~19 ms at 10k docs, slower than sqlite-vec KNN itself), whereas
    pure float16 Accelerate matmul achieves ~1.1 ms warm / Recall@20 >= 0.999 with
    zero vec0 rescore and ~19.5 MiB per 10k vectors. Only caches on persistent
    read-only connections (``_siftark_persistent_ro=True``) unless
    ``allow_ephemeral=True``. Falls back cleanly to :func:`query_vec` when
    ``conn`` is ephemeral, in a transaction, not weak-referenceable, ``numpy`` is
    unavailable, ``vec_docs`` exceeds 125,000 rows, or any vector is non-finite
    (or overflows float16). ``vec_docs`` remains float32[1024] on disk (Schema v9
    unchanged).
    """
    _require_vec_table(conn)
    _require_dim(provider)

    stripped = clean_text(text)
    if not stripped or top_k <= 0:
        return []
    if allowed_capture_ids is not None and not allowed_capture_ids:
        return []
    if conn.in_transaction:
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )
    if not allow_ephemeral and not getattr(conn, "_siftark_persistent_ro", False):
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )
    try:
        weakref.ref(conn)
    except TypeError:
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )
    try:
        import numpy as np
    except ImportError:
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )

    db_id = _db_identity(conn)
    data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
    schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    fast_key = (db_id, data_version, schema_version, conn.total_changes)

    with _IN_MEMORY_CACHE_LOCK:
        cached = _IN_MEMORY_CACHE.get(conn)
    index: _InMemoryVecIndex | None = None
    if cached is not None and cached[0] == fast_key:
        index = cached[2]
    else:
        content_sig = _vec_content_signature(conn, db_id, schema_version)
        if (
            cached is not None
            and content_sig is not None
            and cached[1] is not None
            and cached[1] == content_sig
        ):
            # Unrelated tables (agent_runs/usage_ledger/read_status) changed,
            # but vec_docs and documents are untouched: reuse the float16 matrix!
            index = cached[2]
            with _IN_MEMORY_CACHE_LOCK:
                _IN_MEMORY_CACHE[conn] = (fast_key, content_sig, index)
        else:
            loaded = _load_in_memory_index(conn, np)
            if loaded is None:
                return _fallback_query_vec(
                    conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
                )
            with _IN_MEMORY_CACHE_LOCK:
                _IN_MEMORY_CACHE[conn] = (fast_key, content_sig, loaded)
            index = loaded

    n = len(index.doc_ids)
    if n == 0:
        return []

    raw_vec = provider.embed_texts([stripped])[0]
    if len(raw_vec) != EMBEDDING_DIM:
        raise ValueError("Unexpected embedding dimension")
    q_f32 = np.asarray(raw_vec, dtype=np.float32)
    if not np.isfinite(q_f32).all():
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )
    q_sq_norm = float(np.dot(q_f32, q_f32))
    if not np.isfinite(q_sq_norm):
        return _fallback_query_vec(
            conn, provider, stripped, top_k=top_k, allowed_capture_ids=allowed_capture_ids
        )

    allowed_mask: Any = None
    if allowed_capture_ids is not None:
        allowed_mask = np.fromiter(
            (cid in allowed_capture_ids for cid in index.unique_capture_ids),
            dtype=bool,
            count=len(index.unique_capture_ids),
        )
        if not allowed_mask.any():
            return []

    candidates: list[tuple[float, str]] = []
    for start in range(0, n, _IN_MEMORY_CHUNK_ROWS):
        end = min(start + _IN_MEMORY_CHUNK_ROWS, n)
        if allowed_mask is not None:
            mask = allowed_mask[index.doc_capture_idx[start:end]]
            if not mask.any():
                continue
            local_offsets = np.flatnonzero(mask)
            sub_f16 = index.vectors_f16[start:end][local_offsets]
            sub_sq = index.sq_norms[start:end][local_offsets]
            global_offsets = start + local_offsets
        else:
            sub_f16 = index.vectors_f16[start:end]
            sub_sq = index.sq_norms[start:end]
            global_offsets = None

        dots = sub_f16.astype(np.float32) @ q_f32
        sq_dists = np.maximum(0.0, sub_sq + q_sq_norm - 2.0 * dots)
        take = min(top_k, len(sq_dists))
        if len(sq_dists) > take:
            chosen = np.argpartition(sq_dists, take - 1)[:take]
        else:
            chosen = np.arange(len(sq_dists))
        for local_pos in chosen:
            gpos = int(global_offsets[local_pos]) if global_offsets is not None else (
                start + int(local_pos)
            )
            candidates.append((float(sq_dists[local_pos]), index.doc_ids[gpos]))

    if not candidates:
        return []
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(doc_id, float(sq_dist**0.5)) for sq_dist, doc_id in candidates[:top_k]]
