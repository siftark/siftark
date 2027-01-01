"""派生集合管理（R03-T02，契约 §1.2/§4.4）——历史 doc_id 解析与当前集合。

**事务契约（与 attach_note 同款）**：本模块全部函数只写不 commit，由
调用方决定事务边界并 commit；连接以 ``catalog_connection``/短生命周期
会话传入。

集合语义：

- ``documents.derivation_id`` 只引用 **extraction** 集合（index/summary
  派生不产生新 documents 行，其集合行仅用于 revision 追踪与当前选择）。
- 存量行 ``derivation_id IS NULL`` = capture 首次写入集合，**等价 current**
  （不回填）；首次对该 capture 重建 extraction 时，``new_derivation`` 先
  把隐式 legacy 集合物化（revision 1，收编全部 NULL 行，doc_id/text 不变）
  再创建新集合并翻 current 位。此后 NULL 行不再存在，查询条件保持简单：
  「当前集合 = ``derivation_id IS NULL``（从未重建）或所属集合 is_current=1」。

SQL 纪律（Mimosa 闸门）：语句一律单行字面量赋局部变量再 execute，参数
占位符绑定。其他模块（检索/摘要）需要「当前集合」过滤时，请把
``CURRENT_DOCS_CONDITION_TEXT`` 的文本**内联**进自己的单行语句，不要用
f-string 拼接本常量。
"""

from __future__ import annotations

import sqlite3

from siftark.contracts import DerivationKind, ResolvedDoc
from siftark.jobs.ulid import new_ulid

__all__ = [
    "CURRENT_DOCS_CONDITION_TEXT",
    "current_derivation",
    "current_doc_ids",
    "legacy_row_count",
    "list_derivations",
    "new_derivation",
    "resolve_doc",
]

#: 「当前集合 documents」过滤条件的**文档性文本**（契约 §1.2 语义）——
#: 消费方把它逐字内联进自己的单行 SQL（勿 f-string 拼接本常量）。
CURRENT_DOCS_CONDITION_TEXT = "(documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1))"  # noqa: E501


def _kind_value(kind: DerivationKind | str) -> str:
    """入参 → 封闭集校验后的 kind 字符串（未知值 ValueError，不静默收编）。"""
    return DerivationKind.value_of(str(kind)).value


def new_derivation(
    conn: sqlite3.Connection,
    capture_id: str,
    kind: DerivationKind | str,
    *,
    basis: str | None = None,
) -> str:
    """创建该 (capture, kind) 的下一个派生集合并置为 current，返回 derivation_id。

    首次重建 extraction 时先物化 legacy 集合（revision 1，is_current=0）
    并收编该 capture 全部 ``derivation_id IS NULL`` 的 documents 行
    （只赋集合 ID，doc_id/text/ord 等一律不动）。调用方 commit。
    """
    k = _kind_value(kind)
    sql_next_rev = "SELECT COALESCE(MAX(revision), 0) + 1 AS next FROM derived_sets WHERE capture_id=? AND kind=?"  # noqa: E501
    sql_insert_set = "INSERT INTO derived_sets (derivation_id, capture_id, kind, revision, is_current, basis) VALUES (?, ?, ?, ?, ?, ?)"  # noqa: E501
    sql_flip_old = "UPDATE derived_sets SET is_current=0 WHERE capture_id=? AND kind=? AND is_current=1"  # noqa: E501
    sql_adopt_null = "UPDATE documents SET derivation_id=? WHERE capture_id=? AND derivation_id IS NULL"  # noqa: E501
    next_rev = int(conn.execute(sql_next_rev, (capture_id, k)).fetchone()["next"])
    if k == DerivationKind.EXTRACTION.value and next_rev == 1:
        # 隐式 legacy 集合物化：revision 1 = capture 首次写入（NULL 行）
        legacy_id = new_ulid()
        conn.execute(sql_insert_set, (legacy_id, capture_id, k, 1, 0, None))
        conn.execute(sql_adopt_null, (legacy_id, capture_id))
        next_rev = 2
    conn.execute(sql_flip_old, (capture_id, k))
    derivation_id = new_ulid()
    conn.execute(sql_insert_set, (derivation_id, capture_id, k, next_rev, 1, basis))
    return derivation_id


