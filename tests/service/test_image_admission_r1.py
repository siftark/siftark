"""R14-T01r1 集中修复专项（独立初版审查 REV01/REV03/REV04 反例）。

全部合成资料 + tmp 库：目录软链逃逸（库根 assets / 现代 capture assets /
普通文件软链三种形态）在读取库外内容前拒绝且合法 backfill 不受影响；
SVG 只作为"可安全打开资产"（卡片缩略图跳过后继续找栅格图）；
source_text/导入读取均为预算+1 有限读取。
"""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from siftark.media.image_verify import read_limited
from siftark.service.image_admission import (
    ImageAdmissionError,
    admit_displayable_image,
)


def _png(color=(5, 6, 7), size=(4, 3)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _memory_conn() -> sqlite3.Connection:
    caps_ddl = "CREATE TABLE captures(capture_id TEXT, resource_id TEXT)"
    arts_ddl = "CREATE TABLE artifacts(capture_id TEXT, path TEXT, kind TEXT, created_at TEXT, artifact_id TEXT)"  # noqa: E501
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(caps_ddl)
    conn.execute(arts_ddl)
    return conn


def _seed_source_text(conn: sqlite3.Connection, path: str = "articles/a.md",
                      art_id: str = "art") -> None:
    insert_cap = "INSERT INTO captures VALUES (?, ?)"
    insert_art = "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)"
    conn.execute(insert_cap, ("cid", "rid"))
    conn.execute(insert_art, ("cid", path, "source_text", "2026-01-01", art_id))
    conn.commit()


class TestDirectorySymlinkEscape:
    """REV01：许可子树被软链指向库外 → 整个子树不可用，读取前拒绝。"""

    @pytest.fixture
    def symlink_lib(self, tmp_path: Path):
        root = tmp_path / "lib"
        (root / "articles").mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "private.png").write_bytes(_png())
        (root / "assets").symlink_to(outside, target_is_directory=True)
        (root / "articles" / "a.md").write_text(
            "正文\n\n![合成图](../assets/private.png)\n", encoding="utf-8"
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        return root, conn

    def test_raw_ref_and_clean_ref_both_rejected(self, symlink_lib):
        root, conn = symlink_lib
        for rel in ("assets/private.png", "../assets/private.png"):
            with pytest.raises(ImageAdmissionError) as exc:
                admit_displayable_image(conn, root, "rid", "cid", rel)
            # 两种拒绝类别都成立：干净形态经 resolve_artifact_path 以
            # unsafe_path 拒；原始 ../ 串经许可子树校验以 not_admitted 拒
            assert exc.value.reason.startswith(("not_admitted", "unsafe_path")), rel
        conn.close()

    def test_rejection_precedes_any_read_of_target(self, symlink_lib, monkeypatch):
        """拒绝发生在目标内容读取前：封死 bytes 读取后仍应正常拒绝。"""
        root, conn = symlink_lib

        def _no_read(self):
            raise AssertionError("库外目标内容在准入拒绝前被读取")

        monkeypatch.setattr(Path, "read_bytes", _no_read)
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(conn, root, "rid", "cid", "../assets/private.png")
        conn.close()

    def test_capture_assets_dir_symlink_escape_rejected(self, tmp_path):
        root = tmp_path / "lib2"
        cap_dir = root / "objects" / "rid" / "captures" / "cid" / "assets"
        cap_dir.parent.mkdir(parents=True)
        outside = tmp_path / "outside2"
        outside.mkdir()
        (outside / "frame.png").write_bytes(_png((9, 9, 9)))
        cap_dir.symlink_to(outside, target_is_directory=True)
        (root / "articles").mkdir()
        (root / "articles" / "a.md").write_text(
            "![版本图](../../objects/rid/captures/cid/assets/frame.png)\n",
            encoding="utf-8",
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        with pytest.raises(ImageAdmissionError) as exc:
            admit_displayable_image(
                conn, root, "rid", "cid", "objects/rid/captures/cid/assets/frame.png"
            )
        assert exc.value.reason.startswith(("not_admitted", "unsafe_path"))
        conn.close()

    def test_plain_file_symlink_escape_rejected(self, tmp_path):
        root = tmp_path / "lib3"
        (root / "articles").mkdir(parents=True)
        (root / "assets").mkdir()
        outside = tmp_path / "outside3.png"
        outside.write_bytes(_png((3, 3, 3)))
        (root / "assets" / "link.png").symlink_to(outside)
        (root / "articles" / "a.md").write_text(
            "正文\n\n![文件软链](../assets/link.png)\n", encoding="utf-8"
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        with pytest.raises(ImageAdmissionError) as exc:
            admit_displayable_image(conn, root, "rid", "cid", "../assets/link.png")
        assert exc.value.reason.startswith(("not_admitted", "unsafe_path"))
        conn.close()

    def test_legal_backfill_still_admitted(self, tmp_path):
        """修复不关闭 legacy 支持：真实目录布局的原串引用照常准入。"""
        root = tmp_path / "legal"
        (root / "articles").mkdir(parents=True)
        (root / "assets").mkdir()
        (root / "assets" / "ok.png").write_bytes(_png((1, 2, 3)))
        (root / "articles" / "a.md").write_text(
            "正文\n\n![合法](../assets/ok.png)\n", encoding="utf-8"
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        admitted = admit_displayable_image(conn, root, "rid", "cid", "../assets/ok.png")
        assert admitted.abs_path.read_bytes() == _png((1, 2, 3))
        conn.close()


class _StubSvc:
    """resource_experience 只需 cfg.library_root（读图路径）。"""

    class _Cfg:
        library_root: Path = None  # 由用例赋值

    cfg = _Cfg()
    policy = None


def _svg_memory_lib(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    """SVG+PNG 双登记的真实 catalog（REV03 矩阵共用夹具形态）。"""
    from siftark.catalog import connect as catalog_connect
    from siftark.catalog import init_db

    root = tmp_path / "svglib"
    cap_dir = root / "objects" / "rid" / "captures" / "cid" / "assets"
    cap_dir.mkdir(parents=True)
    (cap_dir / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="3" height="2"/>'
    )
    (cap_dir / "photo.png").write_bytes(_png())
    init_db(root / "catalog.sqlite").close()
    conn = catalog_connect(root / "catalog.sqlite")
    ins_res = "INSERT INTO resources (resource_id, platform, native_id, content_type, title) VALUES (?, ?, ?, ?, ?)"  # noqa: E501
    ins_cap = "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, access_state, adapter, coverage_mode, coverage_complete, missing, dir) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
    ins_art = "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256) VALUES (?, ?, ?, ?, ?, ?, ?)"  # noqa: E501
    ins_job = "INSERT INTO jobs (job_id, resource_id, capture_id, kind, state, permissions) VALUES (?, ?, ?, 'capture', 'completed', '{}')"  # noqa: E501
    conn.execute(ins_res, ("rid", "web", "https://example.com/a", "article", "图文"))
    conn.execute(ins_cap, ("cid", "rid", "https://example.com/a",
                           "2026-01-01T00:00:00Z", "public", "test",
                           "full_text", 1, "[]", "objects/rid/captures/cid"))
    conn.execute(ins_art, ("a1", "cid", "image", "captures/cid/assets/icon.svg",
                            "image/svg+xml", 40, "f" * 64))
    conn.execute(ins_art, ("a2", "cid", "image", "captures/cid/assets/photo.png",
                            "image/png", 64, "e" * 64))
    conn.execute(ins_job, ("j1", "rid", "cid"))
    conn.commit()
    return root, conn


class TestSvgThumbnailPolicy:
    """REV03：卡片缩略图只取栅格候选；SVG 保留安全打开。"""

    def test_card_picks_raster_after_svg(self, tmp_path):
        """SVG 首项 + PNG 次项：experience 选 PNG（跳过 SVG 继续找）。"""
        from siftark.application.experience import resource_experience

        root, conn = _svg_memory_lib(tmp_path)
        _StubSvc.cfg.library_root = root
        item = resource_experience(conn, _StubSvc(), "rid")
        assert item["image"]["path"].endswith(".png")
        assert item["image"]["is_svg"] is False
        conn.close()

    def test_only_svg_capture_has_no_card_image(self, tmp_path):
        """只有 SVG 的 capture：experience 不带 image（缩略图不内联 SVG）。"""
        from siftark.application.experience import resource_experience

        root, conn = _svg_memory_lib(tmp_path)
        del_png = "DELETE FROM artifacts WHERE path LIKE '%.png'"
        conn.execute(del_png)
        conn.commit()
        _StubSvc.cfg.library_root = root
        item = resource_experience(conn, _StubSvc(), "rid")
        assert "image" not in item
        conn.close()


class TestBoundedReads:
    """REV04：读取上限是真实的读取边界，不是读后截断。"""

    def test_read_limited_returns_at_most_limit_plus_one(self, tmp_path):
        f = tmp_path / "big.bin"
        f.write_bytes(b"x" * 300)
        assert len(read_limited(f, 64)) == 65
        assert read_limited(f, 300) == b"x" * 300
        assert len(read_limited(f, 299)) == 300  # 超限可辨别（+1 语义）

    def test_source_ref_scan_is_bounded(self, tmp_path, monkeypatch):
        """超限原文不整读：引用位于上限之外时不被发现（上限即读取边界）。"""
        import siftark.service.image_admission as admission

        root = tmp_path / "bounded"
        (root / "articles").mkdir(parents=True)
        (root / "assets").mkdir()
        (root / "assets" / "far.png").write_bytes(_png())
        filler = "字" * 400  # 1200B > 缩小后的上限
        (root / "articles" / "a.md").write_text(
            filler + "\n![远图](../assets/far.png)\n", encoding="utf-8"
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        monkeypatch.setattr(admission, "_SOURCE_TEXT_READ_CAP", 256)
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(conn, root, "rid", "cid", "../assets/far.png")

        # 引用在上限内 → 正常发现（合法 legacy 不受影响）
        (root / "articles" / "b.md").write_text(
            "![近图](../assets/far.png)\n" + filler, encoding="utf-8"
        )
        conn.execute(
            "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
            ("cid", "articles/b.md", "source_text", "2026-01-01", "art2"),
        )
        conn.commit()
        admitted = admit_displayable_image(conn, root, "rid", "cid", "../assets/far.png")
        assert admitted.source == "source_text_ref"
        conn.close()


class TestR2InternalSymlinkBoundaries:
    """R14-T01r2 R1-01：库内软链不得把 legacy 引用重定向到另一 resource/capture。

    期望子树（库根 assets / 本 capture assets）自身与候选路径全部组件按
    对象路径既定纪律拒绝软链——拒绝发生在读取目标图片字节之前；正常
    backfill（真实文件）不受影响。
    """

    def _make_lib(self, tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
        root = tmp_path / "lib"
        (root / "articles").mkdir(parents=True)
        (root / "articles" / "a.md").write_text(
            "正文\n\n![合成图](../assets/private.png)\n", encoding="utf-8"
        )
        conn = _memory_conn()
        _seed_source_text(conn)
        return root, conn

    def _place_other_capture_image(self, root: Path, rid="other-rid", cid="other-cid") -> Path:
        target = root / "objects" / rid / "captures" / cid / "assets"
        target.mkdir(parents=True)
        img = target / "private.png"
        img.write_bytes(_png())
        return target

    def test_internal_cross_resource_symlink_rejected(self, tmp_path):
        """审查反例：root/assets 软链到库内另一 resource/capture 的 assets。"""
        root, conn = self._make_lib(tmp_path)
        target = self._place_other_capture_image(root)
        (root / "assets").symlink_to(target, target_is_directory=True)
        for rel in ("../assets/private.png", "assets/private.png"):
            with pytest.raises(ImageAdmissionError) as exc:
                admit_displayable_image(conn, root, "rid", "cid", rel)
            assert exc.value.reason.startswith(("not_admitted", "unsafe_path")), rel
        conn.close()

    def test_capture_assets_symlink_to_same_resource_other_capture_rejected(
        self, tmp_path
    ):
        """本 capture assets 子树软链到同资源另一 capture：许可根本就不是它。"""
        root, conn = self._make_lib(tmp_path)
        target = self._place_other_capture_image(root, rid="rid", cid="other-cid")
        mine = root / "objects" / "rid" / "captures" / "cid" / "assets"
        mine.parent.mkdir(parents=True)
        mine.symlink_to(target, target_is_directory=True)
        # source_text 的引用改指本 capture 子树（软链重定向的目标正是另一 capture）
        (root / "articles" / "a.md").write_text(
            "![图](../objects/rid/captures/cid/assets/private.png)\n", encoding="utf-8"
        )
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(
                conn, root, "rid", "cid",
                "../objects/rid/captures/cid/assets/private.png",
            )
        conn.close()

    def test_same_resource_other_capture_real_dir_still_rejected(self, tmp_path):
        """无软链的“另一现代 capture 路径”本就不在许可集合（契约保持）。"""
        root, conn = self._make_lib(tmp_path)
        self._place_other_capture_image(root, rid="rid", cid="other-cid")
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(
                conn, root, "rid", "cid",
                "../objects/rid/captures/other-cid/assets/private.png",
            )
        conn.close()

    def test_plain_file_symlink_inside_library_rejected_before_read(
        self, tmp_path, monkeypatch
    ):
        """最终文件是软链（指向库内另一 capture 文件）：读取字节前拒绝。"""
        root, conn = self._make_lib(tmp_path)
        target = self._place_other_capture_image(root)
        (root / "assets").mkdir()
        (root / "assets" / "private.png").symlink_to(
            target / "private.png", target_is_directory=False
        )
        original = Path.read_bytes

        def _no_read(self):
            raise AssertionError("拒绝必须发生在读取目标图片字节之前")

        monkeypatch.setattr(Path, "read_bytes", _no_read)
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(conn, root, "rid", "cid", "../assets/private.png")
        monkeypatch.setattr(Path, "read_bytes", original)
        conn.close()

    def test_intermediate_dir_symlink_inside_library_rejected(self, tmp_path):
        """assets 下中间目录是软链（指向库内另一 capture 的 assets）同样拒。"""
        root, conn = self._make_lib(tmp_path)
        target = self._place_other_capture_image(root)
        (root / "assets").mkdir()
        (root / "assets" / "sub").symlink_to(target, target_is_directory=True)
        (root / "articles" / "a.md").write_text(
            "![图](../assets/sub/private.png)\n", encoding="utf-8"
        )
        with pytest.raises(ImageAdmissionError):
            admit_displayable_image(conn, root, "rid", "cid", "../assets/sub/private.png")
        conn.close()

    def test_normal_legacy_in_both_bases_still_admitted(self, tmp_path):
        """真实文件的 legacy 引用在库根 assets 与本 capture assets 两基都过。"""
        root, conn = self._make_lib(tmp_path)
        (root / "assets").mkdir()
        (root / "assets" / "private.png").write_bytes(_png())
        admitted = admit_displayable_image(
            conn, root, "rid", "cid", "../assets/private.png"
        )
        assert admitted.source == "source_text_ref"
        mine = root / "objects" / "rid" / "captures" / "cid" / "assets"
        mine.mkdir(parents=True)
        (mine / "pic.png").write_bytes(_png())
        (root / "articles" / "a.md").write_text(
            "![a](../assets/private.png)\n\n![b](../objects/rid/captures/cid/assets/pic.png)\n",
            encoding="utf-8",
        )
        admitted2 = admit_displayable_image(
            conn, root, "rid", "cid",
            "../objects/rid/captures/cid/assets/pic.png",
        )
        assert admitted2.source == "source_text_ref"
        assert admitted2.abs_path == mine / "pic.png"
        conn.close()


class TestR3RegisteredBranchBoundaries:
    """R14-T01r3 R2-01：登记分支同套归属/软链纪律（读取图片字节前）。

    登记行只证明"该 capture 声明过这张图"；磁盘位置仍须过完整纪律——
    captures/ 前缀归属本 capture、root→文件全组件无软链。合法的现代
    登记路径与 backfill 库根坐标快照不受影响。
    """

    def _registered_conn(self) -> sqlite3.Connection:
        caps_ddl = "CREATE TABLE captures(capture_id TEXT, resource_id TEXT)"
        arts_ddl = "CREATE TABLE artifacts(capture_id TEXT, path TEXT, kind TEXT, created_at TEXT, artifact_id TEXT)"  # noqa: E501
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(caps_ddl)
        conn.execute(arts_ddl)
        insert_cap = "INSERT INTO captures VALUES (?, ?)"
        conn.execute(insert_cap, ("cid", "rid"))
        conn.commit()
        return conn

    def _register(self, conn: sqlite3.Connection, rel: str, kind: str = "image") -> None:
        insert_art = "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)"
        conn.execute(insert_art, ("cid", rel, kind, "2026-01-01", "a1"))
        conn.commit()

    def test_registered_file_symlink_rejected_before_read(self, tmp_path, monkeypatch):
        """审查反例：登记路径的文件被软链替换为同资源另一 capture 的图。"""
        root = tmp_path / "lib"
        one = root / "objects" / "rid" / "captures" / "cid" / "assets"
        other = root / "objects" / "rid" / "captures" / "other-cid" / "assets"
        one.mkdir(parents=True)
        other.mkdir(parents=True)
        (other / "other.png").write_bytes(_png())
        (one / "one.png").symlink_to(other / "other.png", target_is_directory=False)
        conn = self._registered_conn()
        self._register(conn, "captures/cid/assets/one.png")

        def _no_read(self):
            raise AssertionError("拒绝必须发生在读取目标图片字节之前")

        monkeypatch.setattr(Path, "read_bytes", _no_read)
        with pytest.raises(ImageAdmissionError, match="symlink"):
            admit_displayable_image(conn, root, "rid", "cid", "captures/cid/assets/one.png")
        monkeypatch.setattr(Path, "read_bytes", Path.read_bytes)
        conn.close()

    def test_registered_directory_symlink_rejected(self, tmp_path):
        """登记 assets 目录本身软链到另一 capture 的 assets：许可根不是它。"""
        root = tmp_path / "lib"
        other = root / "objects" / "rid" / "captures" / "other-cid" / "assets"
        other.mkdir(parents=True)
        (other / "x.png").write_bytes(_png())
        mine = root / "objects" / "rid" / "captures" / "cid" / "assets"
        mine.parent.mkdir(parents=True)
        mine.symlink_to(other, target_is_directory=True)
        conn = self._registered_conn()
        self._register(conn, "captures/cid/assets/x.png")
        with pytest.raises(ImageAdmissionError, match="symlink"):
            admit_displayable_image(conn, root, "rid", "cid", "captures/cid/assets/x.png")
        conn.close()

    def test_registered_row_for_other_capture_rejected(self, tmp_path):
        """登记行路径词法指向同资源另一 capture（真实文件、无软链）也拒。"""
        root = tmp_path / "lib"
        other = root / "objects" / "rid" / "captures" / "other-cid" / "assets"
        other.mkdir(parents=True)
        (other / "x.png").write_bytes(_png())
        conn = self._registered_conn()
        self._register(conn, "captures/other-cid/assets/x.png")
        with pytest.raises(ImageAdmissionError, match="unsafe_path"):
            admit_displayable_image(conn, root, "rid", "cid", "captures/other-cid/assets/x.png")
        conn.close()

    def test_registered_dotdot_prefix_drift_rejected(self, tmp_path):
        """captures/ 前缀经 .. 折叠漂移到他人 capture：归属即拒。"""
        root = tmp_path / "lib"
        other = root / "objects" / "rid" / "captures" / "other-cid" / "assets"
        other.mkdir(parents=True)
        (other / "x.png").write_bytes(_png())
        conn = self._registered_conn()
        self._register(conn, "captures/cid/../../other-cid/assets/x.png")
        with pytest.raises(ImageAdmissionError, match="unsafe_path"):
            admit_displayable_image(
                conn, root, "rid", "cid", "captures/cid/../../other-cid/assets/x.png"
            )
        conn.close()

    def test_legal_registered_modern_and_backfill_still_admitted(self, tmp_path):
        """合法形态不受影响：现代 capture 登记图 + backfill 库根坐标快照。"""
        root = tmp_path / "lib"
        mine = root / "objects" / "rid" / "captures" / "cid" / "assets"
        mine.mkdir(parents=True)
        (mine / "real.png").write_bytes(_png())
        (root / "assets" / "a-slug").mkdir(parents=True)
        (root / "assets" / "a-slug" / "one.webp").write_bytes(_png())
        conn = self._registered_conn()
        insert_art = "INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)"
        conn.execute(insert_art, ("cid", "captures/cid/assets/real.png", "image", "2026-01-01", "a1"))  # noqa: E501
        conn.execute(insert_art, ("cid", "assets/a-slug/one.webp", "screenshot", "2026-01-01", "a2"))  # noqa: E501
        conn.commit()
        modern = admit_displayable_image(conn, root, "rid", "cid", "captures/cid/assets/real.png")
        assert modern.source == "registered" and modern.kind == "image"
        backfill = admit_displayable_image(conn, root, "rid", "cid", "assets/a-slug/one.webp")
        assert backfill.source == "registered" and backfill.kind == "screenshot"
        conn.close()
