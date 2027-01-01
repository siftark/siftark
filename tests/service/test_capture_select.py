"""capture 统一选择器与旧路径解析测试（R02-T05 核心，对应 R01-3/R01-4）。

契约 §1.3（三层判定/显式归属校验）与 §1.4（artifacts.path 双语义 + 穿越
与符号链接防护）。全离线 tmp 库。
"""

from __future__ import annotations

import pytest

from siftark.catalog import init_db
from siftark.service.capture_select import (
    UnknownCapture,
    latest_capture_id,
    resolve_artifact_path,
    select_capture,
)


def _mk(root, rid="r1"):
    """建库 + 一个资源，返回 (conn, root)。"""
    conn = init_db(root / "catalog.sqlite")
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
        " VALUES (?, 'web', 'ex.com/a', NULL, 'article')",
        (rid,),
    )
    conn.commit()
    return conn


def _add_capture(conn, cid, rid="r1", *, captured_at="2026-10-01T00:00:00.000Z", mode="full_text"):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, dir)"
        " VALUES (?, ?, 'https://ex.com/a', ?, 'public', ?, 'objects/r1/captures/'||?)",
        (cid, rid, captured_at, mode, cid),
    )
    conn.commit()


def _add_span(conn, cid, text="  段落正文  ", ord_=0):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
        " VALUES (?, ?, ?, NULL, NULL, ?)",
        (f"doc-{cid}-{ord_}", cid, ord_, text),
    )
    conn.commit()


def _add_artifact(conn, cid, kind, path, aid=None):
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO artifacts (artifact_id, capture_id, kind, path)"
        " VALUES (?, ?, ?, ?)",
        (aid or f"a-{cid}-{kind}", cid, kind, path),
    )
    conn.commit()


def test_latest_capture_ignores_body_and_rechecks_chronological_ties(tmp_path):
    conn = _mk(tmp_path)
    try:
        assert latest_capture_id(conn, "r1") is None
        _add_capture(conn, "c2")
        _add_span(conn, "c2")
        _add_capture(conn, "c1")
        assert latest_capture_id(conn, "r1") == "c2"
        _add_capture(conn, "c3", mode="metadata_only")
        assert latest_capture_id(conn, "r1") == "c3"
        assert select_capture(conn, "r1", library_root=tmp_path).capture_id == "c2"
    finally:
        conn.close()


class TestSelectCapture:
    def test_documents_span_wins_over_older_metadata(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "old", captured_at="2026-10-01T00:00:00.000Z", mode="metadata_only")
        _add_capture(conn, "new", captured_at="2026-10-02T00:00:00.000Z", mode="full_text")
        _add_span(conn, "old")  # 只有旧 capture 有正文
        sel = select_capture(conn, "r1", library_root=tmp_path)
        assert sel.capture_id == "old"
        assert sel.body_available is True
        conn.close()

    def test_latest_wins_within_same_tier(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "c1", captured_at="2026-10-01T00:00:00.000Z")
        _add_capture(conn, "c2", captured_at="2026-10-02T00:00:00.000Z")
        _add_span(conn, "c1", "正文一")
        _add_span(conn, "c2", "正文二")
        assert select_capture(conn, "r1", library_root=tmp_path).capture_id == "c2"
        conn.close()

    def test_whitespace_only_span_is_not_a_body(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "blank", captured_at="2026-10-05T00:00:00.000Z")
        _add_span(conn, "blank", "   \n\t ")
        _add_capture(conn, "older", captured_at="2026-10-01T00:00:00.000Z", mode="metadata_only")
        sel = select_capture(conn, "r1", library_root=tmp_path)
        assert sel.capture_id == "blank"  # 同为 tier3 时取最新
        assert sel.body_available is False
        conn.close()

    def test_tier2_artifact_on_disk_beats_older_tier1(self, tmp_path):
        """documents 是 span 真相；无 span 但盘上有可读 artifact → tier2。"""
        conn = _mk(tmp_path)
        _add_capture(conn, "meta-only", captured_at="2026-10-01T00:00:00.000Z")
        _add_capture(conn, "with-file", captured_at="2026-10-02T00:00:00.000Z")
        body = tmp_path / "articles" / "old.md"
        body.parent.mkdir(parents=True, exist_ok=True)
        body.write_text("# 旧文章\n\n正文", encoding="utf-8")
        _add_artifact(conn, "with-file", "source_text", "articles/old.md")
        sel = select_capture(conn, "r1", library_root=tmp_path)
        assert sel.capture_id == "with-file"
        assert sel.body_available is True
        conn.close()

    def test_missing_tier2_file_falls_back_to_metadata(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "gone-file", captured_at="2026-10-02T00:00:00.000Z")
        _add_artifact(conn, "gone-file", "source_text", "articles/deleted.md")
        sel = select_capture(conn, "r1", library_root=tmp_path)
        assert sel.capture_id == "gone-file"  # 无正文可读但仍是最新的
        assert sel.body_available is False
        conn.close()

    def test_explicit_capture_must_belong_to_resource(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "c1")
        with pytest.raises(UnknownCapture):
            select_capture(conn, "r1", capture_id="nope", library_root=tmp_path)
        conn.close()

    def test_explicit_capture_of_other_resource_rejected(self, tmp_path):
        conn = _mk(tmp_path, rid="r1")
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
            " VALUES ('r2', 'web', 'ex.com/b', NULL, 'article')"
        )
        conn.commit()
        _add_capture(conn, "c2-of-r2", rid="r2")
        with pytest.raises(UnknownCapture):
            select_capture(conn, "r1", capture_id="c2-of-r2", library_root=tmp_path)
        conn.close()

    def test_explicit_capture_selected_even_without_body(self, tmp_path):
        conn = _mk(tmp_path)
        _add_capture(conn, "with-body", captured_at="2026-10-01T00:00:00.000Z")
        _add_span(conn, "with-body")
        _add_capture(conn, "empty", captured_at="2026-10-02T00:00:00.000Z", mode="metadata_only")
        # 历史版本显式选择
        sel = select_capture(conn, "r1", capture_id="with-body", library_root=tmp_path)
        assert sel.capture_id == "with-body"
        assert sel.body_available is True
        conn.close()

    def test_unknown_resource_raises(self, tmp_path):
        conn = _mk(tmp_path)
        with pytest.raises(UnknownCapture):
            select_capture(conn, "ghost", library_root=tmp_path)
        conn.close()


