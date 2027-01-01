"""user_version v4 → v5 迁移（任务卡 R03-T02）：知识结构与协作存储。

v5 不删任何旧表/旧列、不覆盖旧数据（契约
``docs/superpowers/specs/2026-10-06-url-knowledge-agent-contracts.md`` §1）：

1. ``documents`` 增列：kind/origin/section/anchor/meta/derivation_id——内容块
   与定位（表格行表头进 meta.headers、代码语言 meta.language、时间码精度
   meta.timecode_precision）。旧行全 NULL=legacy paragraph/source。
2. ``derived_sets``：派生集合登记（extraction/index/summary revision 与
   is_current）——历史 doc_id 解析与「默认检索当前集合」的依据。存量
   documents.derivation_id=NULL 视作 capture 首次写入集合（等价 current，
   不回填）；首次对该 capture 重建派生时由 service.derivations 建注册
   集合并收编 NULL 行（doc_id/text 不变）。
3. ``capture_quality``：分层质量报告（fetch/extract/index/summary 四层
   状态 + sections_found + missing_detail + confidence）。旧行缺失=未评估。
4. ``topics``/``topic_members``：专题（成员带加入理由与排序；删除专题
   不删资源）。``user_notes`` 增列 author/status/capture_id/doc_id/
   updated_at（作者=user|agent、确认流 status、段落批注绑定；旧行默认
   user/active）。
5. ``jobs`` 增列 owner/lease_expires_at/idempotency_key/cost_calls/
   cost_budget + claim 索引——跨进程原子认领与计费上限。
6. ``approval_requests``：人类授权审批请求（pending→approved/denied/
   expired/revoked）；MCP approve_deep_read 无可信人类批准时只建 pending。
7. ``resources`` 增列 save_intent（site_entry|page|report|file_register）。

幂等：新表/索引用 IF NOT EXISTS；ALTER ADD COLUMN 不支持 IF NOT EXISTS，
但每版迁移整体单事务（db.migrate），部分应用即回滚、user_version 不变。
全程字面 SQL、单行语句局部变量形态（Mimosa 闸门；本文件不提供动态拼接面）。
"""

from __future__ import annotations

import sqlite3

__all__ = ["apply_v5"]


