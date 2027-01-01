"""tests/search 公共夹具：离线 tmp 库（catalog v2，FTS 触发器活），零网络。

直接 SQL 造 resources / captures / documents / user_notes（绕过 capture
管线——引擎只依赖 catalog 表与触发器同步的 docs_fts）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from siftark.catalog import init_db
from siftark.jobs import new_ulid

#: 标准三资源语料的 resource_id（P3-2 测试要求：1 文章多段 / 1 转写多段
#: 时间码 / 1 仅元数据）；经 Corpus 对象暴露给测试用例
RES_ART = "01TESTART0001"  # web 文章：标题 + 4 段（目标词分散在各段）
RES_TS = "01TESTTS00001"  # bilibili 转写：标题 + 3 段（带时间码）+ 标签
RES_META = "01TESTMETA001"  # 仅元数据：标题/作者/标签，无 documents


@dataclass
class Corpus:
    """标准语料：conn + 三资源 id（见 conftest 模块 docstring）。"""

    conn: sqlite3.Connection
    art: str = RES_ART
    ts: str = RES_TS
    meta: str = RES_META


def seed_resource(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    capture_id: str | None = None,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    author: str | None = None,
    paragraphs: Sequence[str] | None = None,
    tags: Sequence[str] = (),
    coverage_mode: str = "full_text",
) -> list[str]:
    """造一个资源（可选 capture / documents / 标签），返回 doc_id 列表。

    title 非空且写 documents 时，ord=0 先写标题行（与 backfill 登记器口径
    一致）；``paragraphs=None`` 则完全不写 documents（仅元数据资源）。
    """
    conn.execute("BEGIN")
    try:
        conn.execute(
            "INSERT OR IGNORE INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title, author) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?)",
            (resource_id, platform, f"{platform}://{resource_id}", content_type, title, author),
        )
        if capture_id is not None:
            conn.execute(
                "INSERT INTO captures "
                "(capture_id, resource_id, submitted_url, resolved_page_url, captured_at, "
                "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
                "missing, published_at, dir) "
                "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p3-2', "
                "?, 1, '[]', NULL, 'articles/fake.md')",
                (capture_id, resource_id, f"https://example.com/{resource_id}", coverage_mode),
            )
        doc_ids: list[str] = []
        # documents 只在显式给 paragraphs 时写（None = 仅元数据资源，标题不落标题行）
        texts: list[str] = (
            [] if paragraphs is None else ([title] if title else []) + list(paragraphs)
        )
        for order, text in enumerate(texts):
            doc_id = new_ulid()
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
                "VALUES (?, ?, ?, NULL, NULL, ?)",
                (doc_id, capture_id, order, text),
            )
            doc_ids.append(doc_id)
        for tag in tags:
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES (?, ?, 'tag', ?)",
                (new_ulid(), resource_id, tag),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return doc_ids


@pytest.fixture
def corpus(tmp_path: Path) -> Corpus:
    """标准三资源语料（见 Corpus 与 RES_* 常量）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    seed_resource(
        conn,
        resource_id=RES_ART,
        capture_id="01TESTARTCAP1",
        platform="web",
        content_type="article",
        title="微信视频号归档研究笔记",
        author="李研究员",
        paragraphs=[
            "本文系统梳理微信视频号内容归档的实践路径与工具链选择。",
            "反向代理层采用 Caddy v2.11.3，配置里启用了 trigram 索引与短语匹配。",
            "设备侧使用 X-100 型号探测器采集信号，编号 9 号机柜，耗材 _ab_ 样本，满 50% 折扣。",
            "无关段落：今天天气不错，适合喝咖啡与散步。",
        ],
        tags=["研究笔记"],
    )
    seed_resource(
        conn,
        resource_id=RES_TS,
        capture_id="01TESTTSCAP01",
        platform="bilibili",
        content_type="video",
        title="视频号归档直播回放",
        paragraphs=[
            "[00:00:12] 欢迎大家，今天聊聊微信视频号的内容归档怎么落地。",
            "[00:05:40] 第二部分讲 Caddy 的部署（Node X1 服务器）。",
            "[00:11:03] 最后总结一下归档策略与备份节奏。",
        ],
        coverage_mode="transcript",
        tags=["视频号", "归档研究"],
    )
    seed_resource(
        conn,
        resource_id=RES_META,
        capture_id="01TESTMETACAP",
        platform="weixin_channels",
        content_type="video",
        title="仅元数据登记的素材（微信视频号专题）",
        author="王小螨",
        paragraphs=None,  # 仅元数据：无 documents
        coverage_mode="metadata_only",
        tags=["素材清单"],
    )
    corpus_obj = Corpus(conn=conn)
    yield corpus_obj
    conn.close()
