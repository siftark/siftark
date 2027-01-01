"""user_version v1 → v2 迁移（任务卡 P3-1）：documents → docs_fts 同步触发器。

v2 不改任何 v1 表结构（schema 冻结纪律，执行计划 §9 第 3 条——触发器是
**新增 schema 对象**，走迁移而不是改旧 DDL/旧表），只做两件事：

1. 创建三个触发器（``IF NOT EXISTS``）维护 docs_fts 增量同步。docs_fts 是
   ``content='documents'`` 的 FTS5 外部内容表（§3.3）：对 documents 的普通
   INSERT/DELETE/UPDATE **不会**自动同步索引，必须由触发器按 SQLite 官方
   外部内容表同步模式补写（详见 https://www.sqlite.org/fts5.html）：

   - ``documents_ai``：AFTER INSERT → 新行即进索引；
   - ``documents_ad``：AFTER DELETE → 以 ``'delete'`` 维护命令按旧值移除；
   - ``documents_au``：AFTER UPDATE OF text → 先按旧值删、再进新值。

2. 迁移末尾执行一次 ``INSERT INTO docs_fts(docs_fts) VALUES('rebuild')``——
   把 v1 时代已存在的 documents 行全量灌进索引（升级即重建；documents 为空
   时 rebuild 同样是合法空操作）。

幂等性：触发器 IF NOT EXISTS；v2 库不会再被 db.migrate 调用本迁移
（user_version 已到 2）；即便手动重跑，rebuild 结果与索引现状一致，零变化。
与 drill 的显式 rebuild 命令（P1-T12，Q11 删索引重建通道）共存：rebuild
重灌全量，触发器管增量，二者互不干扰。
"""

from __future__ import annotations

import sqlite3

__all__ = ["DDL_TRIGGERS_V2", "apply_v2"]

#: v2 新增的三个触发器（触发器体内含 ';'，不能按分号拆分——整条各自执行）
DDL_TRIGGERS_V2: tuple[str, ...] = (
    """\
CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
  INSERT INTO docs_fts(rowid, text) VALUES (new.rowid, new.text);
END""",
    """\
CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
  INSERT INTO docs_fts(docs_fts, rowid, text) VALUES('delete', old.rowid, old.text);
END""",
    """\
CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE OF text ON documents BEGIN
  INSERT INTO docs_fts(docs_fts, rowid, text) VALUES('delete', old.rowid, old.text);
  INSERT INTO docs_fts(rowid, text) VALUES (new.rowid, new.text);
END""",
)


def apply_v2(conn: sqlite3.Connection) -> None:
    """应用 v2：建三个同步触发器 + 全量 rebuild 一次 FTS 索引。

    由 schema.MIGRATIONS[2] 注册、db.migrate() 在事务内调用（与
    ``PRAGMA user_version = 2`` 同事务提交，失败一起回滚）；不直接外部调用。
    """
    for statement in DDL_TRIGGERS_V2:
        conn.execute(statement)
    # v1 时代已落库的 documents 行灌进索引（升级即重建；幂等）
    conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
