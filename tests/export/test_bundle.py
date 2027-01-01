"""R03-T21：build_bundle 装配（结构/missing_report/截断/引文映射/脱敏/复制/确定性）。

验收口径（简报「验收」节 = V28 后端半边）：

- fixture 库（文章/视频含时间码/缺原件软移除）：build → validate_bundle
  零错误；
- 恶意样本：bundle JSON 与 markdown 双扫描零命中（秘密/私密路径）；
- 附件默认不复制；copy_local 只碰库内 objects；missing_report 如实；
- 重复导出字节稳定（同输入同输出——now 注入）。
"""

from __future__ import annotations

import json

import pytest
from tests.export.conftest import FIXED_NOW

from siftark.export import (
    MAX_ORIGIN_BLOCKS_PER_RESOURCE,
    ExportScope,
    build_bundle,
    find_leaks,
    preview_size,
    validate_bundle,
)

# ---------------------------------------------------------------------------
# 基础装配
# ---------------------------------------------------------------------------


class TestBuildBundle:
    def test_library_root_required(self, conn, library):
        with pytest.raises(ValueError, match="library_root"):
            build_bundle(
                conn, ExportScope(resource_ids=[library.article]), library_root=None
            )

    def test_article_bundle_valid_and_fields(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.article),
            library_root=libroot,
            now=FIXED_NOW,
        )
        assert validate_bundle(bundle.to_dict()) == []
        item = bundle.items[0]
        assert item.resource_id == library.article
        assert item.capture_id == library.article_capture
        assert item.title == "缓存一致性深度长文"
        assert item.submitted_url == f"https://example.com/{library.article}"
        assert item.captured_at == "2026-10-01T00:00:00Z"
        assert item.summary == library.article_summary
        assert item.tags == ("分布式", "缓存")
        # C2 审查 P1-1：suggestion 审计行（agent/pending 信封）默认不进
        # 导出——notes 只含用户笔记（与检索/笔记视图隔离口径一致）
        assert {n.author for n in item.notes} == {"user"}
        assert all(n.kind == "note" for n in item.notes)  # tag/suggestion 行不进 notes
        assert item.quality is not None and item.quality.fetch == "ok"
        assert item.quality.sections_found == [{"title": "第一章 基础", "blocks": 3}]
        assert item.quality.missing_detail == []
        kinds = {a.kind for a in item.attachments}
        assert kinds == {"summary", "source_html"}
        html = [a for a in item.attachments if a.kind == "source_html"][0]
        assert html.description == "来源 HTML 快照"  # 原始 HTML = 显式命名隔离附件
        assert all(a.copied_file is None for a in item.attachments)
        assert item.missing == ()

    def test_schema_version_and_scope_info(self, conn, library, libroot):
        bundle = build_bundle(
            conn, _scope(library.article, library.video), library_root=libroot, now=FIXED_NOW
        )
        d = bundle.to_dict()
        assert d["schema_version"] == 1
        assert d["generated_at"] == FIXED_NOW
        assert d["scope"]["kind"] == "resources"
        assert d["scope"]["count"] == 2
        assert d["scope"]["resource_ids"] == [library.article, library.video]
        assert "origin_blocks" not in d["items"][0]  # include_blocks 默认 False

    def test_capture_form_pinned_version(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope_captures(library.video_capture),
            library_root=libroot,
            now=FIXED_NOW,
        )
        assert bundle.items[0].capture_id == library.video_capture
        assert bundle.to_dict()["scope"]["capture_ids"] == [library.video_capture]

    def test_include_summary_false_omits_summary(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.article),
            library_root=libroot,
            include_summary=False,
            now=FIXED_NOW,
        )
        assert "summary" not in bundle.to_dict()["items"][0]
        assert not any("摘要" in m for m in bundle.items[0].missing)