def current_derivation(
    conn: sqlite3.Connection, capture_id: str, kind: DerivationKind | str
) -> str | None:
    """该 (capture, kind) 的当前集合 ID；从未建集合（legacy NULL 语义）→ None。"""
    k = _kind_value(kind)
    sql = "SELECT derivation_id FROM derived_sets WHERE capture_id=? AND kind=? AND is_current=1"  # noqa: E501
    row = conn.execute(sql, (capture_id, k)).fetchone()
    return None if row is None else row["derivation_id"]


def list_derivations(
    conn: sqlite3.Connection, capture_id: str, kind: DerivationKind | str
) -> list[sqlite3.Row]:
    """该 (capture, kind) 的全部集合行（revision 升序）。"""
    k = _kind_value(kind)
    sql = "SELECT derivation_id, capture_id, kind, revision, is_current, basis, created_at FROM derived_sets WHERE capture_id=? AND kind=? ORDER BY revision"  # noqa: E501
    return conn.execute(sql, (capture_id, k)).fetchall()


def current_doc_ids(conn: sqlite3.Connection, capture_id: str) -> list[str]:
    """该 capture 当前有效集合的全部 doc_id（NULL 语义见模块 docstring）。"""
    sql = "SELECT doc_id FROM documents WHERE capture_id=? AND (derivation_id IS NULL OR derivation_id IN (SELECT derivation_id FROM derived_sets WHERE capture_id=? AND kind='extraction' AND is_current=1))"  # noqa: E501
    rows = conn.execute(sql, (capture_id, capture_id))
    return [r["doc_id"] for r in rows.fetchall()]


def resolve_doc(conn: sqlite3.Connection, doc_id: str) -> ResolvedDoc | None:
    """历史 doc_id 解析（契约 §4.4）：任意 doc_id（含非 current 集合）按主键
    直读；``current`` 标注其集合是否仍有效。doc_id 不存在 → None（调用方
    给具体错误，不回退最新 capture）。"""
    sql_doc = "SELECT doc_id, capture_id, text, ord, kind, origin, section, anchor, meta, start_ms, end_ms, derivation_id FROM documents WHERE doc_id=?"  # noqa: E501
    row = conn.execute(sql_doc, (doc_id,)).fetchone()
    if row is None:
        return None
    revision: int | None = None
    current = True  # derivation_id IS NULL = capture 首次写入集合（等价 current）
    if row["derivation_id"] is not None:
        sql_set = "SELECT revision, is_current FROM derived_sets WHERE derivation_id=?"  # noqa: E501
        ds = conn.execute(sql_set, (row["derivation_id"],)).fetchone()
        revision = None if ds is None else int(ds["revision"])
        current = False if ds is None else bool(ds["is_current"])
    sql_resource = "SELECT resource_id FROM captures WHERE capture_id=?"  # noqa: E501
    cap = conn.execute(sql_resource, (row["capture_id"],)).fetchone()
    resource_id = "" if cap is None else cap["resource_id"]
    return ResolvedDoc(
        doc_id=row["doc_id"],
        capture_id=row["capture_id"],
        resource_id=resource_id,
        text=row["text"],
        ord=row["ord"],
        kind=row["kind"],
        origin=row["origin"],
        section=row["section"],
        anchor=row["anchor"],
        meta=row["meta"],
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        current=current,
        derivation_id=row["derivation_id"],
        revision=revision,
    )


def legacy_row_count(conn: sqlite3.Connection, capture_id: str) -> int:
    """该 capture 仍为 NULL（未收编）的 documents 行数——迁移/巡检诊断用。"""
    sql = "SELECT COUNT(*) AS n FROM documents WHERE capture_id=? AND derivation_id IS NULL"  # noqa: E501
    return int(conn.execute(sql, (capture_id,)).fetchone()["n"])
