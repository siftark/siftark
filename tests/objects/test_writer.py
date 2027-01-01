"""writer 单测：原子写、空内容拒绝、哈希、路径安全、resource 级 manifest
双向一致、覆盖语义、finish 终检。

全部离线，tmp_path 假库根。manifest.json 在 resource 级
（objects/<rid>/manifest.json，§3.1）；artifacts[].path 相对 resource 目录
（captures/<cid>/... 形态）。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import FrozenInstanceError

import pytest

from siftark.objects.layout import UnsafePathError
from siftark.objects.manifest import ManifestInvalid
from siftark.objects.writer import (
    ArtifactExistsError,
    CaptureIntegrityError,
    CaptureWriter,
    EmptyArtifactError,
    ManifestMismatchError,
    OrphanFileError,
    atomic_write_bytes,
)

RID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CID2 = "01ARZ3NDEKTSV4RRFFQ69G5FAY"  # 同 resource 的第二个 capture（覆盖语义测试用）


@pytest.fixture
def writer(library_root):
    return CaptureWriter(library_root, RID, CID)


class TestAtomicWriteBytes:
    def test_write_then_no_tmp_residue(self, tmp_path):
        target = tmp_path / "nested" / "dir" / "file.txt"
        atomic_write_bytes(target, b"payload")
        assert target.read_bytes() == b"payload"
        assert [p.name for p in target.parent.iterdir()] == ["file.txt"]

    def test_overwrite_replaces_content_atomically(self, tmp_path):
        target = tmp_path / "file.txt"
        atomic_write_bytes(target, b"old")
        atomic_write_bytes(target, b"new")
        assert target.read_bytes() == b"new"
        assert [p.name for p in tmp_path.iterdir()] == ["file.txt"]

    def test_failure_cleans_tmp_and_leaves_no_target(self, monkeypatch, tmp_path):
        def boom(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr(os, "replace", boom)
        target = tmp_path / "objects" / RID / "captures" / CID / "f.txt"
        with pytest.raises(OSError):
            atomic_write_bytes(target, b"data")
        assert not target.exists()
        assert [p for p in target.parent.iterdir() if p.name.startswith(".tmp-")] == []


class TestWriteArtifact:
    def test_hash_and_bytes_match_content(self, writer):
        text = "中文内容 mixed 123"
        rec = writer.write_artifact("source_text", "source-text.md", text, mime="text/markdown")
        payload = text.encode("utf-8")
        assert rec.sha256 == hashlib.sha256(payload).hexdigest()
        assert rec.bytes == len(payload)
        assert (writer.capture_dir / "source-text.md").read_bytes() == payload
        assert rec.kind == "source_text"
        # path 相对 resource 目录（§3.1 修复后）
        assert rec.path == f"captures/{CID}/source-text.md"
        assert rec.mime == "text/markdown"

    def test_bytes_input(self, writer):
        data = b"\x00\x01binary\xff"
        rec = writer.write_artifact("source_html", "source.html", data)
        assert rec.sha256 == hashlib.sha256(data).hexdigest()
        assert (writer.capture_dir / "source.html").read_bytes() == data
        assert rec.mime is None

    @pytest.mark.parametrize("data", [b"", "", bytearray()])
    def test_empty_content_rejected(self, writer, data):
        with pytest.raises(EmptyArtifactError):
            writer.write_artifact("source_html", "source.html", data)
        assert not (writer.capture_dir / "source.html").exists()
        assert not writer.capture_dir.exists()  # 连目录都不建（禁占位空文件）

    def test_record_is_frozen(self, writer):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        with pytest.raises(FrozenInstanceError):
            rec.kind = "other"

    def test_subdir_paths(self, writer):
        rec = writer.write_artifact("frame", "0001.jpg", b"jpegdata", subdir="assets")
        assert rec.path == f"captures/{CID}/assets/0001.jpg"
        assert (writer.capture_dir / "assets" / "0001.jpg").is_file()

    def test_dirs_created_only_when_files_written(self, writer):
        assert not writer.capture_dir.exists()  # 构造 writer 不建目录
        writer.write_artifact("screenshot", "shot.png", b"png", subdir="screenshots")
        assert (writer.capture_dir / "screenshots").is_dir()
        assert not (writer.capture_dir / "assets").exists()

    @pytest.mark.parametrize("filename", ["../evil", "a/b", "/abs/x", "", "..", "a\\b"])
    def test_unsafe_filenames_rejected(self, writer, filename):
        with pytest.raises(UnsafePathError):
            writer.write_artifact("source_html", filename, b"data")

    def test_unsafe_subdir_rejected(self, writer):
        with pytest.raises(UnsafePathError):
            writer.write_artifact("frame", "0001.jpg", b"x", subdir="evil")

    def test_constructor_rejects_unsafe_ids(self, library_root):
        for rid, cid in [("../r", CID), (RID, "../c"), ("", CID), ("标题", CID)]:
            with pytest.raises(UnsafePathError):
                CaptureWriter(library_root, rid, cid)

    def test_symlinked_capture_dir_rejected(self, library_root, writer):
        pkg = library_root / "objects" / RID / "captures"
        pkg.mkdir(parents=True)
        outside = library_root / "outside"
        outside.mkdir()
        os.symlink(outside, pkg / CID)
        with pytest.raises(UnsafePathError):
            writer.write_artifact("source_html", "source.html", b"data")

    def test_symlinked_filename_rejected(self, library_root, writer):
        writer.capture_dir.mkdir(parents=True)
        outside = library_root / "outside.bin"
        outside.write_bytes(b"x")
        os.symlink(outside, writer.capture_dir / "source.html")
        with pytest.raises(UnsafePathError):
            writer.write_artifact("source_html", "source.html", b"data")

    def test_duplicate_write_rejected_and_original_kept(self, writer):
        writer.write_artifact("source_html", "source.html", b"first")
        with pytest.raises(ArtifactExistsError):
            writer.write_artifact("source_html", "source.html", b"second")
        assert (writer.capture_dir / "source.html").read_bytes() == b"first"

    def test_bad_kind_and_data_type(self, writer):
        with pytest.raises(ValueError):
            writer.write_artifact("", "a.txt", b"x")
        with pytest.raises(ValueError):
            writer.write_artifact(1, "a.txt", b"x")
        with pytest.raises(TypeError):
            writer.write_artifact("note", "a.txt", 123)
        with pytest.raises(TypeError):
            writer.write_artifact("note", "a.txt", b"x", mime=7)


class TestWriteManifest:
    def test_happy_path(self, writer, build_manifest):
        r1 = writer.write_artifact("source_text", "source-text.md", "# 标题\n\n正文。")
        r2 = writer.write_artifact(
            "frame", "0001.jpg", b"jpegdata", mime="image/jpeg", subdir="assets"
        )
        path = writer.write_manifest(build_manifest(artifacts=[r1, r2]))
        assert path == writer.resource_dir / "manifest.json"  # resource 级（§3.1）
        assert not (writer.capture_dir / "manifest.json").exists()
        assert path.is_file()
        data = json.loads(path.read_text(encoding="utf-8"))
        assert [a["path"] for a in data["artifacts"]] == [
            f"captures/{CID}/source-text.md",
            f"captures/{CID}/assets/0001.jpg",
        ]
        assert data["artifacts"][1]["sha256"] == r2.sha256
        assert [p.name for p in writer.resource_dir.iterdir() if p.name.startswith(".tmp-")] == []

    def test_metadata_only_manifest(self, writer, build_manifest):
        path = writer.write_manifest(build_manifest())
        assert path.is_file()
        # metadata_only：无 artifact → capture 目录不建，resource 级只有 manifest.json
        assert [p.name for p in writer.resource_dir.iterdir()] == ["manifest.json"]
        assert not writer.capture_dir.exists()

    def test_invalid_manifest_not_written(self, writer, build_manifest):
        with pytest.raises(ManifestInvalid):
            writer.write_manifest(build_manifest(content_type="podcast"))
        assert not writer.manifest_path.exists()

    def test_forbidden_content_not_written(self, writer, build_manifest):
        manifest = build_manifest()
        manifest["provenance"] = {
            "adapter": "x",
            "adapter_revision": None,
            "method": "SESSDATA=leaked",
        }
        with pytest.raises(ManifestInvalid):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    def test_identity_mismatch_rejected(self, writer, build_manifest):
        manifest = build_manifest()
        manifest["capture_id"] = "01ARZ3NDEKTSV4RRFFQ69G5FAY"  # 合法 ULID，但不是本 capture
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    def test_declared_but_missing_on_disk_rejected(self, writer, build_manifest):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        ghost = {
            "kind": "source_html",
            "path": f"captures/{CID}/source.html",
            "mime": "text/html",
            "bytes": 5,
            "sha256": "a" * 64,
            "model_revision": None,
            "prompt_version": None,
        }
        manifest = build_manifest(artifacts=[rec])
        manifest["artifacts"] = manifest["artifacts"] + [ghost]
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    @pytest.mark.parametrize(
        "outside_path",
        [
            "source.html",  # 裸路径：无 captures/<cid>/ 前缀
            f"captures/{CID2}/source.html",  # 指向同 resource 的另一个 capture
            "captures/evil/../source.html",  # schema 层就会拒（.. 段），此处兜底
        ],
    )
    def test_declared_path_outside_current_capture_rejected(
        self, writer, build_manifest, outside_path
    ):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        if outside_path.startswith(f"captures/{CID2}/"):
            # 让目标真实存在且哈希可伪造——仍然必须拒（manifest 只描述本 capture）
            other = writer.resource_dir / "captures" / CID2
            other.mkdir(parents=True)
            (other / "source.html").write_bytes(b"x")
        entry = {
            "kind": "source_html",
            "path": outside_path,
            "mime": "text/html",
            "bytes": 1,
            "sha256": hashlib.sha256(b"x").hexdigest(),
            "model_revision": None,
            "prompt_version": None,
        }
        manifest = build_manifest(artifacts=[rec])
        manifest["artifacts"] = manifest["artifacts"] + [entry]
        with pytest.raises((ManifestMismatchError, ManifestInvalid)):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    def test_written_but_undeclared_rejected(self, writer, build_manifest, to_manifest_entry):
        r1 = writer.write_artifact("source_text", "source-text.md", "正文")
        r2 = writer.write_artifact("source_html", "source.html", "<p>hi</p>")
        manifest = build_manifest(artifacts=[r1])  # 漏掉 r2
        assert to_manifest_entry(r2)["path"] == f"captures/{CID}/source.html"
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    def test_sha_mismatch_rejected(self, writer, build_manifest, to_manifest_entry):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        entry = dict(to_manifest_entry(rec), sha256="b" * 64)
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(build_manifest(artifacts=[rec]) | {"artifacts": [entry]})
        assert not writer.manifest_path.exists()

    def test_bytes_mismatch_rejected(self, writer, build_manifest, to_manifest_entry):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        entry = dict(to_manifest_entry(rec), bytes=rec.bytes + 1)
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(build_manifest(artifacts=[rec]) | {"artifacts": [entry]})
        assert not writer.manifest_path.exists()

    def test_duplicate_declared_path_rejected(self, writer, build_manifest, to_manifest_entry):
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        entry = to_manifest_entry(rec)
        manifest = build_manifest(artifacts=[rec])
        manifest["artifacts"] = [entry, dict(entry)]
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(manifest)
        assert not writer.manifest_path.exists()

    def test_manifest_reuses_digest_when_stat_matches_and_rehashes_on_change(
        self, writer, build_manifest, monkeypatch
    ):
        import siftark.objects.writer as writer_mod

        hash_calls: list[str] = []
        orig_hash = writer_mod.sha256_and_size

        def spy_hash(path):
            hash_calls.append(str(path))
            return orig_hash(path)

        monkeypatch.setattr(writer_mod, "sha256_and_size", spy_hash)
        rec = writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=[rec]))
        assert hash_calls == []  # stat matched recorded write_artifact metadata

        # Mutate the file on disk (different size/mtime/inode): must re-hash and fail mismatch.
        target = writer.capture_dir / "source-text.md"
        atomic_write_bytes(target, b"tampered-content")
        with pytest.raises(ManifestMismatchError):
            writer.write_manifest(build_manifest(artifacts=[rec]))
        assert len(hash_calls) == 1


class TestResourceLevelManifest:
    """resource 级 manifest 语义：始终描述最新 capture，旧 capture 文件不受影响。"""

    def _complete_capture(self, library_root, build_manifest, cid, body):
        writer = CaptureWriter(library_root, RID, cid)
        rec = writer.write_artifact("source_text", "source-text.md", body)
        path = writer.write_manifest(build_manifest(artifacts=[rec], capture_id=cid))
        result = writer.finish()
        return writer, rec, path, result

    def test_new_capture_overwrites_resource_manifest(self, library_root, build_manifest):
        writer1, rec1, path1, result1 = self._complete_capture(
            library_root, build_manifest, CID, "旧正文"
        )
        assert result1.manifest_path == library_root / "objects" / RID / "manifest.json"
        assert json.loads(path1.read_text(encoding="utf-8"))["capture_id"] == CID

        writer2, rec2, path2, _ = self._complete_capture(
            library_root, build_manifest, CID2, "新正文"
        )
        assert path2 == path1  # 同一份 resource 级 manifest.json，直接覆盖
        data = json.loads(path2.read_text(encoding="utf-8"))
        assert data["capture_id"] == CID2  # 现在描述最新 capture
        assert [a["path"] for a in data["artifacts"]] == [rec2.path]
        assert "旧正文" not in path2.read_text(encoding="utf-8")

        # capture 级产物永不覆盖：两个 capture 目录各自完整保留
        assert (writer1.capture_dir / "source-text.md").read_bytes() == "旧正文".encode()
        assert (writer2.capture_dir / "source-text.md").read_bytes() == "新正文".encode()

    def test_old_capture_files_not_flagged_by_new_capture(self, library_root, build_manifest):
        """「存在但未进 manifest」检查范围 = 当前 capture 目录；旧 capture 不算违规。"""
        self._complete_capture(library_root, build_manifest, CID, "旧正文")
        # 新 capture 只写一个文件；旧 capture 目录里还有一个「未进新 manifest」的文件
        writer2, _, path2, result2 = self._complete_capture(
            library_root, build_manifest, CID2, "新正文"
        )
        assert path2.is_file()
        assert [r.path for r in result2.artifacts] == [f"captures/{CID2}/source-text.md"]
        # resource 树：manifest.json + 两个 capture 目录
        resource = library_root / "objects" / RID
        assert sorted(p.name for p in resource.iterdir()) == ["captures", "manifest.json"]
        assert sorted(p.name for p in (resource / "captures").iterdir()) == sorted([CID, CID2])


class TestFinish:
    def test_full_flow_green(self, writer, build_manifest):
        r1 = writer.write_artifact("source_text", "source-text.md", "# 标题", mime="text/markdown")
        r2 = writer.write_artifact("frame", "0001.jpg", b"jpeg", mime="image/jpeg", subdir="assets")
        manifest_path = writer.write_manifest(build_manifest(artifacts=[r1, r2]))
        result = writer.finish()
        assert result.capture_dir == writer.capture_dir
        assert result.manifest_path == manifest_path == writer.resource_dir / "manifest.json"
        assert manifest_path.is_file()
        assert [r.path for r in result.artifacts] == [
            f"captures/{CID}/source-text.md",
            f"captures/{CID}/assets/0001.jpg",
        ]
        # capture 目录内只有声明文件（manifest.json 在 resource 级，不在 capture 内）
        names = sorted(
            p.relative_to(writer.capture_dir).as_posix() for p in writer.capture_dir.rglob("*")
        )
        assert names == ["assets", "assets/0001.jpg", "source-text.md"]

    def test_resource_tree_matches_section_3_1(self, library_root, writer, build_manifest):
        """§3.1 树形断言：objects/<rid>/ 下 manifest.json 与 captures/<cid>/ 并存。"""
        recs = [
            writer.write_artifact("source_text", "source-text.md", "# 标题"),
            writer.write_artifact("frame", "0001.jpg", b"jpeg", subdir="assets"),
        ]
        writer.write_manifest(build_manifest(artifacts=recs))
        writer.finish()
        resource = library_root / "objects" / RID
        assert (resource / "manifest.json").is_file()
        assert (resource / "captures" / CID).is_dir()
        assert sorted(p.name for p in resource.iterdir()) == ["captures", "manifest.json"]

    def test_finish_without_manifest_rejected(self, writer):
        writer.write_artifact("source_text", "source-text.md", "正文")
        with pytest.raises(CaptureIntegrityError):
            writer.finish()

    def test_orphan_tmp_file_rejected(self, writer, build_manifest):
        writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=writer.artifacts))
        # 模拟中断残留：手动造一个 .tmp-<name>-<ulid> 形态的孤儿
        orphan = writer.capture_dir / ".tmp-source.html-01ARZ3NDEKTSV4RRFFQ69"
        orphan.write_bytes(b"partial")
        with pytest.raises(OrphanFileError):
            writer.finish()

    def test_orphan_stray_file_rejected(self, writer, build_manifest):
        writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=writer.artifacts))
        (writer.capture_dir / "extra.txt").write_text("stray")
        with pytest.raises(OrphanFileError):
            writer.finish()

    def test_orphan_stray_directory_rejected(self, writer, build_manifest):
        writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=writer.artifacts))
        evil = writer.capture_dir / "evil"
        evil.mkdir()
        (evil / "f.txt").write_text("x")
        with pytest.raises(OrphanFileError):
            writer.finish()

    def test_empty_whitelisted_subdir_tolerated(self, writer, build_manifest):
        writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=writer.artifacts))
        (writer.capture_dir / "assets").mkdir()  # 空的 assets/ 容忍（白名单子目录）
        result = writer.finish()
        assert len(result.artifacts) == 1

    def test_declared_file_deleted_before_finish_rejected(self, writer, build_manifest):
        writer.write_artifact("source_text", "source-text.md", "正文")
        writer.write_manifest(build_manifest(artifacts=writer.artifacts))
        (writer.capture_dir / "source-text.md").unlink()
        with pytest.raises(CaptureIntegrityError):
            writer.finish()

    def test_writer_records_match_disk_after_finish(self, writer, build_manifest):
        recs = [
            writer.write_artifact("source_text", "source-text.md", "正文一"),
            writer.write_artifact("transcript_raw", "transcript.raw.json", '{"lines": []}'),
        ]
        writer.write_manifest(build_manifest(artifacts=recs))
        result = writer.finish()
        for rec in result.artifacts:
            data = (writer.resource_dir / rec.path).read_bytes()  # path 相对 resource 目录
            assert rec.bytes == len(data)
            assert rec.sha256 == hashlib.sha256(data).hexdigest()