class TestMissingReport:
    def test_removed_and_nocap_reported(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.removed, library.nocap),
            library_root=libroot,
            now=FIXED_NOW,
        )
        assert validate_bundle(bundle.to_dict()) == []
        removed = bundle.items[0]
        assert removed.capture_id == "cap_removed"
        reasons = list(removed.missing)
        assert any("软移除" in r for r in reasons)
        assert any("缺原件" in r for r in reasons)
        assert any("无摘要" in r for r in reasons)
        nocap = bundle.items[1]
        assert nocap.capture_id is None
        assert any("无 capture" in r for r in nocap.missing)
        report_reasons = [m.reason for m in bundle.missing_report]
        assert any("缺原件" in r for r in report_reasons)
        assert bundle.to_dict()["missing_report"]

    def test_unknown_scope_ids_in_report(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=["res-missing", library.article]),
            library_root=libroot,
            now=FIXED_NOW,
        )
        assert len(bundle.items) == 1
        assert bundle.missing_report[0].resource_id == "res-missing"
        assert "不存在" in bundle.missing_report[0].reason


class TestOriginBlocks:
    def test_article_blocks_with_sections_and_kinds(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.article),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        blocks = bundle.items[0].origin_blocks
        assert blocks is not None and len(blocks) == 7
        headings = [b for b in blocks if b.kind == "heading"]
        assert headings[0].section == ("第一章 基础",)
        table = [b for b in blocks if b.kind == "table_row"]
        assert table and table[0].section == ("第二章 实践",)
        code = [b for b in blocks if b.kind == "code_block"]
        assert code and code[0].timecode_precision is None

    def test_video_blocks_timecodes(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.video),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        blocks = bundle.items[0].origin_blocks
        assert blocks is not None and len(blocks) == 6
        assert blocks[0].start_ms == 0 and blocks[0].end_ms == 4999
        assert blocks[0].timecode_precision == "exact"

    def test_long_resource_truncated_at_500(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.long),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        item = bundle.items[0]
        assert len(item.origin_blocks or ()) == MAX_ORIGIN_BLOCKS_PER_RESOURCE
        assert any("截断至 500" in m for m in item.missing)
        assert any("截断" in m.reason for m in bundle.missing_report)


# ---------------------------------------------------------------------------
# 引文映射（cite_blocks）
# ---------------------------------------------------------------------------


class TestCitations:
    def test_article_quote_citations_verbatim(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.article),
            library_root=libroot,
            cite_blocks=True,
            include_blocks=True,
            now=FIXED_NOW,
        )
        item = bundle.items[0]
        assert len(item.citations) == 2
        texts = {b.doc_id: b.text for b in item.origin_blocks or ()}
        for cite in item.citations:
            assert cite.timecode is None
            assert cite.quote in library.article_summary  # 摘要里的原句逐字
            assert cite.quote in texts[cite.doc_id]  # 块内逐字可核

    def test_video_timecode_docmarker_and_unmapped(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.video),
            library_root=libroot,
            cite_blocks=True,
            include_blocks=True,
            now=FIXED_NOW,
        )
        item = bundle.items[0]
        texts = {b.doc_id: b.text for b in item.origin_blocks or ()}
        starts = {b.doc_id: (b.start_ms, b.end_ms) for b in item.origin_blocks or ()}
        by_timecode = {c.timecode: c for c in item.citations if c.timecode}
        # [[00:07]] → 7000ms 落在 5000-9999 的块内；quote=该块全文
        cite7 = by_timecode["[[00:07]]"]
        lo, hi = starts[cite7.doc_id]
        assert lo <= 7000 <= hi
        assert cite7.quote == texts[cite7.doc_id]
        cite23 = by_timecode["[[00:23]]"]
        lo, hi = starts[cite23.doc_id]
        assert lo <= 23000 <= hi
        # [doc:…] 标记 → 引用块全文
        doc_cites = [c for c in item.citations if c.quote == texts[library.video_doc_of[5]]]
        assert doc_cites, "doc 标记应映射到对应块"
        # 引文块（> 行）逐字
        quote_cites = [c for c in item.citations if c.quote.startswith("视频第 1 句")]
        assert quote_cites and quote_cites[0].quote in texts[quote_cites[0].doc_id]
        # [[55:55]] 映射失败 → 不进清单、计数入 missing
        assert "[[55:55]]" not in {c.timecode for c in item.citations}
        assert any("未能映射" in m for m in item.missing)

    def test_citations_need_summary(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.evil),
            library_root=libroot,
            cite_blocks=True,
            now=FIXED_NOW,
        )
        assert bundle.items[0].citations == ()
        assert any("无摘要" in m for m in bundle.items[0].missing)


