"""QA 个人元数据证据测试（R03-T09）：用户笔记/个人命名可作证据且性质标注。

契约 §2.2/§5：QA 引用 user_note/user_title 时注明「用户观点/个人命名」，
不与来源正文混淆；纯来源元数据命中（标题/作者/标签/日期）仍不造 span
（P3-2 语义 + METADATA_ONLY_ACTION）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from qa_support import FakeLlm

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.qa.answer import (
    ASK_PROMPT_VERSION,
    ASK_SYSTEM_PROMPT,
    METADATA_ONLY_ACTION,
    ask_library,
    ask_user_prompt,
    position_label,
)
from siftark.search.scope import SearchScope
from siftark.service.notes import attach_note
from siftark.service.organize import set_title_override

RES = "01TESTQAUSER1"
CAP = "01TESTQAUSERCAP"
NOTE_MARKER = "QA_USER_NOTE_Q3"
TITLE_MARKER = "QA_USER_TITLE_R4"
LONG_NOTE = "长笔记开头。" + "这是很长的笔记正文内容。" * 100  # >800 字符


@pytest.fixture
def user_conn(tmp_path: Path) -> sqlite3.Connection:
    """单资源语料：正文一句 + 用户笔记两条（含超长笔记）+ 个人命名。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id,"
        " content_type, title) VALUES (?, 'web', ?, NULL, 'article', '来源标题样本')",
        (RES, f"https://example.com/{RES}"),
    )
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir) VALUES (?, ?, ?, '2026-10-05T00:00:00Z',"
        " 'public', 'full_text', 'objects/fake')",
        (CAP, RES, f"https://example.com/{RES}"),
    )
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, 0, NULL, NULL, '来源正文普通句子。')",
        (new_ulid(), CAP),
    )
    attach_note(conn, RES, f"{NOTE_MARKER} 收藏理由：作者方法论值得复用", source="capture")
    attach_note(conn, RES, LONG_NOTE, source="manual")
    set_title_override(conn, RES, TITLE_MARKER)
    conn.commit()
    return conn


class TestUserEvidence:
    def test_note_only_question_yields_user_viewpoint_evidence(self, user_conn) -> None:
        """笔记命中可作证据：origin=user_note、位置标签=用户笔记、prompt
        标注性质=用户观点；LLM 引用之可通过校验。"""
        outcome = ask_library(user_conn, NOTE_MARKER)
        assert len(outcome.evidence) == 1
        span = outcome.evidence[0]
        assert span.origin == "user_note"
        assert NOTE_MARKER in span.text
        assert position_label(span) == "用户笔记"

        llm = FakeLlm("据你的笔记，收藏理由是作者方法论值得复用。[来源1]")
        answered = ask_library(user_conn, NOTE_MARKER, llm=llm)
        assert answered.answer_md is not None
        assert answered.error_category is None
        system, user = llm.calls[0]
        assert system == ASK_SYSTEM_PROMPT
        assert "性质=用户观点" in user
        assert "你的笔记，非来源正文" in user
        assert answered.prompt_version == ASK_PROMPT_VERSION == 3

    def test_note_evidence_doc_id_is_note_locator(self, user_conn) -> None:
        """user_note 证据 doc_id=note_id（user_notes 行定位，全文可回查）。"""
        outcome = ask_library(user_conn, NOTE_MARKER)
        span = outcome.evidence[0]
        row = user_conn.execute(
            "SELECT body FROM user_notes WHERE note_id = ?", (span.doc_id,)
        ).fetchone()
        assert row is not None and NOTE_MARKER in row["body"]

    def test_title_override_evidence_labeled_personal_naming(self, user_conn) -> None:
        """个人命名命中可作证据：origin=user_title、doc_id=resource_id、
        prompt 标注性质=个人命名。"""
        outcome = ask_library(user_conn, TITLE_MARKER)
        assert len(outcome.evidence) == 1
        span = outcome.evidence[0]
        assert span.origin == "user_title"
        assert span.text == TITLE_MARKER
        assert position_label(span) == "个人命名"
        llm = FakeLlm("你将其命名为该名称。[来源1]")
        answered = ask_library(user_conn, TITLE_MARKER, llm=llm)
        assert answered.answer_md is not None
        assert "性质=个人命名" in llm.calls[0][1]
        assert "你的个人标题，非来源正文" in llm.calls[0][1]

    def test_long_note_truncated_with_note(self, user_conn) -> None:
        """超长笔记按 MAX_SPAN_CHARS 截断并注明（不冒充全文）。"""
        outcome = ask_library(user_conn, "很长的笔记正文")
        assert len(outcome.evidence) == 1
        span = outcome.evidence[0]
        assert len(LONG_NOTE) > 800
        assert "截断" in span.text and "read_source_span" in span.text

    def test_source_metadata_only_keeps_old_action(self, user_conn) -> None:
        """纯来源元数据命中（原标题）不造 span——P3-2/METADATA_ONLY_ACTION
        语义不变（个人元数据不放宽来源元数据的证据面）。"""
        outcome = ask_library(user_conn, "来源标题样本")
        assert outcome.evidence == ()
        assert outcome.next_action == METADATA_ONLY_ACTION

    def test_user_evidence_respects_scope(self, user_conn) -> None:
        """scope 限定照常作用于个人元数据证据（origins 只收 source 时笔记
        命中不出现在证据面）。"""
        outcome = ask_library(user_conn, NOTE_MARKER, scope=SearchScope(origins=("source",)))
        assert outcome.evidence == ()

    def test_user_evidence_counts_toward_caps(self, user_conn) -> None:
        """用户证据计入总量上限（不因是个人元数据绕过预算）。

        注：正文已命中的资源不再计元数据族命中（引擎既有去重规则）——
        用户证据与正文证据组合出「source 在前、user_note 垫底」的融合序，
        limit_spans 截在组合集上。
        """
        conn = user_conn
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id,"
            " content_type, title) VALUES ('01TESTQAUSER2', 'web', 'u2', NULL,"
            " 'article', '第二资源')"
        )
        attach_note(conn, "01TESTQAUSER2", "第二资源的普通句子心得", source="manual")
        conn.commit()
        outcome = ask_library(conn, "普通句子")
        assert [s.origin for s in outcome.evidence] == ["source", "user_note"]
        capped = ask_library(conn, "普通句子", limit_spans=1)
        assert [s.origin for s in capped.evidence] == ["source"]

    def test_prompt_header_carries_origin_note_only_for_user(self, user_conn) -> None:
        """性质注记只出现在用户证据条目：来源正文证据不带（无 origin 混淆）。"""
        conn = user_conn
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id,"
            " content_type, title) VALUES ('01TESTQAUSER2', 'web', 'u2', NULL,"
            " 'article', '第二资源')"
        )
        attach_note(conn, "01TESTQAUSER2", "第二资源的普通句子心得", source="manual")
        conn.commit()
        outcome = ask_library(conn, "普通句子")
        assert {s.origin for s in outcome.evidence} == {"source", "user_note"}
        prompt = ask_user_prompt("问题", outcome.evidence)
        headers = [ln for ln in prompt.splitlines() if ln.startswith("----")]
        assert len(headers) == 2
        user_headers = [ln for ln in headers if "性质=" in ln]
        assert len(user_headers) == 1 and "用户观点" in user_headers[0]
