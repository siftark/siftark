"""目录库（catalog.sqlite）：DDL 基线、连接与 user_version 迁移。

对应执行计划 §3.3。后续任务卡（P1-T5 抓取入库、P3-1 FTS 同步触发器等）
经本包建库/迁移；schema 冻结后改表必须走 schema.MIGRATIONS 新版本，
不改旧表（执行计划 §9 第 3 条）。
"""

from siftark.catalog.db import (
    MigrationError,
    connect,
    current_version,
    init_db,
    migrate,
)
from siftark.catalog.schema import DDL_VERSION_1, MIGRATIONS

__all__ = [
    "DDL_VERSION_1",
    "MIGRATIONS",
    "MigrationError",
    "connect",
    "current_version",
    "init_db",
    "migrate",
]
