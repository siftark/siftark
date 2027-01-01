"""catalog.sqlite 连接与 user_version 迁移工具（任务卡 P1-T3）。

用法::

    conn = init_db(path)   # 新库建到最新已知版本，旧库迁到最新
    conn = connect(path)   # 每次连接强制 PRAGMA foreign_keys=ON
    migrate(conn)          # 后续版本升级（schema.MIGRATIONS 注册表）

迁移纪律（执行计划 §9 第 3 条）：schema 冻结，必须改表时在
schema.MIGRATIONS 注册新版本，不改旧表。旧代码遇到新库
（user_version 高于代码已知最新）raise MigrationError，防止误用。
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from siftark.catalog import schema


class MigrationError(RuntimeError):
    """user_version 迁移被拒绝或失败（降级、未知版本、库比代码新）。"""


#: user_version 赋值的 PRAGMA 不支持绑定参数：版本号是本模块 MIGRATIONS
#: 定义的有限小整数，用字面语句表逐版写死（新增迁移版本时同步扩充，
#: 越界即 MigrationError——杜绝任何动态拼接 SQL）
_PRAGMA_VERSION_SQL: dict[int, str] = {
    1: "PRAGMA user_version = 1",
    2: "PRAGMA user_version = 2",
    3: "PRAGMA user_version = 3",
    4: "PRAGMA user_version = 4",
    5: "PRAGMA user_version = 5",
    6: "PRAGMA user_version = 6",
    7: "PRAGMA user_version = 7",
    8: "PRAGMA user_version = 8",
    9: "PRAGMA user_version = 9",
}


def _pragma_user_version_sql(version: int) -> str:
    """迁移目标版本 → 字面 PRAGMA 语句；未收录版本拒绝（防动态拼接）。"""
    sql = _PRAGMA_VERSION_SQL.get(int(version))
    if sql is None:
        msg = f"user_version={version} 超出 _PRAGMA_VERSION_SQL 收录范围，请同步扩充"
        raise MigrationError(msg)
    return sql


class _CatalogConnection(sqlite3.Connection):
    """Weak-referenceable sqlite3.Connection subclass for per-connection caches."""

    _siftark_persistent_ro: bool = False


def connect(path: str | Path) -> sqlite3.Connection:
    """打开 catalog.sqlite 连接：强制外键 + sqlite3.Row 行工厂。

    sqlite3 默认**每连接**关闭外键，因此每次 connect 都执行
    ``PRAGMA foreign_keys=ON`` 并读回断言生效，不生效即失败关闭连接。

    busy timeout 显式抬到 30s（R14-T01）：默认 5s 下，后台 index 任务
    （本地向量构建持写事务）与用户快速连续导入/抓取并发时会以
    ``database is locked`` 直接失败——本地单用户场景宁可写者排队等待。
    """
    conn = sqlite3.connect(path, timeout=30.0, factory=_CatalogConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-4096")
    path_str = str(path)
    if path_str != ":memory:" and "mode=ro" not in path_str:
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
    enabled = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if enabled != 1:
        conn.close()
        msg = f"PRAGMA foreign_keys=ON 未生效（读回值 {enabled}）: {path}"
        raise RuntimeError(msg)
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    """读 ``PRAGMA user_version``（迁移工具以此为准）。"""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(path: str | Path) -> sqlite3.Connection:
    """建库到代码已知最新版本（等价于 migrate 到最新），返回打开的连接。"""
    conn = connect(path)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection, target: int | None = None) -> int:
    """按 schema.MIGRATIONS 有序逐版迁移，返回迁移后的 user_version。

    - target=None 迁到代码已知最新版本。
    - 每版迁移与 ``PRAGMA user_version = n`` 写在同一事务内
      （BEGIN ... COMMIT），失败回滚且版本不变。
    - 禁止降级（target < 当前版本）→ MigrationError。
    - 库版本高于代码已知最新 → MigrationError（防旧代码误用新库）。
    - 要求连接当前不在未决事务中（BEGIN 会因嵌套失败）。
    """
    migrations = schema.MIGRATIONS
    latest = max(migrations)
    current = current_version(conn)
    if current > latest:
        msg = f"库 user_version={current} 高于代码已知最新版本 {latest}，拒绝使用"
        raise MigrationError(msg)
    if target is None:
        target = latest
    if target < 0:
        msg = f"非法 target={target}：不能为负"
        raise MigrationError(msg)
    if target > latest:
        msg = f"target={target} 超出代码已知最新版本 {latest}"
        raise MigrationError(msg)
    if target < current:
        msg = f"禁止降级：当前 user_version={current}，target={target}"
        raise MigrationError(msg)
    for version in range(current + 1, target + 1):
        step = migrations.get(version)
        if step is None:
            msg = f"缺少 {version} 的迁移函数（MIGRATIONS 注册表断档）"
            raise MigrationError(msg)
        conn.execute("BEGIN IMMEDIATE")
        try:
            locked_current = current_version(conn)
            if locked_current > latest:
                msg = f"库 user_version={locked_current} 高于代码已知最新版本 {latest}，拒绝使用"
                raise MigrationError(msg)
            if locked_current >= version:
                conn.rollback()
                continue
            step(conn)
            conn.execute(_pragma_user_version_sql(version))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return target
