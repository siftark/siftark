"""user_version v2 → v3 迁移（任务卡 P3-3）：vec_docs 向量虚表（可选组件）。

v3 不改任何 v1/v2 表（schema 冻结纪律，执行计划 §9 第 3 条），只新增：

1. ``vec_docs``：sqlite-vec 的 vec0 虚表（``doc_id TEXT PRIMARY KEY,
   embedding float[1024]``，DDL 在 search.vecindex.VEC_DOCS_DDL 单一来源）；
2. ``catalog_meta``：键值小表（key TEXT PRIMARY KEY, value TEXT NOT NULL），
   本版用途是**可选组件 marker**（见下），P3-4 可继续用它记索引构建时的
   模型名/版本（索引元数据的天然落点）。

**可选组件迁移策略**（决策记录进任务报告）：迁移先尝试挂 sqlite-vec
扩展；失败（如未来 CI / 异机没有 sqlite-vec）→ **跳过 vec 表创建**，
只在 catalog_meta 记 ``('vec_extension', 'unavailable')``，user_version
照常升 3——迁移不因可选组件阻塞主库升级。vec 表缺失时
``vecindex.query_vec / index_documents`` 抛 ``VecIndexError``
（category='vec_table_missing'）如实提示：装好 sqlite-vec 后跑
``clipctl reindex`` 即自愈补建——reindex 入口经
:func:`siftark.search.vecindex.open_vec` 挂扩展+建表，并把
``vec_extension`` marker 修正回 ``ok``（成功路径记
``('vec_extension', 'ok')``），无需重跑迁移，随后索引即重建。

幂等：catalog_meta / vec_docs 都 ``IF NOT EXISTS``，marker
``INSERT OR REPLACE``；已到 v3 的库不会被 db.migrate 再调本迁移。
"""

from __future__ import annotations

import sqlite3

from siftark.search.vecindex import VecIndexError, ensure_vec_table, load_vec_extension

__all__ = ["CATALOG_META_DDL", "apply_v3"]

#: v3 新增的键值表（marker 与后续索引元数据；不改旧表，走新表新版本）
CATALOG_META_DDL = (
    "CREATE TABLE IF NOT EXISTS catalog_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
)


def apply_v3(conn: sqlite3.Connection) -> None:
    """应用 v3：catalog_meta + 尝试建 vec_docs（无扩展则记 marker 跳过）。

    由 schema.MIGRATIONS[3] 注册、db.migrate() 在事务内调用（与
    ``PRAGMA user_version = 3`` 同事务提交）；不直接外部调用。
    """
    conn.execute(CATALOG_META_DDL)
    try:
        load_vec_extension(conn)
    except VecIndexError:
        # extension_load_failed（load_vec_extension 已把任何挂载失败归一为该
        # 脱敏类别）→ 如实记 marker，跳过 vec 表创建，user_version 照常升 3
        conn.execute(
            "INSERT OR REPLACE INTO catalog_meta (key, value)"
            " VALUES ('vec_extension', 'unavailable')"
        )
        return
    ensure_vec_table(conn)
    conn.execute(
        "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES ('vec_extension', 'ok')"
    )
