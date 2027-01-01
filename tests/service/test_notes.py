"""笔记服务单元测试（R02-T04）：幂等、来源区分、特殊字符、查询。

契约：docs/superpowers/specs/2026-10-06-collection-library-contracts.md §2.3。
"""

from __future__ import annotations

import sqlite3

import pytest

from siftark.catalog import init_db
from siftark.service.notes import (
    NoteResult,
    attach_note,
    latest_note,
    list_notes,
)

SPECIAL_BODY = "含中文、多行\n第二行<script>alert('x')</script>、引号\"与'\t制表"


def _db(tmp_path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "catalog.sqlite")
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES ('r1', 'web', 'example.com/a', NULL, 'article')"
    )
    conn.commit()
    return conn


class TestAttachNote:
    def test_capture_source_idempotent_on_same_body(self, tmp_path):
        conn = _db(tmp_path)
        try:
            first = attach_note(conn, "r1", "第一次收藏备注", source="capture")
            assert isinstance(first, NoteResult) and first.created is True
            second = attach_note(conn, "r1", "第一次收藏备注", source="capture")
            assert second.created is False
            assert second.note_id == first.note_id  # 命中既有行，不重复插入
            count = conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0]
            assert count == 1
        finally:
            conn.close()

    def test_capture_source_different_body_appends(self, tmp_path):
        conn = _db(tmp_path)
        try:
            attach_note(conn, "r1", "备注一", source="capture")
            second = attach_note(conn, "r1", "备注二", source="capture")
            assert second.created is True
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 2
        finally:
            conn.close()

    def test_manual_source_always_inserts(self, tmp_path):
        conn = _db(tmp_path)
        try:
            first = attach_note(conn, "r1", "同文本", source="manual")
            second = attach_note(conn, "r1", "同文本", source="manual")
            assert first.created is True and second.created is True
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 2
        finally:
            conn.close()

    def test_blank_body_is_none_no_row(self, tmp_path):
        conn = _db(tmp_path)
        try:
            for body in (None, "", "   \n\t "):
                assert attach_note(conn, "r1", body) is None  # type: ignore[arg-type]
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 0
        finally:
            conn.close()

    def test_special_multiline_body_preserved_verbatim(self, tmp_path):
        conn = _db(tmp_path)
        try:
            attach_note(conn, "r1", SPECIAL_BODY, source="capture")
            row = conn.execute(
                "SELECT kind, body FROM user_notes WHERE resource_id='r1'"
            ).fetchone()
            assert row["kind"] == "note"
            assert row["body"] == SPECIAL_BODY
        finally:
            conn.close()

    def test_unknown_resource_rejected_by_fk(self, tmp_path):
        conn = _db(tmp_path)
        try:
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                attach_note(conn, "no-such-resource", "备注", source="capture")
        finally:
            conn.close()

    def test_note_never_pollutes_kind_for_tags(self, tmp_path):
        """kind=tag 是 T13 领地；attach_note 只写 note，不越界。"""
        conn = _db(tmp_path)
        try:
            attach_note(conn, "r1", "备注", source="capture")
            kinds = {r[0] for r in conn.execute("SELECT kind FROM user_notes")}
            assert kinds == {"note"}
        finally:
            conn.close()


class TestQueries:
    def test_list_notes_newest_first_across_sources(self, tmp_path):
        conn = _db(tmp_path)
        try:
            attach_note(conn, "r1", "第一条", source="capture")
            attach_note(conn, "r1", "第二条", source="manual")
            attach_note(conn, "r1", "第三条", source="manual")
            rows = list_notes(conn, "r1")
            assert [r["body"] for r in rows] == ["第三条", "第二条", "第一条"]
        finally:
            conn.close()

    def test_latest_note_and_empty_resource(self, tmp_path):
        conn = _db(tmp_path)
        try:
            assert latest_note(conn, "r1") is None
            attach_note(conn, "r1", "唯一", source="capture")
            assert latest_note(conn, "r1")["body"] == "唯一"
        finally:
            conn.close()
