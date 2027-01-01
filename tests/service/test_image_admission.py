"""R14-T01 统一图片准入矩阵（独立复核 C1）。

合成 backfill 布局（不读真实私人资料）：文章经真实 ``backfill_articles``
管道登记——「快照」行登记为 screenshot；正文另引用一张**未登记**图走
legacy 引用分支；未引用图拒绝；同资源另一现代 capture 的登记图跨请求
拒绝；正文引用另一 capture 路径拒绝；穿越与软链拒绝；原件字节不改。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from siftark.backfill import register as backfill_register
from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.service.image_admission import (
    ImageAdmissionError,
    admit_displayable_image,
    capture_display_images,
)


def _webp(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (6, 4), color).save(buf, format="WEBP")
    return buf.getvalue()


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (5, 5), (1, 2, 3)).save(buf, format="PNG")
    return buf.getvalue()


ARTICLE = """# 合成旧文章

- **URL**: https://example.com/posts/c1-synthetic
- **类型**: #post
- **作者**: 合成作者
- **发布日期**: 2026-05-21
- **归档日期**: 2026-06-01
- **快照**: ![快照](../assets/a-slug/one.webp)

## 全文归档

正文第一段。

![未登记图](../assets/a-slug/two.webp)

正文尾段。
"""


@pytest.fixture()
def lib(tmp_path: Path):
    """返回 (root, rid, cid_legacy)；附 cid_modern 为同资源现代 capture。"""
    root = tmp_path / "lib"
    (root / "articles").mkdir(parents=True)
    (root / "assets" / "a-slug").mkdir(parents=True)
    (root / "articles" / "a.md").write_text(ARTICLE, encoding="utf-8")
    (root / "assets" / "a-slug" / "one.webp").write_bytes(_webp((1, 2, 3)))
    (root / "assets" / "a-slug" / "two.webp").write_bytes(_webp((4, 5, 6)))
    (root / "assets" / "a-slug" / "three.webp").write_bytes(_webp((7, 8, 9)))  # 未引用
    init_db(root / "catalog.sqlite").close()
    conn = catalog_connect(root / "catalog.sqlite")
    try:
        report = backfill_register.backfill_articles(conn, root)
        assert len(report.registered) == 1, report.failures
        rid = report.registered[0].resource_id
        cid = report.registered[0].capture_id
        # 同资源第二个（现代形态）capture：登记一张 captures/<cid2>/assets 图
        # 与一张**未被正文引用**的 screenshot（视频过程截帧形态）
        cid_modern = "01TESTCAPTUREMODERN"
        assets_dir = root / "objects" / rid / "captures" / cid_modern / "assets"
        assets_dir.mkdir(parents=True)
        (assets_dir / "x.png").write_bytes(_png())
        (assets_dir / "frame.png").write_bytes(_webp((10, 11, 12)))
        insert_capture = "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, captured_at, access_state, adapter, adapter_revision, coverage_mode, coverage_complete, missing, published_at, dir) VALUES (?, ?, ?, NULL, ?, 'public', 'test', 'r14', 'full_text', 1, '[]', NULL, ?)"  # noqa: E501
        conn.execute(
            insert_capture,
            (cid_modern, rid, "https://example.com/posts/c1-synthetic-2",
             "2026-06-02T00:00:00Z", f"objects/{rid}/captures/{cid_modern}"),
        )
        insert_artifact = "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) VALUES (?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
        conn.execute(
            insert_artifact,
            ("01TESTARTIFACTMODERN", cid_modern, "image",
             f"captures/{cid_modern}/assets/x.png", "image/png", len(_png()), "d" * 64),
        )
        conn.execute(
            insert_artifact,
            ("01TESTARTIFACTFRAME", cid_modern, "screenshot",
             f"captures/{cid_modern}/assets/frame.png", "image/webp",
             len(_webp((10, 11, 12))), "e" * 64),
        )
        conn.commit()
    finally:
        conn.close()
    return root, rid, cid, cid_modern


def _admit(root: Path, rid: str, cid: str, rel: str):
    conn = catalog_connect(root / "catalog.sqlite")
    try:
        return admit_displayable_image(conn, root, rid, cid, rel)
    finally:
        conn.close()


class TestRegisteredBranch:
    def test_backfill_screenshot_registered_admitted(self, lib):
        root, rid, cid, _ = lib
        admitted = _admit(root, rid, cid, "assets/a-slug/one.webp")
        assert admitted.source == "registered"
        assert admitted.kind == "screenshot"
        assert admitted.abs_path.read_bytes() == _webp((1, 2, 3))

    def test_modern_capture_image_admitted(self, lib):
        root, rid, _, cid_modern = lib
        rel = f"captures/{cid_modern}/assets/x.png"
        admitted = _admit(root, rid, cid_modern, rel)
        assert admitted.source == "registered"
        assert admitted.kind == "image"

    def test_same_resource_cross_capture_rejected(self, lib):
        # 把现代 capture 的登记图路径按 legacy capture 请求 → 拒
        root, rid, cid, cid_modern = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, f"captures/{cid_modern}/assets/x.png")
        assert exc.value.reason.startswith("not_admitted")

    def test_cross_resource_rejected(self, lib):
        root, rid, _, cid_modern = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, "01TESTRESOURCEOTHER", cid_modern, f"captures/{cid_modern}/assets/x.png")
        assert exc.value.reason == "unknown_capture"

    def test_registered_source_text_kind_rejected_as_image(self, lib):
        root, rid, cid, _ = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, "articles/a.md")
        assert exc.value.reason.startswith("unsupported_type")


class TestLegacySourceRefBranch:
    def test_referenced_unregistered_image_admitted(self, lib):
        root, rid, cid, _ = lib
        admitted = _admit(root, rid, cid, "assets/a-slug/two.webp")
        assert admitted.source == "source_text_ref"
        assert admitted.abs_path.read_bytes() == _webp((4, 5, 6))

    def test_unreferenced_assets_file_rejected(self, lib):
        root, rid, cid, _ = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, "assets/a-slug/three.webp")
        assert exc.value.reason.startswith("not_admitted")

    def test_reference_to_other_capture_path_rejected(self, lib):
        # 正文补一条对另一现代 capture 的引用——引用存在但目标在许可子树外
        root, rid, cid, cid_modern = lib
        article = root / "articles" / "a.md"
        article.write_text(
            article.read_text(encoding="utf-8")
            + f"\n![跨版本](captures/{cid_modern}/assets/x.png)\n",
            encoding="utf-8",
        )
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, f"captures/{cid_modern}/assets/x.png")
        assert exc.value.reason.startswith("not_admitted")


class TestSafety:
    def test_traversal_rejected(self, lib):
        root, rid, cid, _ = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, "../../etc/passwd.png")
        assert exc.value.reason.startswith("unsafe_path")

    def test_absolute_path_rejected(self, lib):
        root, rid, cid, _ = lib
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, "/etc/passwd.png")
        assert exc.value.reason.startswith("unsafe_path")

    def test_symlink_escape_rejected(self, lib, tmp_path):
        root, rid, cid, _ = lib
        outside = tmp_path / "outside.webp"
        outside.write_bytes(_webp((9, 9, 9)))
        (root / "assets" / "a-slug" / "link.webp").symlink_to(outside)
        article = root / "articles" / "a.md"
        article.write_text(
            article.read_text(encoding="utf-8") + "\n![软链](../assets/a-slug/link.webp)\n",
            encoding="utf-8",
        )
        with pytest.raises(ImageAdmissionError) as exc:
            _admit(root, rid, cid, "assets/a-slug/link.webp")
        assert exc.value.reason.startswith("unsafe_path")

    def test_originals_untouched(self, lib):
        root, rid, cid, _ = lib

        def snapshot() -> dict[str, bytes]:
            return {
                p.relative_to(root).as_posix(): p.read_bytes()
                for p in root.rglob("*")
                if p.is_file() and p.suffix in {".md", ".webp", ".png"}
            }

        before = snapshot()
        _admit(root, rid, cid, "assets/a-slug/one.webp")
        _admit(root, rid, cid, "assets/a-slug/two.webp")
        assert snapshot() == before


class TestCaptureDisplayImages:
    def test_lists_registered_and_referenced(self, lib):
        root, rid, cid, _ = lib
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            images = capture_display_images(conn, root, rid, cid)
        finally:
            conn.close()
        paths = [i.rel_path for i in images]
        assert "assets/a-slug/one.webp" in paths  # registered screenshot
        assert "assets/a-slug/two.webp" in paths  # source_text 引用
        assert "assets/a-slug/three.webp" not in paths

    def test_banner_mode_excludes_unreferenced_screenshots(self, lib):
        # include_screenshots=False 排除未被正文引用的过程截图（视频截帧）；
        # 被 source_text 明确引用的 backfill 快照是收藏内容，仍保留
        root, rid, cid, cid_modern = lib
        conn = catalog_connect(root / "catalog.sqlite")
        try:
            modern_all = capture_display_images(conn, root, rid, cid_modern)
            modern_paths = [i.rel_path for i in modern_all]
            assert f"captures/{cid_modern}/assets/frame.png" in modern_paths

            modern_banner = capture_display_images(
                conn, root, rid, cid_modern, include_screenshots=False
            )
            banner_paths = [i.rel_path for i in modern_banner]
            assert f"captures/{cid_modern}/assets/x.png" in banner_paths
            assert f"captures/{cid_modern}/assets/frame.png" not in banner_paths

            legacy_banner = capture_display_images(
                conn, root, rid, cid, include_screenshots=False
            )
            legacy_paths = [i.rel_path for i in legacy_banner]
            assert "assets/a-slug/one.webp" in legacy_paths  # 快照被正文引用
            assert "assets/a-slug/two.webp" in legacy_paths
        finally:
            conn.close()
