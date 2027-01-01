"""catalog.sqlite 的 DDL 基线与迁移注册表（任务卡 P1-T3；v2 = P3-1；v3 = P3-3）。

DDL_VERSION_1 逐字采用执行计划 docs/EXECUTION_PLAN.md §3.3 的 SQL 原文
（八张表：resources / captures / artifacts / jobs / documents /
docs_fts(FTS5 虚表, trigram) / relations / user_notes）。表名、列名、
类型、默认值、UNIQUE 约束一字不差；测试 test_ddl_verbatim.py 逐字节核对。

`PRAGMA user_version` 语句不拼进 DDL，由 db.migrate() 在同一事务内执行
（迁移失败回滚，版本号不变）。

schema 冻结纪律（执行计划 §9 第 3 条）：发现必须改表时，在 MIGRATIONS
注册新版本（version -> callable），不改旧 DDL、不改旧表。

版本史：

- v1（P1-T3）：§3.3 八表基线；
- v2（P3-1，migrations_v2.apply_v2）：FTS 增量同步——documents 上三个
  触发器（insert/delete/update-of-text → docs_fts）+ 迁移末尾一次全量
  rebuild；不改任何 v1 表。
- v3（P3-3，migrations_v3.apply_v3）：向量索引——新增 vec_docs（vec0
  虚表，1024 维）与 catalog_meta（键值表）；sqlite-vec 属**可选组件**，
  无扩展环境记 marker 跳过 vec 表、user_version 照常升 3（详见
  migrations_v3 模块 docstring）；不改任何 v1/v2 表。
"""

# ruff: noqa: E501
# ↑ 本文件豁免行长检查：DDL 必须与执行计划 §3.3 逐字一致，其中
#   artifacts.kind 的列内注释在计划原文里就有 123 字符，改字/换行
#   即违反「一字不差」纪律。

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping

from siftark.catalog.migrations_v2 import apply_v2
from siftark.catalog.migrations_v3 import apply_v3
from siftark.catalog.migrations_v4 import apply_v4
from siftark.catalog.migrations_v5 import apply_v5
from siftark.catalog.migrations_v6 import apply_v6
from siftark.catalog.migrations_v7 import apply_v7
from siftark.catalog.migrations_v8 import apply_v8
from siftark.catalog.migrations_v9 import apply_v9

DDL_VERSION_1: str = """\
CREATE TABLE resources (
  resource_id TEXT PRIMARY KEY,
  platform TEXT NOT NULL,
  native_id TEXT NOT NULL,
  part_id TEXT,                       -- 分P/分集身份，参与去重
  content_type TEXT NOT NULL,
  title TEXT, author TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(platform, native_id, part_id)
);

CREATE TABLE captures (
  capture_id TEXT PRIMARY KEY,
  resource_id TEXT NOT NULL REFERENCES resources(resource_id),
  submitted_url TEXT NOT NULL,
  resolved_page_url TEXT,
  captured_at TEXT NOT NULL,
  access_state TEXT NOT NULL,
  adapter TEXT, adapter_revision TEXT,
  coverage_mode TEXT NOT NULL,
  coverage_complete INTEGER NOT NULL DEFAULT 0,
  missing TEXT NOT NULL DEFAULT '[]',  -- JSON array
  published_at TEXT,
  dir TEXT NOT NULL
);

CREATE TABLE artifacts (
  artifact_id TEXT PRIMARY KEY,
  capture_id TEXT NOT NULL REFERENCES captures(capture_id),
  kind TEXT NOT NULL,     -- source_html|source_text|transcript_raw|transcript_readable|summary|audio|frame|screenshot|note
  path TEXT NOT NULL, mime TEXT, bytes INTEGER, sha256 TEXT,
  model_revision TEXT, prompt_version TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE jobs (
  job_id TEXT PRIMARY KEY,
  resource_id TEXT REFERENCES resources(resource_id),
  capture_id TEXT REFERENCES captures(capture_id),
  kind TEXT NOT NULL,     -- capture|asr|vision|summarize|index|export
  state TEXT NOT NULL,    -- 状态机见 §3.5
  permissions TEXT NOT NULL,           -- JSON 快照：本任务获批范围
  attempts INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 3,
  last_error TEXT,                     -- 必须脱敏
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- 检索单元：文章按段落、转写按时间片段
CREATE TABLE documents (
  doc_id TEXT PRIMARY KEY,
  capture_id TEXT NOT NULL REFERENCES captures(capture_id),
  ord INTEGER,                    -- 段落序
  start_ms INTEGER, end_ms INTEGER,  -- 视频片段定位
  text TEXT NOT NULL
);

CREATE VIRTUAL TABLE docs_fts USING fts5(
  text, content='documents', content_rowid='rowid', tokenize='trigram'
);

CREATE TABLE relations (
  src_resource_id TEXT NOT NULL, dst_resource_id TEXT NOT NULL,
  type TEXT NOT NULL, note TEXT,
  PRIMARY KEY (src_resource_id, dst_resource_id, type)
);

CREATE TABLE user_notes (   -- 用户笔记与标签必须可导出，独立于可重建索引
  note_id TEXT PRIMARY KEY,
  resource_id TEXT NOT NULL REFERENCES resources(resource_id),
  kind TEXT NOT NULL,     -- note|tag
  body TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def _statements(sql: str) -> Iterator[str]:
    """把 DDL 文本按 ';' 拆成可执行语句（本 DDL 的字符串/注释里不含分号）。

    跳过空块与纯注释块，其余原样交给 conn.execute()——注释随语句透传，
    保证执行的 SQL 与 §3.3 原文一致。
    """
    for chunk in sql.split(";"):
        lines = chunk.splitlines()
        significant = [ln for ln in lines if ln.strip() and not ln.strip().startswith("--")]
        if not significant:
            continue
        yield chunk


def _apply_v1(conn: sqlite3.Connection) -> None:
    """应用 v1 DDL（建八张表）。user_version 写入由 db.migrate() 负责。"""
    for statement in _statements(DDL_VERSION_1):
        conn.execute(statement)


# 迁移注册表：version -> 迁移函数。未来 schema 变更新增条目（6, 7, ...），不改旧函数。
# v2 = P3-1：documents → docs_fts 同步触发器 + 全量 rebuild（见 migrations_v2）。
# v3 = P3-3：vec_docs 向量虚表 + catalog_meta（可选组件降级，见 migrations_v3）。
# v4 = R02-T01：个人整理信息三表（整理状态/绑定 capture 的进度/链接检查历史，
# 见 migrations_v4 与 docs/superpowers/specs/2026-10-06-collection-library-contracts.md）。
# v5 = R03-T02：知识结构与协作存储（documents 内容块列/derived_sets/capture_quality/
# topics/topic_members/user_notes 协作列/jobs lease 列/approval_requests/save_intent，
# 见 migrations_v5 与 docs/superpowers/specs/2026-10-06-url-knowledge-agent-contracts.md）。
MIGRATIONS: Mapping[int, Callable[[sqlite3.Connection], None]] = {
    1: _apply_v1,
    2: apply_v2,
    3: apply_v3,
    4: apply_v4,
    5: apply_v5,
    6: apply_v6,
    7: apply_v7,
    8: apply_v8,
    9: apply_v9,
}