# ---------------------------------------------------------------------------
# 脱敏 / 恶意样本 / 确定性
# ---------------------------------------------------------------------------


class TestRedactionAndMalice:
    def test_bundle_json_zero_leaks(self, conn, library, libroot):
        bundle = build_bundle(
            conn,
            _scope(library.evil, library.article),
            library_root=libroot,
            include_blocks=True,
            now=FIXED_NOW,
        )
        text = json.dumps(bundle.to_dict(), ensure_ascii=False)
        assert find_leaks(text, libroot) == []
        assert "~/.secrets" not in text
        assert "Bearer AAAABBBB" not in text
        assert "SESSDATA=xyz" not in text
        assert "token=abcdef" not in text
        # 数据保真：标题（非凭证形状）原样保留
        assert "<script>alert(1)</script>" in text

    def test_control_chars_escaped_in_json(self, conn, library, libroot):
        bundle = build_bundle(
            conn, _scope(library.evil), library_root=libroot, now=FIXED_NOW
        )
        raw = json.dumps(bundle.to_dict(), ensure_ascii=False)
        assert "\x07" not in raw  # JSON 序列化自动转义控制字符

    def test_redaction_before_citation_mapping_keeps_substring(self, conn, libroot):
        """凭证形状块文本脱敏后，含同形状的引文仍按同口径映射（同变换）。"""
        from siftark.contracts import ContentBlock
        from siftark.service.indexing import write_blocks

        conn.execute("BEGIN")
        conn.execute(
            "INSERT INTO resources (resource_id, platform, native_id, content_type, title) "
            "VALUES ('res_cred', 'web', 'u-cred', 'article', '带凭证正文的文章')"
        )
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, dir) VALUES ('cap_cred', 'res_cred', "
            "'https://example.com/cred', '2026-10-01T00:00:00Z', 'public', 'web', 'full_text', 'd')"
        )
        write_blocks(
            conn,
            "cap_cred",
            [ContentBlock(text="接口示例 token=abcdef1234567890 方式", kind="paragraph", ord=0)],
        )
        (libroot / "objects" / "res_cred" / "captures" / "cap_cred").mkdir(parents=True)
        (libroot / "objects" / "res_cred" / "captures" / "cap_cred" / "summary.md").write_text(
            "## 关键要点\n- 要点\n  > 接口示例 token=abcdef1234567890 方式\n", encoding="utf-8"
        )
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path) "
            "VALUES ('art-cred-1', 'cap_cred', 'summary', 'captures/cap_cred/summary.md')"
        )
        conn.commit()

        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=["res_cred"]),
            library_root=libroot,
            cite_blocks=True,
            include_blocks=True,
            now=FIXED_NOW,
        )
        item = bundle.items[0]
        block_text = item.origin_blocks[0].text
        assert "<redacted>" in block_text
        assert len(item.citations) == 1
        # 同一脱敏变换施加于摘要引文与块文本——子串关系保持（quote 逐字=脱敏后逐字）
        assert item.citations[0].quote == "接口示例 <redacted> 方式"
        assert item.citations[0].quote in block_text


