"""manifest schema 校验、时间校验与禁式扫描单测（离线）。"""

from __future__ import annotations

import copy

import pytest

from siftark.objects.manifest import (
    ManifestInvalid,
    check_forbidden_patterns,
    is_safe_artifact_relpath,
    validate_manifest,
)
from siftark.objects.writer import ArtifactRecord

ALL_TOP_FIELDS = [
    "schema_version",
    "resource_id",
    "capture_id",
    "submitted_url",
    "resolved_page_url",
    "canonical_identity",
    "content_type",
    "access_state",
    "captured_at",
    "published_at",
    "provenance",
    "coverage",
    "permissions",
    "artifacts",
    "relations",
]

CAPTURE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"

#: §3.1 修复后的规范形态：path 相对 resource 目录（captures/<cid>/...）
SAMPLE_ARTIFACT = ArtifactRecord(
    kind="transcript_raw",
    path=f"captures/{CAPTURE_ID}/transcript.raw.json",
    mime="application/json",
    bytes=120,
    sha256="a" * 64,  # 合法小写 hex；schema 只查形态，真实哈希由 writer 双向核对
)


def sample_manifest(build_manifest):
    """§3.2 原文样例的合法实例（占位值换成可过校验的真值）。"""
    return build_manifest(artifacts=[SAMPLE_ARTIFACT])


class TestSchemaHappyPath:
    def test_section_3_2_sample_valid(self, build_manifest):
        validate_manifest(sample_manifest(build_manifest))

    def test_metadata_only_manifest_valid(self, build_manifest):
        """artifacts 为空（metadata_only 资料包）合法。"""
        validate_manifest(build_manifest())

    def test_published_at_with_tz_valid(self, build_manifest):
        validate_manifest(build_manifest(published_at="2026-09-30T08:00:00Z"))

    def test_artifact_in_assets_subdir_valid(self, build_manifest):
        rec = ArtifactRecord(
            kind="frame",
            path=f"captures/{CAPTURE_ID}/assets/0001.jpg",
            mime="image/jpeg",
            bytes=99,
            sha256="b" * 64,
        )
        validate_manifest(build_manifest(artifacts=[rec]))

    def test_coverage_full_text_valid(self, build_manifest):
        """P1-T7 枚举扩充：文章全文归档 coverage.mode="full_text" 合法。"""
        manifest = build_manifest()
        manifest["coverage"] = dict(manifest["coverage"], mode="full_text")
        validate_manifest(manifest)


