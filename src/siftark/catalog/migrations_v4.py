"""user_version v3 → v4 迁移（任务卡 R02-T01）：个人整理信息三张新表。

v4 不改任何 v1/v2/v3 表（schema 冻结纪律），只新增（契约
``docs/superpowers/specs/2026-10-06-collection-library-contracts.md`` §1.1）：

1. ``resource_user_state``：资源级个人整理状态（已读/置顶/软移除/标题
   覆盖）。稀疏行——用户首次整理动作才 INSERT，无行 = 默认值；迁移不
   回填全表，老库升级零行数变化。
2. ``capture_progress``：阅读/播放进度，**绑定 capture**（重抓产生新
   capture 后不自动套用旧进度）。track=``article|media``；position JSON：
   article=``{"doc_id","ord"}``，media=``{"artifact_id","ms"}``。
3. ``link_checks``：手动链接检查历史（追加行，"最近检查时间"取每资源
   最新一行）；健康检查不是 capture，不产生 artifacts。method=
   ``head|get_headers``；status_class=``ok|redirect|gone|forbidden|
   login_required|server_error|network_error|timeout``。

幂等：三张表与索引全部 ``IF NOT EXISTS``；已到 v4 的库不会被
db.migrate() 再调本迁移。全程字面 SQL（Mimosa 闸门）。
"""

from __future__ import annotations

import sqlite3

__all__ = ["MIGRATIONS_V4_STATEMENTS", "apply_v4"]

#: v4 新增语句（按序执行；字面 DDL，含注释透传）
MIGRATIONS_V4_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS resource_user_state (
      resource_id TEXT PRIMARY KEY REFERENCES resources(resource_id),
      read_status TEXT NOT NULL DEFAULT 'unread',  -- unread|read；视频 UI 文案=待看/看过，含义统一
      pinned INTEGER NOT NULL DEFAULT 0,
      removed_at TEXT,                             -- 软移除时间，NULL=未移除；仅改可见性，原件保留
      title_override TEXT,                         -- 用户标题覆盖，NULL=用来源标题
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS capture_progress (
      capture_id TEXT NOT NULL REFERENCES captures(capture_id),
      track TEXT NOT NULL,                         -- article|media
      position TEXT NOT NULL,                      -- JSON 定位（见模块 docstring）
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
      PRIMARY KEY (capture_id, track)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS link_checks (
      check_id TEXT PRIMARY KEY,
      resource_id TEXT NOT NULL REFERENCES resources(resource_id),
      checked_at TEXT NOT NULL,
      method TEXT NOT NULL,                        -- head|get_headers
      status_class TEXT NOT NULL,                  -- 枚举见模块 docstring
      final_url TEXT,
      note TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_link_checks_resource ON link_checks(resource_id, checked_at)",
)


def apply_v4(conn: sqlite3.Connection) -> None:
    """应用 v4：三张个人整理信息表 + link_checks 索引。

    由 schema.MIGRATIONS[4] 注册、db.migrate() 在事务内调用（与
    ``PRAGMA user_version = 4`` 同事务提交）；不直接外部调用。任何语句
    异常由 db.migrate() 回滚，user_version 保持 3。
    """
    for statement in MIGRATIONS_V4_STATEMENTS:
        conn.execute(statement)