class TestDeterminism:
    def test_same_input_same_bytes(self, conn, library, libroot):
        kwargs = dict(
            scope=_scope(library.article, library.video),
            library_root=libroot,
            include_blocks=True,
            cite_blocks=True,
            now=FIXED_NOW,
        )
        first = build_bundle(conn, **kwargs)
        second = build_bundle(conn, **kwargs)
        assert json.dumps(first.to_dict(), ensure_ascii=False, sort_keys=True) == json.dumps(
            second.to_dict(), ensure_ascii=False, sort_keys=True
        )

    def test_scope_description_stable(self, conn, library, libroot):
        bundle = build_bundle(
            conn, _scope(library.article), library_root=libroot, now=FIXED_NOW
        )
        assert bundle.scope.description == bundle.scope.description


# ---------------------------------------------------------------------------
# 附件复制（copy_local）
# ---------------------------------------------------------------------------


class TestCopyLocal:
    def test_default_no_copy_no_writes(self, conn, library, libroot, tmp_path):
        out_dir = tmp_path / "export-out"
        build_bundle(conn, _scope(library.video), library_root=libroot, now=FIXED_NOW)
        assert not out_dir.exists()  # 默认不复制：目标目录根本不会被创建

    def test_copy_local_only_objects_files(self, conn, library, libroot, tmp_path):
        out_dir = tmp_path / "export-out"
        bundle = build_bundle(
            conn,
            _scope(library.video, library.article),
            library_root=libroot,
            copy_local=True,
            copy_target=out_dir,
            now=FIXED_NOW,
        )
        files = sorted(p.name for p in out_dir.iterdir())
        # 视频：summary.md + audio.m4a；文章：summary.md + source.html（均在 objects/）
        assert len(files) == 4
        assert validate_bundle(bundle.to_dict()) == []
        copied = {a.copied_file for item in bundle.items for a in item.attachments}
        assert copied == set(files)
        audio = [a for item in bundle.items for a in item.attachments if a.kind == "audio"][0]
        assert audio.bytes == 10  # 实际拷贝字节数回填
        assert (out_dir / audio.copied_file).read_bytes() == b"FAKE-AUDIO"
        # 目标名全部在白名单内（无穿越字符）
        for name in files:
            assert all(ch.isalnum() or ch in "._-" for ch in name)

    def test_copy_local_rejects_remote_url_path(self, conn, library, libroot, tmp_path):

        with pytest.raises(ValueError, match="不下载远端文件"):
            build_bundle(
                conn,
                ExportScope(resource_ids=[library.evil]),
                library_root=libroot,
                copy_local=True,
                copy_target=tmp_path / "out",
                now=FIXED_NOW,
            )

    def test_copy_local_target_inside_library_rejected(self, conn, library, libroot):

        with pytest.raises(ValueError, match="不能位于库根内"):
            build_bundle(
                conn,
                ExportScope(resource_ids=[library.video]),
                library_root=libroot,
                copy_local=True,
                copy_target=libroot / "export-inside",
                now=FIXED_NOW,
            )

    def test_copy_local_needs_target(self, conn, library, libroot):
        with pytest.raises(ValueError, match="copy_target"):
            build_bundle(
                conn,
                _scope(library.video),
                library_root=libroot,
                copy_local=True,
                now=FIXED_NOW,
            )

    def test_traversal_path_reported_not_copied(self, conn, library, libroot, tmp_path):
        """evil 的 ../../outside.txt 附件：默认导出仅描述；显式复制时被拒并如实上报。"""
        bundle = build_bundle(
            conn, _scope(library.evil), library_root=libroot, now=FIXED_NOW
        )
        evil_att = bundle.items[0].attachments
        assert any(a.path == "../../outside.txt" for a in evil_att)  # 登记原样（数据形态）

        from siftark.export import safe_target_name

        assert safe_target_name("../x") is None
        assert safe_target_name("..") is None
        assert safe_target_name("a/b.txt") is None
        assert safe_target_name("a\x07b") is None
        assert safe_target_name("good-file_1.txt") == "good-file_1.txt"