class TestResolveArtifactPath:
    def test_objects_relative_path(self, tmp_path):
        p = resolve_artifact_path(tmp_path, "r1", "captures/c1/source.html")
        assert p == (tmp_path / "objects" / "r1" / "captures" / "c1" / "source.html").resolve()

    def test_library_root_relative_path(self, tmp_path):
        p = resolve_artifact_path(tmp_path, "r1", "articles/2026-10-04-old.md")
        assert p == (tmp_path / "articles" / "2026-10-04-old.md").resolve()

    def test_traversal_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="越界"):
            resolve_artifact_path(tmp_path, "r1", "../secrets.txt")
        with pytest.raises(ValueError, match="越界"):
            resolve_artifact_path(tmp_path, "r1", "captures/../../escape.md")

    def test_absolute_path_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            resolve_artifact_path(tmp_path, "r1", "/etc/passwd")

    def test_symlink_escape_rejected(self, tmp_path):
        outside = tmp_path.parent / "outside-target.md"
        outside.write_text("外部内容", encoding="utf-8")
        link_dir = tmp_path / "articles"
        link_dir.mkdir(exist_ok=True)
        link = link_dir / "link.md"
        try:
            link.symlink_to(outside)
            with pytest.raises(ValueError, match="符号链接|越界"):
                resolve_artifact_path(tmp_path, "r1", "articles/link.md")
        finally:
            link.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)


class TestSnapshotFileGate:
    def test_file_link_snapshot_refused(self, tmp_path, monkeypatch):
        """R02-T02 接线回归：文件直链资源不进浏览器快照。"""

        from siftark.catalog import init_db
        from siftark.service import ClipService, LibraryConfig

        root = tmp_path / "snaproot"
        root.mkdir(parents=True)
        conn = init_db(root / "catalog.sqlite")
        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type)"
            " VALUES ('r-file', 'web', 'https://cdn.example.com/report.pdf', NULL, 'file')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
            " access_state, coverage_mode, dir)"
            " VALUES ('c-f', 'r-file', 'https://cdn.example.com/report.pdf',"
            " '2026-10-06T00:00:00Z', 'public', 'metadata_only', 'objects/r-file/captures/c-f')"
        )
        conn.commit()
        conn.close()
        svc = ClipService(LibraryConfig(library_root=root))
        try:
            svc.snapshot("r-file")
            raised = False
        except ValueError as exc:
            raised = "文件直链不渲染快照" in str(exc)
        assert raised, "文件链接快照未被拒绝"


def test_page_selects_all_tiers_with_one_body_query(tmp_path):
    from siftark.service.capture_select import select_captures

    conn = _mk(tmp_path)
    try:
        with conn:
            conn.executemany(
                "INSERT INTO resources (resource_id, platform, native_id, content_type) "
                "VALUES (?, 'web', ?, 'article')",
                [(r, r) for r in ["r2", "r3", "r4"]],
            )
        _add_capture(conn, "c1", "r1")
        _add_span(conn, "c1", "之前的原文")
        _add_capture(conn, "c2", "r1")
        _add_span(conn, "c2", "个人笔记")
        with conn:
            conn.execute("UPDATE documents SET origin='user_note' WHERE capture_id='c2'")
        _add_capture(conn, "c3", "r2")
        _add_artifact(conn, "c3", "source_text", "old.md")
        (tmp_path / "old.md").write_text("正文", encoding="utf-8")
        _add_capture(conn, "c4", "r2")
        _add_span(conn, "c4", "\n\r\t ")
        _add_capture(conn, "c5", "r3")
        _add_artifact(conn, "c5", "source_text", "not-found.md")
        statements = []
        conn.set_trace_callback(statements.append)
        selected = select_captures(conn, ["r1", "r2", "r3", "r4"], library_root=tmp_path)
        conn.set_trace_callback(None)
        assert sum("from documents" in s.lower() for s in statements) == 1
        assert {r: (v.capture_id, v.tier) for r, v in selected.items()} == {
            "r1": ("c1", 1), "r2": ("c3", 2), "r3": ("c5", 3),
        }
        for rid, result in selected.items():
            assert select_capture(conn, rid, library_root=tmp_path) == result
        assert select_captures(conn, [], library_root=tmp_path) == {}
        _add_span(conn, "c2", "新版本原文", 1)
        updated = select_captures(conn, ["r1"], library_root=tmp_path)
        assert updated["r1"].capture_id == "c2"
        assert not select_capture(conn, "r2", "c4", library_root=tmp_path).body_available
    finally:
        conn.close()
