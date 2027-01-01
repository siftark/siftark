"""R14-T01 独立图片导入矩阵（独立复核 C3：身份/manifest/无 retype）。

全部离线：tmp 假库根 + Pillow 合成图片（零网络、零云模型、零真实库根）。
身份断言逐条对应交接 C3：内容 sha256 命名空间去重、同来源不同图分资源、
既有网页资源不被改型（platform 隔离），manifest 契约向后兼容且
additionalProperties=false 纪律不放松。
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from siftark.catalog import connect as catalog_connect
from siftark.identity.types import CanonicalIdentity
from siftark.objects.manifest import ManifestInvalid, validate_manifest
from siftark.service import ClipService, ImportFileError, LibraryConfig
from siftark.service.reader_nav import read_range


def _png(color=(3, 7, 11), size=(9, 6)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _gif_animated() -> bytes:
    buf = io.BytesIO()
    frames = []
    for color in [(255, 0, 0), (0, 0, 255)]:
        frame = Image.new("P", (4, 4))
        frame.putpalette([*color, 0, 0, 0] * 85)
        frames.append(frame)
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=100, loop=0)
    return buf.getvalue()


def _write(tmp_path: Path, name: str, data: bytes | str) -> Path:
    f = tmp_path / name
    if isinstance(data, str):
        f.write_text(data, encoding="utf-8")
    else:
        f.write_bytes(data)
    return f


@pytest.fixture()
def service(cfg: LibraryConfig) -> ClipService:
    return ClipService(cfg)


class TestImportPipeline:
    def test_png_import_completed(self, service, cfg, tmp_path):
        data = _png()
        src = _write(tmp_path, "photo.png", data)
        result = service.import_image_file(src, source_url="https://example.com/a.png")

        assert result.state == "completed"
        assert result.duplicate is False
        digest = hashlib.sha256(data).hexdigest()
        native_id = digest[:16]

        conn = catalog_connect(cfg.catalog_path)
        try:
            rid = result.resource_id
            res_sql = "SELECT platform, native_id, content_type FROM resources WHERE resource_id=?"  # noqa: E501
            res = conn.execute(res_sql, (rid,)).fetchone()
            assert tuple(res) == ("image", native_id, "image")

            cid_sql = "SELECT capture_id FROM jobs WHERE job_id=?"
            cid = conn.execute(cid_sql, (result.job_id,)).fetchone()["capture_id"]
            cap_sql = "SELECT coverage_mode, coverage_complete, adapter, submitted_url FROM captures WHERE capture_id=?"  # noqa: E501
            cap = conn.execute(cap_sql, (cid,)).fetchone()
            assert cap["coverage_mode"] == "image_content"
            assert cap["coverage_complete"] == 1
            assert cap["adapter"] == "local_import"
            assert cap["submitted_url"] == "https://example.com/a.png"

            art_sql = "SELECT kind, path, mime, bytes, sha256 FROM artifacts WHERE capture_id=?"  # noqa: E501
            art = conn.execute(art_sql, (cid,)).fetchone()
            assert art["kind"] == "image"
            assert art["path"] == f"captures/{cid}/assets/{native_id}.png"
            assert art["sha256"] == digest
            assert art["bytes"] == len(data)
            saved = cfg.library_root / "objects" / rid / art["path"]
            assert saved.read_bytes() == data  # 原件字节原样保存

            # 索引任务仅登记（本地后台处理），绝不登记 summarize（零云调用）
            kind_sql = "SELECT kind FROM jobs WHERE capture_id=?"
            kinds = [r["kind"] for r in conn.execute(kind_sql, (cid,))]
            assert "index" in kinds
            assert "summarize" not in kinds

            blocks = read_range(conn, cid, limit=20).blocks
            assert any(b.kind == "heading" for b in blocks)
            # markdown 图片在块层是段落文本承载 ![alt](ref)，渲染期经
            # asset_src 改写为 /api/assets 端点（reader.py `_local_image_html`）
            assert any(
                b.kind == "paragraph" and f"]({art['path']})" in b.text for b in blocks
            )
        finally:
            conn.close()

        manifest = json.loads(
            (cfg.library_root / "objects" / rid / "manifest.json").read_text("utf-8")
        )
        validate_manifest(manifest)
        assert manifest["content_type"] == "image"
        img = manifest["images"][0]
        assert img["format"] == "PNG"
        assert (img["width"], img["height"], img["frames"]) == (9, 6, 1)
        assert img["status"] == "saved"

    def test_local_import_without_source_url_uses_local_marker(self, service, cfg, tmp_path):
        src = _write(tmp_path, "snap.png", _png((1, 1, 1)))
        result = service.import_image_file(src)
        conn = catalog_connect(cfg.catalog_path)
        try:
            cid_sql = "SELECT capture_id FROM jobs WHERE job_id=?"
            cid = conn.execute(cid_sql, (result.job_id,)).fetchone()["capture_id"]
            cap_sql = "SELECT submitted_url FROM captures WHERE capture_id=?"
            row = conn.execute(cap_sql, (cid,)).fetchone()
            assert row["submitted_url"].startswith("local-image:")
        finally:
            conn.close()

    def test_note_used_as_title_and_persisted(self, service, cfg, tmp_path):
        src = _write(tmp_path, "titled.png", _png((2, 2, 2)))
        result = service.import_image_file(src, note="设计参考图")
        conn = catalog_connect(cfg.catalog_path)
        try:
            title_sql = "SELECT title FROM resources WHERE resource_id=?"
            title = conn.execute(title_sql, (result.resource_id,)).fetchone()["title"]
        finally:
            conn.close()
        assert title == "设计参考图"


class TestIdentityMatrix:
    def test_same_image_same_resource_new_capture(self, service, cfg, tmp_path):
        data = _png((9, 9, 9))
        r1 = service.import_image_file(_write(tmp_path, "a.png", data))
        r2 = service.import_image_file(_write(tmp_path, "b.png", data))
        assert r2.resource_id == r1.resource_id
        assert r2.duplicate is True
        assert r2.job_id != r1.job_id
        conn = catalog_connect(cfg.catalog_path)
        try:
            count_sql = "SELECT COUNT(*) FROM captures WHERE resource_id=?"
            n = conn.execute(count_sql, (r1.resource_id,)).fetchone()[0]
            assert n == 2  # 两次导入两个 capture，旧件不覆盖（铁律 4）
        finally:
            conn.close()

    def test_different_image_same_source_url_different_resources(self, service, tmp_path):
        url = "https://example.com/gallery/page"
        r1 = service.import_image_file(
            _write(tmp_path, "one.png", _png((1, 2, 3))), source_url=url
        )
        r2 = service.import_image_file(
            _write(tmp_path, "two.png", _png((4, 5, 6))), source_url=url
        )
        assert r1.resource_id != r2.resource_id  # 身份=内容哈希，来源 URL 只是溯源

    def test_image_identity_platform_registered(self):
        identity = CanonicalIdentity("image", "0123456789abcdef", None)
        assert identity.platform == "image"
        with pytest.raises(ValueError):
            CanonicalIdentity("vector-graphics", "0123456789abcdef", None)

    def test_article_resource_not_retyped(self, cfg, make_transport, tmp_path):
        """先文章后图片（同来源 URL）：网页资源不被改型/不吞并。"""
        from tests.service.conftest import ARTICLE_URL

        svc = ClipService(cfg, transport=make_transport())
        html = ("<html><head><title>文章标题</title></head><body><article>"
                "<h1>文章标题</h1><p>正文段落足够长，供可读性算法提取。</p>"
                "</article></body></html>")
        article = svc.import_manual_file(
            _write(tmp_path, "page.html", html), ARTICLE_URL
        )
        image = svc.import_image_file(
            _write(tmp_path, "cover.png", _png((7, 7, 7))), source_url=ARTICLE_URL
        )
        assert image.resource_id != article.resource_id
        conn = catalog_connect(cfg.catalog_path)
        try:
            res_sql = "SELECT platform, content_type FROM resources WHERE resource_id=?"  # noqa: E501
            row = conn.execute(res_sql, (article.resource_id,)).fetchone()
            assert tuple(row) == ("web", "article")  # 不 retype、不改平台

            # 同 URL 再抓取仍解析回网页资源（不落入 image 命名空间）
            again = svc.capture_url(ARTICLE_URL)
            assert again.resource_id == article.resource_id
        finally:
            conn.close()


class TestErrorMatrix:
    def test_file_not_found(self, service, tmp_path):
        with pytest.raises(ImportFileError, match="file_not_found"):
            service.import_image_file(tmp_path / "nope.png")

    @pytest.mark.parametrize("name", ["x.svg", "x.bmp", "x.txt", "x"])
    def test_unsupported_suffix(self, service, tmp_path, name):
        f = _write(tmp_path, name, b"whatever")
        with pytest.raises(ImportFileError, match="unsupported_format"):
            service.import_image_file(f)

    def test_empty_file(self, service, tmp_path):
        with pytest.raises(ImportFileError, match="empty_file"):
            service.import_image_file(_write(tmp_path, "e.png", b""))

    def test_too_large(self, service, tmp_path, monkeypatch):
        monkeypatch.setattr(service, "IMPORT_MAX_BYTES", 8)
        with pytest.raises(ImportFileError, match="too_large"):
            service.import_image_file(_write(tmp_path, "big.png", _png()))

    def test_decode_failed_fake_suffix(self, service, tmp_path):
        with pytest.raises(ImportFileError, match="decode_failed"):
            service.import_image_file(_write(tmp_path, "fake.png", b"not a png at all"))

    def test_animated_gif_rejected(self, service, tmp_path):
        with pytest.raises(ImportFileError, match="animated_image"):
            service.import_image_file(_write(tmp_path, "anim.gif", _gif_animated()))

    def test_dimensions_exceeded(self, service, tmp_path):
        buf = io.BytesIO()
        Image.new("1", (12001, 1), 1).save(buf, format="PNG")
        with pytest.raises(ImportFileError, match="dimensions_exceeded"):
            service.import_image_file(_write(tmp_path, "wide.png", buf.getvalue()))

    @pytest.mark.parametrize("url", ["ftp://example.com/x", "javascript:alert(1)", "example.com/x"])
    def test_invalid_source_url(self, service, tmp_path, url):
        with pytest.raises(ImportFileError, match="invalid_source_url"):
            service.import_image_file(_write(tmp_path, "u.png", _png()), source_url=url)

    def test_failed_import_leaves_no_catalog_rows(self, service, cfg, tmp_path):
        with pytest.raises(ImportFileError):
            service.import_image_file(_write(tmp_path, "bad.png", b"junk"))
        conn = catalog_connect(cfg.catalog_path)
        try:
            n1_sql = "SELECT COUNT(*) FROM resources"
            n2_sql = "SELECT COUNT(*) FROM captures"
            assert conn.execute(n1_sql).fetchone()[0] == 0
            assert conn.execute(n2_sql).fetchone()[0] == 0
        finally:
            conn.close()


class TestManifestContract:
    def test_imported_manifest_validates(self, service, cfg, tmp_path):
        result = service.import_image_file(_write(tmp_path, "m.png", _png((5, 5, 5))))
        manifest = json.loads(
            (cfg.library_root / "objects" / result.resource_id / "manifest.json")
            .read_text("utf-8")
        )
        validate_manifest(manifest)

    def test_old_shape_manifest_still_validates(self, service, cfg, tmp_path):
        """旧形态（无 images、article 口径）在同一 schema 下仍合法。"""
        result = service.import_image_file(_write(tmp_path, "old.png", _png((6, 6, 6))))
        path = cfg.library_root / "objects" / result.resource_id / "manifest.json"
        manifest = json.loads(path.read_text("utf-8"))
        legacy = dict(manifest)
        legacy.pop("images")
        legacy["content_type"] = "article"
        legacy["coverage"] = {"mode": "full_text", "complete": True, "missing": []}
        validate_manifest(legacy)

    def test_unknown_top_level_key_rejected(self, service, cfg, tmp_path):
        result = service.import_image_file(_write(tmp_path, "k.png", _png((7, 7, 7))))
        path = cfg.library_root / "objects" / result.resource_id / "manifest.json"
        manifest = json.loads(path.read_text("utf-8"))
        manifest["images_meta"] = {"evil": 1}
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_unknown_field_in_images_entry_rejected(self, service, cfg, tmp_path):
        result = service.import_image_file(_write(tmp_path, "i.png", _png((8, 8, 8))))
        path = cfg.library_root / "objects" / result.resource_id / "manifest.json"
        manifest = json.loads(path.read_text("utf-8"))
        manifest["images"][0]["thumbnail_path"] = "captures/x/thumb.png"
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_schema_version_unchanged(self):
        from siftark.objects.manifest import MANIFEST_SCHEMA

        const = MANIFEST_SCHEMA["properties"]["schema_version"]["const"]
        assert const == 1  # 本卡零 DDL、零 schema 版本迁移


class TestR1SourceUrlPrecheck:
    """R14-T01r1 REV02：来源 URL 预检在任何副作用与文件读取之前。"""

    def _counts(self, cfg):
        conn = catalog_connect(cfg.catalog_path)
        try:
            res_sql = "SELECT COUNT(*) FROM resources"
            cap_sql = "SELECT COUNT(*) FROM captures"
            art_sql = "SELECT COUNT(*) FROM artifacts"
            job_sql = "SELECT COUNT(*) FROM jobs"
            return {
                "resources": conn.execute(res_sql).fetchone()[0],
                "captures": conn.execute(cap_sql).fetchone()[0],
                "artifacts": conn.execute(art_sql).fetchone()[0],
                "jobs": conn.execute(job_sql).fetchone()[0],
            }
        finally:
            conn.close()

    def test_sensitive_query_rejected_before_any_side_effect(
        self, service, cfg, tmp_path, monkeypatch
    ):
        import siftark.media.image_verify as iv

        reads: list[str] = []
        original = iv.read_limited

        def _spy(path, limit):
            reads.append(str(path))
            return original(path, limit)

        monkeypatch.setattr(iv, "read_limited", _spy)
        src = _write(tmp_path, "s.png", _png((4, 4, 4)))
        with pytest.raises(ImportFileError, match="invalid_source_url"):
            service.import_image_file(
                src, source_url="https://example.com/image?token=synthetic-fixture"
            )
        assert reads == []  # 预检先于文件读取
        assert self._counts(cfg) == {
            "resources": 0, "captures": 0, "artifacts": 0, "jobs": 0,
        }
        # init_library 建标准目录属正常；断言对象库内零文件（无未登记原图）
        leftovers = [p for p in (cfg.library_root / "objects").rglob("*") if p.is_file()]
        assert leftovers == []

    @pytest.mark.parametrize("url", ["https://", "https:///path", "http://", "ftp://x/y"])
    def test_structurally_invalid_urls_rejected(self, service, cfg, tmp_path, url):
        src = _write(tmp_path, "u.png", _png((5, 5, 5)))
        with pytest.raises(ImportFileError, match="invalid_source_url"):
            service.import_image_file(src, source_url=url)
        assert self._counts(cfg)["jobs"] == 0

    def test_ordinary_query_still_accepted(self, service, cfg, tmp_path):
        src = _write(tmp_path, "q.png", _png((6, 6, 6)))
        result = service.import_image_file(
            src, source_url="https://example.com/pic?size=large&crop=none"
        )
        assert result.state == "completed"

    def test_too_large_by_stat_without_full_read(self, service, cfg, tmp_path, monkeypatch):
        """REV04：stat 预检先于读取——超大文件不进入 read_limited。"""
        import siftark.media.image_verify as iv

        src = _write(tmp_path, "huge.png", _png((7, 7, 7)))
        monkeypatch.setattr(service, "IMPORT_MAX_BYTES", 8)

        def _no_read(path, limit):
            raise AssertionError("超上限文件不应被读取")

        monkeypatch.setattr(iv, "read_limited", _no_read)
        with pytest.raises(ImportFileError, match="too_large"):
            service.import_image_file(src)


class TestR1HonestTerminalStates:
    """R14-T01r1 REV02 + T01r2 R1-02：writer/登记/manifest 失败的诚实终态。

    R1-02 受控顺序重排后：catalog 登记在前，资源级 manifest 于提交成功后
    发布——提交前失败（复制/登记）清目录+CANCELLED 且旧 manifest 字节
    天然保住；提交后 manifest 发布失败（防御层）保留已登记资产并落
    retryable_failure，不再删已提交 capture。
    """

    def test_manifest_publish_failure_after_commit_retains_assets(
        self, service, cfg, tmp_path, monkeypatch
    ):
        from siftark.objects.manifest import ManifestInvalid
        from siftark.objects.writer import CaptureWriter

        def _boom(self, manifest):
            raise ManifestInvalid("$.submitted_url: 禁式")

        monkeypatch.setattr(CaptureWriter, "write_manifest", _boom)
        src = _write(tmp_path, "m.png", _png((8, 8, 8)))
        with pytest.raises(ImportFileError, match="manifest_rejected"):
            service.import_image_file(src)
        conn = catalog_connect(cfg.catalog_path)
        try:
            state_sql = "SELECT state FROM jobs WHERE kind='capture'"
            cap_sql = "SELECT COUNT(*) FROM captures"
            art_sql = "SELECT COUNT(*) FROM artifacts"
            # capture 已登记、资产保留；任务落可重试失败（不是 cancelled；
            # 提交内登记的 index 任务保持 queued 等后台索引，属正当状态）
            assert conn.execute(state_sql).fetchone()["state"] == "retryable_failure"
            assert conn.execute(cap_sql).fetchone()[0] == 1
            assert conn.execute(art_sql).fetchone()[0] == 1
        finally:
            conn.close()
        # 已提交原图保留（不清理已登记资产）
        saved = [p for p in (cfg.library_root / "objects").rglob("*.png")]
        assert len(saved) == 1

    def test_registration_failure_cancels_cleans_and_reraises(
        self, service, cfg, tmp_path, monkeypatch
    ):
        def _boom(conn, capture_id, **kwargs):
            raise RuntimeError("synthetic registration failure")

        # local_files 顶层已绑定名字——patch 其命名空间才能命中
        monkeypatch.setattr(
            "siftark.service.local_files.index_capture_vector", _boom
        )
        src = _write(tmp_path, "r.png", _png((9, 9, 9)))
        with pytest.raises(RuntimeError, match="synthetic registration failure"):
            service.import_image_file(src)
        conn = catalog_connect(cfg.catalog_path)
        try:
            state_sql = "SELECT state FROM jobs"
            assert conn.execute(state_sql).fetchone()["state"] == "cancelled"
            # R1-02：登记失败时 manifest 从未发布——不存在悬空清单
            manifests = list((cfg.library_root / "objects").rglob("manifest.json"))
            assert manifests == []
        finally:
            conn.close()
        leftovers = [p for p in (cfg.library_root / "objects").rglob("*.png")]
        assert leftovers == []


class TestR2UrlStructure:
    """R14-T01r2 R1-04：userinfo/畸形IPv6/非法端口结构化拒绝，副作用前、不回显。"""

    @pytest.mark.parametrize(
        "url",
        [
            "https://synthetic-user:synthetic-pass@example.com/picture",
            "https://synthetic-user@example.com/picture",
            "https://@example.com/picture",  # 空 userinfo 形态同样拒
            "https://[synthetic-broken",  # 畸形 IPv6：urlparse 抛 ValueError
            "https://example.com:abc/x",  # 非数字端口
            "https://example.com:99999/x",  # 越界端口
        ],
    )
    def test_structured_invalid_rejected_before_side_effects(
        self, service, cfg, tmp_path, monkeypatch, url
    ):
        import siftark.media.image_verify as iv

        reads: list[str] = []
        original = iv.read_limited

        def _spy(path, limit):
            reads.append(str(path))
            return original(path, limit)

        monkeypatch.setattr(iv, "read_limited", _spy)
        src = _write(tmp_path, "x.png", _png((4, 4, 4)))
        with pytest.raises(ImportFileError) as exc_info:
            service.import_image_file(src, source_url=url)
        # 统一脱敏类别；错误正文绝不回显输入 URL（敏感值不进日志/错误）
        assert "invalid_source_url" in str(exc_info.value)
        assert url not in str(exc_info.value)
        assert reads == []  # 预检先于文件读取
        conn = catalog_connect(cfg.catalog_path)
        try:
            count_sql = "SELECT COUNT(*) FROM jobs"
            assert conn.execute(count_sql).fetchone()[0] == 0
        finally:
            conn.close()
        files = [p for p in (cfg.library_root / "objects").rglob("*") if p.is_file()]
        assert files == []

    def test_userinfo_never_reaches_manifest(self, service, cfg, tmp_path):
        """userinfo URL 被拒后，库内不存在任何含该串的 manifest。"""
        url = "https://synthetic-user:synthetic-pass@example.com/picture"
        src = _write(tmp_path, "ui.png", _png((5, 5, 5)))
        with pytest.raises(ImportFileError, match="invalid_source_url"):
            service.import_image_file(src, source_url=url)
        for manifest in (cfg.library_root / "objects").rglob("manifest.json"):
            assert "synthetic-user" not in manifest.read_text("utf-8")


class TestR2ManifestConsistency:
    """R14-T01r2 R1-02：登记失败时 catalog/资源 manifest/旧 capture 三方一致。

    受控顺序（catalog 提交在前、manifest 发布在后）下，失败路径根本不触碰
    资源 manifest——首导/重复导入失败不留悬空清单，也不覆盖同资源另一
    成功版本已发布的 manifest。
    """

    def _manifest_bytes(self, cfg, resource_id: str) -> bytes:
        return (cfg.library_root / "objects" / resource_id / "manifest.json").read_bytes()

    def test_duplicate_registration_failure_preserves_old_state(
        self, service, cfg, tmp_path, monkeypatch
    ):
        """审查探针场景：重复导入时 index 登记注入失败 → 旧 manifest 字节、
        旧 capture/原图、catalog 行全部原样；新 capture 目录清理。"""
        src = _write(tmp_path, "d.png", _png((10, 10, 10)))
        first = service.import_image_file(src)
        old_manifest = self._manifest_bytes(cfg, first.resource_id)
        conn = catalog_connect(cfg.catalog_path)
        try:
            old_captures_sql = "SELECT capture_id FROM captures WHERE resource_id=?"
            old_capture_ids = [
                r["capture_id"]
                for r in conn.execute(old_captures_sql, (first.resource_id,)).fetchall()
            ]
        finally:
            conn.close()
        old_files = sorted(
            p.read_bytes()
            for p in (cfg.library_root / "objects" / first.resource_id).rglob("*.png")
        )

        def _boom(conn, capture_id, **kwargs):
            raise RuntimeError("synthetic index registration failure")

        monkeypatch.setattr(
            "siftark.service.local_files.index_capture_vector", _boom
        )
        with pytest.raises(RuntimeError, match="synthetic index registration failure"):
            service.import_image_file(src)

        # manifest 字节与失败前逐字一致（不再被新 capture 的清单替换）
        assert self._manifest_bytes(cfg, first.resource_id) == old_manifest
        manifest_now = json.loads(self._manifest_bytes(cfg, first.resource_id))
        target = (
            cfg.library_root / "objects" / first.resource_id / manifest_now["artifacts"][0]["path"]
        )
        assert target.exists()  # 清单指向的文件真实存在（无悬空）
        # 旧 capture/原图原样；catalog 仍只有旧 capture；任务落 cancelled
        assert manifest_now["capture_id"] in old_capture_ids
        now_files = sorted(
            p.read_bytes()
            for p in (cfg.library_root / "objects" / first.resource_id).rglob("*.png")
        )
        assert now_files == old_files
        conn = catalog_connect(cfg.catalog_path)
        try:
            caps_sql = "SELECT capture_id FROM captures WHERE resource_id=?"
            now_capture_ids = [
                r["capture_id"]
                for r in conn.execute(caps_sql, (first.resource_id,)).fetchall()
            ]
            assert now_capture_ids == old_capture_ids
            cancelled_sql = "SELECT COUNT(*) FROM jobs WHERE kind='capture' AND state='cancelled'"
            assert conn.execute(cancelled_sql).fetchone()[0] == 1
        finally:
            conn.close()

    def test_failure_never_clobbers_newer_success_manifest(
        self, service, cfg, tmp_path, monkeypatch
    ):
        """同资源交替 成功→失败→成功→失败：每次失败都保住当时最新成功
        版本的 manifest（等效覆盖并发交错下"失败恢复不得覆盖他人成功版本"）。"""
        src = _write(tmp_path, "a.png", _png((11, 11, 11)))
        ok1 = service.import_image_file(src)
        m1 = self._manifest_bytes(cfg, ok1.resource_id)

        import siftark.service.local_files as files

        def _boom(conn, capture_id, **kwargs):
            raise RuntimeError("synthetic failure for older capture")

        monkeypatch.setattr(files, "index_capture_vector", _boom)
        with pytest.raises(RuntimeError):
            service.import_image_file(src)
        assert self._manifest_bytes(cfg, ok1.resource_id) == m1  # 失败保住 m1

        monkeypatch.undo()  # 恢复真实登记，再次成功 → 新 manifest
        ok3 = service.import_image_file(src)
        m3 = self._manifest_bytes(cfg, ok3.resource_id)
        assert m3 != m1

        monkeypatch.setattr(files, "index_capture_vector", _boom)
        with pytest.raises(RuntimeError):
            service.import_image_file(src)
        assert self._manifest_bytes(cfg, ok3.resource_id) == m3  # 失败保住 m3
        # m3 描述的 capture 真实存在（catalog + 磁盘）
        manifest_now = json.loads(m3)
        conn = catalog_connect(cfg.catalog_path)
        try:
            exists_sql = "SELECT COUNT(*) FROM captures WHERE capture_id=?"
            n = conn.execute(exists_sql, (manifest_now["capture_id"],)).fetchone()[0]
            assert n == 1
        finally:
            conn.close()
        target = (
            cfg.library_root / "objects" / ok3.resource_id / manifest_now["artifacts"][0]["path"]
        )
        assert target.exists()

    def test_concurrent_same_resource_imports_stay_consistent(
        self, service, cfg, tmp_path
    ):
        """真实并发同图导入（双线程全成功）：终态 manifest 描述的 capture
        在 catalog 与磁盘上都存在；无悬空/半提交现场。"""
        import threading

        src = _write(tmp_path, "c.png", _png((12, 12, 12)))
        outcomes = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def _worker():
            try:
                barrier.wait(timeout=10)
                outcomes.append(service.import_image_file(src))
            except BaseException as exc:  # noqa: BLE001 — 收集后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert errors == []
        assert len(outcomes) == 2
        rid = {r.resource_id for r in outcomes}
        assert len(rid) == 1  # 内容身份同一资源
        resource_id = outcomes[0].resource_id
        manifest = json.loads(self._manifest_bytes(cfg, resource_id))
        conn = catalog_connect(cfg.catalog_path)
        try:
            caps_sql = "SELECT capture_id FROM captures WHERE resource_id=?"
            capture_ids = {
                r["capture_id"]
                for r in conn.execute(caps_sql, (resource_id,)).fetchall()
            }
        finally:
            conn.close()
        # manifest 描述的 capture 必在 catalog 中且文件在盘上（成功-成功交错
        # 下 manifest 或非"最新"，但必须指向真实存在的 capture，绝无悬空）
        assert manifest["capture_id"] in capture_ids
        target = (
            cfg.library_root / "objects" / resource_id / manifest["artifacts"][0]["path"]
        )
        assert target.exists()
        for cid in capture_ids:
            assert (cfg.library_root / "objects" / resource_id / "captures" / cid).is_dir()


class TestR3ManifestOrderAndRecovery:
    """R14-T01r3 R2-02：发布顺序收敛 + 发布失败后的本地恢复与准确状态。

    受控交错（较旧导入在 catalog 提交后、发布前停顿；较新同图导入先成功）
    下资源 manifest 必须收敛于最新 capture；发布失败保留已登记资产，重开/
    读侧/显式 retry 均可从已保存资产本地补发布，状态与动作如实呈现。
    """

    def test_older_delayed_publish_never_overwrites_newer(
        self, service, cfg, tmp_path
    ):
        """受控交错：旧者发布不覆盖新成功版本（CaptureWriter 最新契约）。"""
        import threading

        from siftark.objects.writer import CaptureWriter

        src = _write(tmp_path, "o.png", _png((13, 13, 13)))
        ready, release = threading.Event(), threading.Event()
        results: dict[str, str] = {}
        errors: dict[str, str] = {}
        original_publish = CaptureWriter.write_manifest

        def intercepted(writer, manifest):
            if threading.current_thread().name == "older-import":
                ready.set()
                if not release.wait(5):
                    raise RuntimeError("probe timed out")
            return original_publish(writer, manifest)

        def older():
            try:
                results["older"] = service.import_image_file(
                    src, source_url="https://example.com/older", note="older"
                ).state
            except BaseException as exc:  # noqa: BLE001
                errors["older"] = type(exc).__name__

        from unittest.mock import patch

        with patch.object(CaptureWriter, "write_manifest", intercepted):
            worker = threading.Thread(target=older, name="older-import")
            worker.start()
            try:
                assert ready.wait(5)
                newer = service.import_image_file(
                    src, source_url="https://example.com/newer", note="newer"
                )
                results["newer"] = newer.state
            finally:
                release.set()
                worker.join(5)
        assert errors == {}
        assert results == {"older": "completed", "newer": "completed"}
        manifest = json.loads(
            (cfg.library_root / "objects" / newer.resource_id / "manifest.json")
            .read_text("utf-8")
        )
        conn = catalog_connect(cfg.catalog_path)
        try:
            latest_row = conn.execute(
                "SELECT capture_id, submitted_url FROM captures WHERE resource_id=? "
                "ORDER BY captured_at DESC, capture_id DESC LIMIT 1",
                (newer.resource_id,),
            ).fetchone()
        finally:
            conn.close()
        assert manifest["capture_id"] == latest_row["capture_id"]
        assert manifest["submitted_url"] == "https://example.com/newer"
        # 两个 capture 的原件都在盘上（旧 capture 不覆盖、不清理）
        cap_sql = "SELECT capture_id FROM captures WHERE resource_id=?"
        conn = catalog_connect(cfg.catalog_path)
        try:
            capture_ids = [
                r["capture_id"]
                for r in conn.execute(cap_sql, (newer.resource_id,)).fetchall()
            ]
        finally:
            conn.close()
        assert len(capture_ids) == 2
        for cid in capture_ids:
            assert (cfg.library_root / "objects" / newer.resource_id / "captures" / cid).is_dir()

    def test_publish_failure_recoverable_locally_with_accurate_state(
        self, service, cfg, tmp_path, monkeypatch
    ):
        """发布失败：资产保留 → 读侧/重开本地补发布 → 状态 ready、
        动作 read（不再 refetch）；显式 retry 幂等；原件字节不变。"""
        from siftark.application.experience import resource_experience
        from siftark.objects.writer import CaptureWriter

        src = _write(tmp_path, "p.png", _png((14, 14, 14)))
        first = service.import_image_file(src)
        manifest_path = (
            cfg.library_root / "objects" / first.resource_id / "manifest.json"
        )
        conn = catalog_connect(cfg.catalog_path)
        try:
            first_cid = conn.execute("SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at ASC, capture_id ASC LIMIT 1", (first.resource_id,)).fetchone()["capture_id"]  # noqa: E501
        finally:
            conn.close()
        old_files = sorted(
            p.read_bytes()
            for p in (cfg.library_root / "objects" / first.resource_id).rglob("*.png")
        )

        def _fail_publish(writer, manifest):
            raise OSError("synthetic publication failure")

        monkeypatch.setattr(CaptureWriter, "write_manifest", _fail_publish)
        with pytest.raises(ImportFileError, match="copy_failed"):
            service.import_image_file(src)
        monkeypatch.undo()

        # 发布失败现场：新 capture 已登记、其获取 job 停 retryable_failure；
        # 资源 manifest 停留旧版本（仍描述首 capture——重复导入场景，无悬空）
        conn = catalog_connect(cfg.catalog_path)
        try:
            n_caps = conn.execute("SELECT COUNT(*) FROM captures WHERE resource_id=?", (first.resource_id,)).fetchone()[0]  # noqa: E501
            assert n_caps == 2
            latest_cid = conn.execute("SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1", (first.resource_id,)).fetchone()["capture_id"]  # noqa: E501
            job_state = conn.execute("SELECT state FROM jobs WHERE kind='capture' AND capture_id=?", (latest_cid,)).fetchone()["state"]  # noqa: E501
            assert job_state == "retryable_failure"
        finally:
            conn.close()
        stale = json.loads(manifest_path.read_text("utf-8"))
        assert stale["capture_id"] == first_cid

        # 读侧懒恢复：experience 即时补发布并呈现准确状态/动作
        conn = catalog_connect(cfg.catalog_path)
        try:
            state = resource_experience(conn, service, first.resource_id)
        finally:
            conn.close()
        assert state["readable"] is True
        assert state["status"] == "ready"
        assert state["action"] == "read"
        assert json.loads(manifest_path.read_text("utf-8"))["capture_id"] == latest_cid

        # 显式 retry（不再走远程抓取）：已一致 → noop
        retry = service.retry_resource(first.resource_id)
        assert retry.ok and retry.action_status.value == "noop"

        # 重开（新实例）：启动遍历幂等，manifest 描述最新 capture
        ClipService(cfg)
        manifest = json.loads(manifest_path.read_text("utf-8"))
        conn = catalog_connect(cfg.catalog_path)
        try:
            latest_sql = "SELECT capture_id FROM captures WHERE resource_id=? ORDER BY captured_at DESC, capture_id DESC LIMIT 1"  # noqa: E501
            latest = conn.execute(latest_sql, (first.resource_id,)).fetchone()
            job_sql = "SELECT state FROM jobs WHERE kind='capture' ORDER BY created_at DESC"
            job_state = conn.execute(job_sql).fetchone()["state"]
        finally:
            conn.close()
        assert manifest["capture_id"] == latest["capture_id"]
        assert job_state == "completed"
        # 旧 capture/原图字节不变（恢复不重取、不覆盖；重复导入新增一份同字节文件）
        now_files = sorted(
            p.read_bytes()
            for p in (cfg.library_root / "objects" / first.resource_id).rglob("*.png")
        )
        assert len(now_files) == len(old_files) + 1
        assert set(now_files) == set(old_files)

    def test_retry_publishes_locally_without_experience(self, service, cfg, tmp_path, monkeypatch):
        """发布失败后不经读侧，显式 retry 直接本地补发布（不远程抓取）。"""
        from siftark.objects.writer import CaptureWriter

        src = _write(tmp_path, "r3.png", _png((15, 15, 15)))
        result = service.import_image_file(src)

        def _fail_publish(writer, manifest):
            raise OSError("synthetic publication failure")

        monkeypatch.setattr(CaptureWriter, "write_manifest", _fail_publish)
        with pytest.raises(ImportFileError, match="copy_failed"):
            service.import_image_file(src)
        monkeypatch.undo()

        retry = service.retry_resource(result.resource_id)
        assert retry.ok and retry.action_status.value == "accepted"
        assert "本地补发布" in retry.message
        manifest_path = (
            cfg.library_root / "objects" / result.resource_id / "manifest.json"
        )
        assert manifest_path.exists()
        manifest = json.loads(manifest_path.read_text("utf-8"))
        assert manifest["capture_id"] == retry.capture_id
        conn = catalog_connect(cfg.catalog_path)
        try:
            state_sql = "SELECT state FROM jobs WHERE kind='capture' ORDER BY created_at DESC"
            assert conn.execute(state_sql).fetchone()["state"] == "completed"
        finally:
            conn.close()