class TestSchemaRejections:
    @pytest.mark.parametrize("missing", ALL_TOP_FIELDS)
    def test_missing_field_rejected(self, build_manifest, missing):
        manifest = sample_manifest(build_manifest)
        del manifest[missing]
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_unknown_top_level_field_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["extra"] = 1
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize(
        "section,key",
        [
            ("canonical_identity", "title"),  # 外部标题不是 canonical 字段
            ("provenance", "cookies"),
            ("coverage", "note"),
            ("permissions", "asr_deep"),
        ],
    )
    def test_unknown_nested_field_rejected(self, build_manifest, section, key):
        manifest = sample_manifest(build_manifest)
        manifest[section] = dict(manifest[section], **{key: 1})
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_unknown_field_in_artifact_item_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["artifacts"][0]["extra"] = 1
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_unknown_field_in_relation_item_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["relations"][0]["why"] = "x"
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize("bad", ["podcast", " VIDEO", 1, None, "article;video"])
    def test_bad_content_type_rejected(self, build_manifest, bad):
        with pytest.raises(ManifestInvalid):
            validate_manifest(sample_manifest(build_manifest) | {"content_type": bad})

    @pytest.mark.parametrize("bad", ["paid", "private", "public ", 0])
    def test_bad_access_state_rejected(self, build_manifest, bad):
        with pytest.raises(ManifestInvalid):
            validate_manifest(sample_manifest(build_manifest) | {"access_state": bad})

    @pytest.mark.parametrize(
        "bad", ["full", "subtitle", "deep_read", "metadata-only", None, ""]
    )
    def test_bad_coverage_mode_rejected(self, build_manifest, bad):
        manifest = sample_manifest(build_manifest)
        manifest["coverage"] = dict(manifest["coverage"], mode=bad)
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize("bad", ["child_of", "embedded", "PART_OF"])
    def test_bad_relation_type_rejected(self, build_manifest, bad):
        manifest = sample_manifest(build_manifest)
        manifest["relations"] = [{"type": bad, "target": "01ARZ3NDEKTSV4RRFFQ69G5FAX"}]
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_bad_relation_target_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["relations"] = [{"type": "repost", "target": "not-a-ulid"}]
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_lowercase_resource_id_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["resource_id"] = manifest["resource_id"].lower()
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize("bad", [2, 0, "1", None])
    def test_bad_schema_version_rejected(self, build_manifest, bad):
        # 注：1.0 不在 bad 列表——JSON Schema 2020-12 把零小数位的浮点视为
        # integer 且 const 1 数值相等，属规范内合法（本实现随规范）。
        with pytest.raises(ManifestInvalid):
            validate_manifest(sample_manifest(build_manifest) | {"schema_version": bad})

    @pytest.mark.parametrize("bad", ["zz", "A" * 64, "z" * 64, "a" * 63, 123, None])
    def test_bad_sha256_rejected(self, build_manifest, bad):
        manifest = sample_manifest(build_manifest)
        manifest["artifacts"][0]["sha256"] = bad
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize("bad", ["12", -1, 1.5, None])
    def test_bad_bytes_rejected(self, build_manifest, bad):
        manifest = sample_manifest(build_manifest)
        manifest["artifacts"][0]["bytes"] = bad
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    def test_artifacts_not_a_list_rejected(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        manifest["artifacts"] = {"path": "x"}
        with pytest.raises(ManifestInvalid):
            validate_manifest(manifest)

    @pytest.mark.parametrize("obj", [[1, 2], "manifest", 7, None])
    def test_non_object_manifest_rejected(self, obj):
        with pytest.raises(ManifestInvalid):
            validate_manifest(obj)


class TestTimestampValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            "2026-10-04T12:34:56",  # 无时区
            "2026-10-04",  # 纯日期无时区
            "not-a-date",
            "昨天",
            "",
            12345,
        ],
    )
    def test_captured_at_without_tz_or_invalid_rejected(self, build_manifest, bad):
        with pytest.raises(ManifestInvalid):
            validate_manifest(sample_manifest(build_manifest) | {"captured_at": bad})

    def test_published_at_invalid_string_rejected(self, build_manifest):
        with pytest.raises(ManifestInvalid):
            validate_manifest(sample_manifest(build_manifest) | {"published_at": "yesterday"})

    def test_z_suffix_and_offset_both_valid(self, build_manifest):
        validate_manifest(sample_manifest(build_manifest) | {"captured_at": "2026-10-04T04:56:07Z"})


class TestArtifactRelPath:
    @pytest.mark.parametrize(
        "bad", ["../evil", "/etc/passwd", "a/./b", "assets//x", "assets/", "a\\b", ""]
    )
    def test_unsafe_paths_rejected_by_validate(self, build_manifest, bad):
        rec = ArtifactRecord(
            kind="source_html", path=bad, mime="text/html", bytes=10, sha256="c" * 64
        )
        with pytest.raises(ManifestInvalid):
            validate_manifest(build_manifest(artifacts=[rec]))

    @pytest.mark.parametrize(
        "value,expected",
        [
            (f"captures/{CAPTURE_ID}/source.html", True),  # 规范形态：相对 resource 目录
            (f"captures/{CAPTURE_ID}/assets/img.png", True),
            ("screenshots/deep/frame-0001.png", True),  # 形态合法即可（前缀约束由 writer 把关）
            ("../evil", False),
            (f"captures/{CAPTURE_ID}/../evil", False),  # 穿越出 resource 目录
            ("/abs/x", False),
            ("a/../b", False),
            ("./a", False),
            ("a//b", False),
            ("a/", False),
            ("", False),
            ("a\\b", False),
            (None, False),
            (123, False),
        ],
    )
    def test_is_safe_artifact_relpath(self, value, expected):
        assert is_safe_artifact_relpath(value) is expected