def apply_v5(conn: sqlite3.Connection) -> None:
    """应用 v5：知识结构与协作存储（契约 §1 全部 DDL）。

    由 schema.MIGRATIONS[5] 注册、db.migrate() 在事务内调用（与
    ``PRAGMA user_version = 5`` 同事务提交）；不直接外部调用。任何语句
    异常由 db.migrate() 回滚，user_version 保持 4。不回填任何存量行
    （documents/derived_sets 的收编策略见 service.derivations，按需进行）。
    """
    # --- documents：内容块与定位（契约 §1.1） ---
    s = "ALTER TABLE documents ADD COLUMN kind TEXT"  # 旧行 NULL=legacy paragraph
    conn.execute(s)
    s = "ALTER TABLE documents ADD COLUMN origin TEXT"  # 旧行 NULL=source
    conn.execute(s)
    s = "ALTER TABLE documents ADD COLUMN section TEXT"  # 章节路径 JSON 数组
    conn.execute(s)
    s = "ALTER TABLE documents ADD COLUMN anchor TEXT"  # 阅读器内稳定锚点
    conn.execute(s)
    s = "ALTER TABLE documents ADD COLUMN meta TEXT"  # JSON：headers/language/timecode_precision 等
    conn.execute(s)
    s = "ALTER TABLE documents ADD COLUMN derivation_id TEXT"  # 派生集合（契约 §1.2）
    conn.execute(s)
    # --- derived_sets：派生集合（契约 §1.2） ---
    s = "CREATE TABLE IF NOT EXISTS derived_sets (derivation_id TEXT PRIMARY KEY, capture_id TEXT NOT NULL REFERENCES captures(capture_id), kind TEXT NOT NULL, revision INTEGER NOT NULL, is_current INTEGER NOT NULL DEFAULT 1, basis TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), UNIQUE (capture_id, kind, revision))"  # noqa: E501
    conn.execute(s)
    s = "CREATE INDEX IF NOT EXISTS idx_derived_sets_current ON derived_sets(capture_id, kind, is_current)"  # noqa: E501
    conn.execute(s)
    # --- capture_quality：分层质量报告（契约 §1.3） ---
    s = "CREATE TABLE IF NOT EXISTS capture_quality (capture_id TEXT PRIMARY KEY REFERENCES captures(capture_id), fetch TEXT NOT NULL, extract TEXT NOT NULL, index_status TEXT NOT NULL, summary_status TEXT NOT NULL, sections_found TEXT, missing_detail TEXT NOT NULL DEFAULT '[]', method TEXT, checked_at TEXT NOT NULL, confidence TEXT NOT NULL DEFAULT 'scoped')"  # noqa: E501
    conn.execute(s)
    # --- topics / topic_members（契约 §1.4） ---
    s = "CREATE TABLE IF NOT EXISTS topics (topic_id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"  # noqa: E501
    conn.execute(s)
    s = "CREATE TABLE IF NOT EXISTS topic_members (topic_id TEXT NOT NULL REFERENCES topics(topic_id), resource_id TEXT NOT NULL REFERENCES resources(resource_id), added_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), reason TEXT, sort_key INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (topic_id, resource_id))"  # noqa: E501
    conn.execute(s)
    # --- user_notes 增列（契约 §1.4） ---
    s = "ALTER TABLE user_notes ADD COLUMN author TEXT NOT NULL DEFAULT 'user'"
    conn.execute(s)
    s = "ALTER TABLE user_notes ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
    conn.execute(s)
    s = "ALTER TABLE user_notes ADD COLUMN capture_id TEXT REFERENCES captures(capture_id)"
    conn.execute(s)
    s = "ALTER TABLE user_notes ADD COLUMN doc_id TEXT REFERENCES documents(doc_id)"
    conn.execute(s)
    s = "ALTER TABLE user_notes ADD COLUMN updated_at TEXT"
    conn.execute(s)
    # --- jobs 增列：跨进程执行（契约 §1.5） ---
    s = "ALTER TABLE jobs ADD COLUMN owner TEXT"
    conn.execute(s)
    s = "ALTER TABLE jobs ADD COLUMN lease_expires_at TEXT"
    conn.execute(s)
    s = "ALTER TABLE jobs ADD COLUMN idempotency_key TEXT"
    conn.execute(s)
    s = "ALTER TABLE jobs ADD COLUMN cost_calls INTEGER NOT NULL DEFAULT 0"
    conn.execute(s)
    s = "ALTER TABLE jobs ADD COLUMN cost_budget INTEGER"
    conn.execute(s)
    s = "CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(state, kind)"
    conn.execute(s)
    # --- approval_requests：人类授权审批（契约 §1.5） ---
    s = "CREATE TABLE IF NOT EXISTS approval_requests (request_id TEXT PRIMARY KEY, resource_id TEXT NOT NULL REFERENCES resources(resource_id), scopes TEXT NOT NULL, requested_by TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), decided_at TEXT, decided_by TEXT, note TEXT)"  # noqa: E501
    conn.execute(s)
    s = "CREATE INDEX IF NOT EXISTS idx_approval_resource ON approval_requests(resource_id, status)"
    conn.execute(s)
    # --- resources：保存意图（契约 §2.3） ---
    s = "ALTER TABLE resources ADD COLUMN save_intent TEXT"
    conn.execute(s)
    # --- 校验 IF NOT EXISTS 表结构未被既有异常表屏蔽（CORE-BUG-11） ---
    required_columns: dict[str, frozenset[str]] = {
        "derived_sets": frozenset(
            {"derivation_id", "capture_id", "kind", "revision", "is_current", "basis", "created_at"}
        ),
        "capture_quality": frozenset(
            {
                "capture_id",
                "fetch",
                "extract",
                "index_status",
                "summary_status",
                "sections_found",
                "missing_detail",
                "method",
                "checked_at",
                "confidence",
            }
        ),
        "topics": frozenset({"topic_id", "title", "description", "created_at", "updated_at"}),
        "topic_members": frozenset({"topic_id", "resource_id", "added_at", "reason", "sort_key"}),
        "approval_requests": frozenset(
            {
                "request_id",
                "resource_id",
                "scopes",
                "requested_by",
                "status",
                "created_at",
                "decided_at",
                "decided_by",
                "note",
            }
        ),
    }
    for table, expected in required_columns.items():
        actual = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        missing = expected - actual
        if missing:
            msg = f"v5 迁移表结构冲突：{table} 缺少必需列 {sorted(missing)}"
            raise RuntimeError(msg)