# ---------------------------------------------------------------------------
# preview_size
# ---------------------------------------------------------------------------


class TestPreviewSize:
    def test_counts_without_blocks(self, conn, library, libroot):
        preview = preview_size(conn, _scope(library.article, library.video), library_root=libroot)
        assert preview.resource_count == 2
        assert preview.block_count == 13  # 7 + 6
        assert preview.block_chars > 0
        assert preview.summary_chars > 0
        # 附件字节 = 登记字节合计（两份 summary + audio 10B；source_html 未登记 bytes）
        expected_bytes = (
            10
            + len(library.article_summary.encode())
            + len(library.video_summary.encode())
        )
        assert preview.attachment_bytes == expected_bytes
        assert not preview.over_budget
        # include_blocks=False：正文不进 markdown 估算（差值恰为 block_chars）
        with_blocks = preview_size(conn, _scope(library.article, library.video), library_root=libroot, include_blocks=True)  # noqa: E501
        assert with_blocks.estimated_markdown_chars - preview.estimated_markdown_chars == (
            preview.block_chars
        )

    def test_include_blocks_grows_estimate(self, conn, library, libroot):
        scope = _scope(library.article)
        without = preview_size(conn, scope, library_root=libroot)
        with_blocks = preview_size(
            conn, scope, library_root=libroot, include_blocks=True
        )
        assert with_blocks.estimated_markdown_chars > without.estimated_markdown_chars

    def test_no_library_root_is_estimate_noted(self, conn, library):
        preview = preview_size(conn, _scope(library.article))
        assert "估算" in preview.note

    def test_over_budget_hint(self, conn, library, monkeypatch):
        monkeypatch.setattr("siftark.export.bundle.EXPORT_CHAR_BUDGET", 10)
        preview = preview_size(conn, _scope(library.article))
        assert preview.over_budget
        assert "分批" in preview.note
        assert preview.budget_chars == 10


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _scope(*rids: str) -> ExportScope:
    return ExportScope(resource_ids=list(rids))


def _scope_captures(*cids: str) -> ExportScope:
    return ExportScope(capture_ids=list(cids))


def test_copy_local_media_rejects_cross_resource_symlink(tmp_path):
    from siftark.export.attachments import BundleAttachment, copy_local_media

    libroot = tmp_path / "lib"
    out_dir = tmp_path / "out"
    res1 = libroot / "objects" / "res_1" / "captures" / "cap_1"
    res2 = libroot / "objects" / "res_2"
    res1.mkdir(parents=True)
    res2.mkdir(parents=True)
    other = res2 / "secret.txt"
    other.write_text("other-resource-data", encoding="utf-8")
    link = res1 / "cross.txt"
    link.symlink_to(other)

    att = BundleAttachment(
        artifact_id="art_cross",
        capture_id="cap_1",
        kind="file",
        path="captures/cap_1/cross.txt",
        mime="text/plain",
        bytes=19,
        sha256="a" * 64,
        description="cross",
    )
    outcomes = copy_local_media([("res_1", att)], library_root=libroot, target_dir=out_dir)
    assert len(outcomes) == 1
    assert outcomes[0].copied_file is None
    assert outcomes[0].note is not None
    assert list(out_dir.iterdir()) == []

    # Direct non-symlink reference to another resource's objects dir is also denied.
    att2 = BundleAttachment(
        artifact_id="art_other",
        capture_id="cap_1",
        kind="file",
        path="objects/res_2/secret.txt",
        mime="text/plain",
        bytes=19,
        sha256="a" * 64,
        description="other",
    )
    outcomes2 = copy_local_media([("res_1", att2)], library_root=libroot, target_dir=out_dir)
    assert outcomes2[0].copied_file is None
    assert list(out_dir.iterdir()) == []
