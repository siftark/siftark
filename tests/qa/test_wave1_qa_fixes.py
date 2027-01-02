"""Wave-1 regression tests for QA keyword fallback on long questions and EvidenceSpan metadata."""

from __future__ import annotations

import inspect
from pathlib import Path

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.qa import answer as qa_mod
from siftark.qa.answer import ask_library


def _seed_doc(
    conn,
    *,
    resource_id: str,
    capture_id: str,
    text: str,
    title: str = "测试文章",
    section: str = '["第一章", "缓存机制"]',
    removed: bool = False,
) -> str:
    doc_id = new_ulid()
    conn.execute(
        "INSERT INTO resources(resource_id, platform, native_id, content_type, title) "
        "VALUES (?, 'web', ?, 'article', ?)",
        (resource_id, f"https://example.com/{resource_id}", title),
    )
    conn.execute(
        "INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir) "
        "VALUES (?, ?, ?, '2026-10-01T00:00:00Z', 'public', 'web', '1', "
        "'full_text', 1, 'objects/r/c')",
        (capture_id, resource_id, f"https://example.com/{resource_id}"),
    )
    conn.execute(
        "INSERT INTO documents(doc_id, capture_id, ord, text, section) VALUES (?, ?, 0, ?, ?)",
        (doc_id, capture_id, text, section),
    )
    if removed:
        conn.execute(
            "INSERT INTO resource_user_state(resource_id, removed_at) "
            "VALUES (?, '2026-10-02T00:00:00Z')",
            (resource_id,),
        )
    conn.commit()
    return doc_id


def test_long_conversational_question_falls_back_to_salient_keywords(tmp_path: Path) -> None:
    conn = init_db(tmp_path / "catalog.sqlite")
    live_doc = _seed_doc(
        conn,
        resource_id="res_qa_fb_live",
        capture_id="cap_qa_fb_live",
        text="向量索引缓存通过轻量级代数签名来判断是否重建，避免后台消息写入触发重载。",
        title="向量缓存架构",
        section='["架构设计", "缓存失效"]',
    )
    # Soft-removed resource must stay excluded even during keyword fallback!
    _seed_doc(
        conn,
        resource_id="res_qa_fb_removed",
        capture_id="cap_qa_fb_removed",
        text="已移除的向量索引缓存旧笔记。",
        title="旧笔记",
        removed=True,
    )

    outcome = ask_library(
        conn,
        "请问我之前收藏的关于向量索引缓存是怎么避免频繁重建的？",
        llm=None,
    )
    assert outcome.evidence, "long conversational question should recover via salient keywords"
    assert [s.doc_id for s in outcome.evidence] == [live_doc]
    span = outcome.evidence[0]
    assert span.capture_id == "cap_qa_fb_live"
    assert span.section == ("架构设计", "缓存失效")

    # English long question also recovers cleanly!
    en_doc = _seed_doc(
        conn,
        resource_id="res_qa_fb_en",
        capture_id="cap_qa_fb_en",
        text="SQLite WAL checkpointing avoids blocking concurrent read-only search connections.",
        title="SQLite Concurrency",
        section='["Storage", "WAL"]',
    )
    en_outcome = ask_library(
        conn,
        "Can you tell me how SQLite WAL checkpointing works with concurrent search?",
        llm=None,
    )
    assert any(s.doc_id == en_doc for s in en_outcome.evidence)
    en_span = next(s for s in en_outcome.evidence if s.doc_id == en_doc)
    assert en_span.capture_id == "cap_qa_fb_en"
    assert en_span.section == ("Storage", "WAL")


def test_qa_keyword_fallback_preserves_zero_network_invariant() -> None:
    source = inspect.getsource(qa_mod)
    for forbidden in ("httpx", "urllib", "requests", "http.client"):
        assert forbidden not in source