class TestForbiddenPatterns:
    @pytest.mark.parametrize(
        "evil",
        [
            {"cookie": "x"},
            {"Set-Cookie": "y"},
            {"nested": {"Authorization": "Bearer z"}},
            {"api_key": "k"},
            {"items": [{"SESSDATA": "v"}]},
            {"data": {"pass_ticket": "t"}},
            {"monkey": 1},  # 含 "key" 子串：宁严勿松的已知误杀
        ],
    )
    def test_forbidden_keys_rejected(self, evil):
        with pytest.raises(ManifestInvalid):
            check_forbidden_patterns(evil)

    @pytest.mark.parametrize(
        "text",
        [
            "SESSDATA=abcd1234",
            "https://mp.weixin.qq.com/s?__biz=MzA1&chksm=xyz",
            "https://x.example/v?pass_ticket=pt",
            "https://x.example/v?token=t0k3nV4lu3",
            "https://x.example/v?access_token=eyJhbGci",
            "authorization: Basic dXNlcjpwYXNz",
            "Bearer abcdefghijk",
            "Set-Cookie: sid=1",
            "password=hunter2",
            "AKIAIOSFODNN7EXAMPLE",
            "".join(("sk-proj-", "1234567890abcdefghijklmnop")),
            "".join(("ghp_", "1234567890abcdefghijklmnop")),
            "".join(("AIza", "SyD-EXAMPLEKEY12345678901234567890")),
            "".join(("xoxb-", "123456789012-", "1234567890123-", "abcdefghijklmnopqr")),
            "".join(("github_pat_", "11ABCDEFG0123456789_", "abcdefghijklmnop")),
            "".join(("hf_", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef")),
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature1234",
            "-----BEGIN RSA PRIVATE KEY-----",
            "ftp://alice:s3cr3tpass@example.com/path",
            "postgres://alice:s3cr3tpass@db.example.com/app",
            '{"apiKey": "mysecretvalue123456"}',
            "https://example.com/img?sig=deadbeef1234567890",
            "token%25253Dsecret123",
        ],
    )
    def test_forbidden_value_shapes_rejected(self, text):
        with pytest.raises(ManifestInvalid):
            check_forbidden_patterns({"provenance": {"method": text}})

    def test_validate_manifest_rejects_signed_url_end_to_end(self, build_manifest):
        with pytest.raises(ManifestInvalid):
            validate_manifest(
                build_manifest(submitted_url="https://mp.weixin.qq.com/s?__biz=MzA1&chksm=abc")
            )

    def test_valid_manifest_not_killed(self, build_manifest):
        """合法字段（provenance.adapter 正常值、TypeScript 类型标注等）不误杀。"""
        validate_manifest(sample_manifest(build_manifest))
        check_forbidden_patterns({"adapter": "bilibili", "method": "platform_subtitle"})
        check_forbidden_patterns({"provenance": {"method": "token: string"}})
        check_forbidden_patterns({"provenance": {"method": "password: foo"}})

    def test_forbidden_message_does_not_echo_value(self, build_manifest):
        manifest = build_manifest(submitted_url="https://x.example/v?token=TOPSECRET123")
        with pytest.raises(ManifestInvalid) as ei:
            validate_manifest(manifest)
        assert "TOPSECRET123" not in str(ei.value)

    def test_schema_error_message_does_not_echo_value(self, build_manifest):
        manifest = sample_manifest(build_manifest) | {"content_type": "SECRETENUM"}
        with pytest.raises(ManifestInvalid) as ei:
            validate_manifest(manifest)
        assert "SECRETENUM" not in str(ei.value)
        assert "$.content_type" in str(ei.value)


class TestDeepCopySafety:
    def test_validate_does_not_mutate_input(self, build_manifest):
        manifest = sample_manifest(build_manifest)
        snapshot = copy.deepcopy(manifest)
        validate_manifest(manifest)
        assert manifest == snapshot
