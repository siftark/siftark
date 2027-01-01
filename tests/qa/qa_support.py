"""tests/qa 共享构件：三资源语料 seeding + Fake LLM（模块名唯一，避免与
tests/asr/helpers 的顶层 `helpers` 模块在 prepend 导入模式下冲突）。

语料三资源：

- RES_ART：web 文章（ord 定位，含一条 >800 字符长段供截断断言）；
- RES_TS：bilibili 转写（start_ms/end_ms 时间码定位）；
- RES_META：仅元数据（标题命中不造 span——P3-2 语义沿用的对照样本）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.summarize.llm import LlmCaps, LlmError

#: 标准语料的 resource_id（tests/search/conftest 同款定长风格）
RES_ART = "01TESTQAART01"
RES_TS = "01TESTQATS0001"
RES_META = "01TESTQAMETA1"

#: >800 字符的长段（截断断言用）：7 + 200×5 = 1007 字符
LONG_PARAGRAPH = "苔原观测日志：" + "补充记录内容。" * 200

#: ART / TS 的 capture_id（限额测试补段时引用）
ART_CAPTURE = "01TESTQAARTCAP"
TS_CAPTURE = "01TESTQATSCAP0"


@dataclass
class QaCorpus:
    """标准语料：conn + 三资源 id + 各自 doc_id 列表。"""

    conn: sqlite3.Connection
    art: str = RES_ART
    ts: str = RES_TS
    meta: str = RES_META
    art_doc_ids: list[str] = field(default_factory=list)
    ts_doc_ids: list[str] = field(default_factory=list)


def seed_qa_corpus(conn: sqlite3.Connection) -> QaCorpus:
    """造三资源语料（见模块 docstring），返回带 doc_id 清单的 QaCorpus。"""
    corpus = QaCorpus(conn=conn)
    conn.execute("BEGIN")

    # ART：web 文章，ord 定位
    conn.execute(
        "INSERT INTO resources "
        "(resource_id, platform, native_id, part_id, content_type, title, author) "
        "VALUES (?, 'web', ?, NULL, 'article', ?, '李研究员')",
        (RES_ART, f"https://example.com/{RES_ART}", "极地苔原观测手册"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p3-5', "
        "'full_text', 1, '[]', NULL, 'articles/qa.md')",
        (ART_CAPTURE, RES_ART, f"https://example.com/{RES_ART}"),
    )
    art_paragraphs = [
        "苔原植被的采样方法与记录规范：五点取样，逐株登记。",
        LONG_PARAGRAPH,
        "无关段落：今天天气不错，适合喝咖啡与散步。",
    ]
    for order, text in enumerate(art_paragraphs, start=1):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?, ?, ?, NULL, NULL, ?)",
            (doc_id, ART_CAPTURE, order, text),
        )
        corpus.art_doc_ids.append(doc_id)

    # TS：bilibili 转写，start_ms/end_ms 时间码定位（ord 同步递增，贴近真实落库）
    conn.execute(
        "INSERT INTO resources "
        "(resource_id, platform, native_id, part_id, content_type, title) "
        "VALUES (?, 'bilibili', ?, NULL, 'video', ?)",
        (RES_TS, f"https://example.com/{RES_TS}", "苔原生态直播回放"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p3-5', "
        "'transcript', 1, '[]', NULL, 'transcripts/qa.json')",
        (TS_CAPTURE, RES_TS, f"https://example.com/{RES_TS}"),
    )
    ts_segments = [
        (12000, 41000, "北极狐在冬季换毛，以适应苔原的严寒气候。"),
        (340000, 361000, "驯鹿迁徙路线近十年整体北移了约两百公里。"),
    ]
    for order, (start_ms, end_ms, text) in enumerate(ts_segments, start=1):
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (doc_id, TS_CAPTURE, order, start_ms, end_ms, text),
        )
        corpus.ts_doc_ids.append(doc_id)

    # META：仅元数据（无 documents）
    conn.execute(
        "INSERT INTO resources "
        "(resource_id, platform, native_id, part_id, content_type, title, author) "
        "VALUES (?, 'weixin_channels', ?, NULL, 'video', ?, '王小螨')",
        (RES_META, f"https://example.com/{RES_META}", "元数据登记专用样本"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?, ?, ?, NULL, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p3-5', "
        "'metadata_only', 0, '[]', NULL, 'meta/qa')",
        ("01TESTQAMETCAP", RES_META, f"https://example.com/{RES_META}"),
    )
    conn.commit()
    return corpus


class FakeLlm:
    """离线假 LLM：记录每次 system/user，返回脚本化回答。"""

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        self.calls.append((system, user))
        return self.answer

    def caps(self) -> LlmCaps:
        return LlmCaps(
            provider_name="fake-qa", endpoint="memory://local", model_id="fake-llm"
        )


class ExplodingLlm:
    """一触即炸的假 LLM（LlmError 降级路径断言用）。"""

    def __init__(self, category: str = "timeout") -> None:
        self.category = category

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        raise LlmError(self.category)

    def caps(self) -> LlmCaps:
        return LlmCaps(provider_name="boom", endpoint="memory://local", model_id="boom")


def seed_root_docs(root: Path, docs: list[str], *, title: str = "CLI 问答冒烟文章") -> None:
    """往库根 catalog 造一个带多段正文的资源（CLI/service 层测试用）。"""
    root.mkdir(parents=True, exist_ok=True)
    if not (root / "catalog.sqlite").exists():
        init_db(root / "catalog.sqlite").close()
    conn = sqlite3.connect(root / "catalog.sqlite")
    try:
        conn.execute("BEGIN")
        resource_id, capture_id = new_ulid(), new_ulid()
        conn.execute(
            "INSERT INTO resources "
            "(resource_id, platform, native_id, part_id, content_type, title) "
            "VALUES (?, 'web', ?, NULL, 'article', ?)",
            (resource_id, f"https://example.com/{resource_id}", title),
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, "
            "missing, dir) "
            "VALUES (?, ?, ?, '2026-10-04T00:00:00Z', 'public', 'backfill', 'p3-5', "
            "'full_text', 1, '[]', 'articles/qa-cli.md')",
            (capture_id, resource_id, f"https://example.com/{resource_id}"),
        )
        for order, text in enumerate(docs, start=1):
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES (?, ?, ?, ?)",
                (new_ulid(), capture_id, order, text),
            )
        conn.commit()
    finally:
        conn.close()
