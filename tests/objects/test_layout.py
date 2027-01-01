"""layout 安全路径规则单测（离线，tmp_path 假库根）。"""

from __future__ import annotations

import os

import pytest

from siftark.jobs.ulid import new_ulid
from siftark.objects.layout import (
    SAFE_ID_RE,
    UnsafePathError,
    artifact_path,
    capture_dir,
    reject_symlinked_ancestors,
    resource_dir,
)

RID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"

BAD_IDS = [
    "",
    "01ARZ3NDEKTSV4RRFFQ69G5FA",  # 25 字符
    "01ARZ3NDEKTSV4RRFFQ69G5FAVX",  # 27 字符
    "../escape",
    "01ARZ3NDEKTSV4RRFFQ69G5FAV/../etc",
    "a/b",
    "a\\b",
    "01arz3ndektsv4rrffq69g5fav",  # 小写（ULID 规范大写）
    "01ARZ3NDEKTSV4RRFFQ69G5FAI",  # I 不在 Crockford 字母表
    "01ARZ3NDEKTSV4RRFFQ69G5FAL",  # L
    "01ARZ3NDEKTSV4RRFFQ69G5FAO",  # O
    "01ARZ3NDEKTSV4RRFFQ69G5FAU",  # U
    "资源标题不是ID",  # 外部标题不进路径
    " 01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "01ARZ3NDEKTSV4RRFFQ69G5FAV ",
]

BAD_FILENAMES = [
    "",
    ".",
    "..",
    "../x",
    "a/b",
    "/abs/x",
    "a\\b",
    "a b",
    "a\nb",
    ".hidden",  # 点前缀留给 .tmp- 临时文件命名空间
    "-lead",
    "x" * 200,
    None,
    42,
]


class TestResourceDir:
    def test_layout_path(self, tmp_path):
        # §3.1：manifest.json 在 resource 级（objects/<rid>/，与 captures/ 同级）
        assert resource_dir(tmp_path, RID) == tmp_path / "objects" / RID

    def test_does_not_create_directories(self, tmp_path):
        resource_dir(tmp_path, RID)
        assert not (tmp_path / "objects").exists()

    @pytest.mark.parametrize("bad", BAD_IDS)
    def test_rejects_unsafe_resource_id(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            resource_dir(tmp_path, bad)

    def test_capture_dir_sits_under_resource_dir(self, tmp_path):
        assert capture_dir(tmp_path, RID, CID) == resource_dir(tmp_path, RID) / "captures" / CID


class TestCaptureDir:
    def test_layout_path(self, tmp_path):
        assert capture_dir(tmp_path, RID, CID) == tmp_path / "objects" / RID / "captures" / CID

    def test_does_not_create_directories(self, tmp_path):
        capture_dir(tmp_path, RID, CID)
        assert not (tmp_path / "objects").exists()

    @pytest.mark.parametrize("bad", BAD_IDS)
    def test_rejects_unsafe_resource_id(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            capture_dir(tmp_path, bad, CID)

    @pytest.mark.parametrize("bad", BAD_IDS)
    def test_rejects_unsafe_capture_id(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            capture_dir(tmp_path, RID, bad)

    @pytest.mark.parametrize("bad", [123, None, b"01ARZ3NDEKTSV4RRFFQ69G5FAV"])
    def test_rejects_non_string_ids(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            capture_dir(tmp_path, bad, CID)
        with pytest.raises(UnsafePathError):
            capture_dir(tmp_path, RID, bad)

    def test_error_message_does_not_echo_value(self, tmp_path):
        with pytest.raises(UnsafePathError) as ei:
            capture_dir(tmp_path, "../恶意/标题", CID)
        assert "恶意" not in str(ei.value)


class TestSafeIdRegex:
    def test_matches_jobs_ulid_outputs(self):
        """与 siftark.jobs.ulid 的生成字母表严格一致（100 次采样）。"""
        for _ in range(100):
            assert SAFE_ID_RE.fullmatch(new_ulid()) is not None


class TestArtifactPath:
    def test_root_level_artifact(self, tmp_path):
        assert artifact_path(tmp_path, RID, CID, "source.html") == (
            tmp_path / "objects" / RID / "captures" / CID / "source.html"
        )

    @pytest.mark.parametrize("sub", ["assets", "screenshots"])
    def test_subdir_artifact(self, tmp_path, sub):
        assert artifact_path(tmp_path, RID, CID, "img.png", subdir=sub) == (
            tmp_path / "objects" / RID / "captures" / CID / sub / "img.png"
        )

    @pytest.mark.parametrize("bad", BAD_FILENAMES)
    def test_rejects_unsafe_filenames(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            artifact_path(tmp_path, RID, CID, bad)

    @pytest.mark.parametrize(
        "bad", ["evil", "assets/evil", "../assets", "ASSETS", "assets ", 1, None]
    )
    def test_rejects_subdir_outside_allowlist(self, tmp_path, bad):
        with pytest.raises(UnsafePathError):
            artifact_path(tmp_path, RID, CID, "img.png", subdir=bad)


class TestSymlinkRejection:
    def test_symlinked_capture_dir_rejected(self, tmp_path):
        pkg = tmp_path / "objects" / RID / "captures"
        pkg.mkdir(parents=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, pkg / CID)
        with pytest.raises(UnsafePathError):
            reject_symlinked_ancestors(tmp_path, pkg / CID / "source.html")

    def test_symlinked_intermediate_dir_rejected(self, tmp_path):
        objects_link_target = tmp_path / "elsewhere"
        objects_link_target.mkdir()
        os.symlink(objects_link_target, tmp_path / "objects")
        target = tmp_path / "objects" / RID / "captures" / CID / "source.html"
        with pytest.raises(UnsafePathError):
            reject_symlinked_ancestors(tmp_path, target)

    def test_clean_path_passes(self, tmp_path):
        target = tmp_path / "objects" / RID / "captures" / CID / "source.html"
        reject_symlinked_ancestors(tmp_path, target)  # 不抛即通过

    def test_symlinked_final_component_rejected(self, tmp_path):
        cap = tmp_path / "objects" / RID / "captures" / CID
        cap.mkdir(parents=True)
        outside_file = tmp_path / "outside.bin"
        outside_file.write_bytes(b"x")
        os.symlink(outside_file, cap / "source.html")
        with pytest.raises(UnsafePathError):
            reject_symlinked_ancestors(tmp_path, cap / "source.html")
