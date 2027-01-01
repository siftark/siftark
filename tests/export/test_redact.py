"""R03-T21：脱敏器（~ 路径占位 / 库根占位 / 凭证形状）+ 泄漏扫描测试锁。"""

from __future__ import annotations

from pathlib import Path

from siftark.export.redact import (
    find_leaks,
    redact_object,
    redact_string,
)

ROOT = "/fake/library/root"


class TestRedactString:
    def test_tilde_paths_placeholdered(self):
        out = redact_string("读 ~/.secrets/bilibili_sessdata 与 ~/Workspace/notes/x.md")
        assert "~/" not in out
        assert "<library_root>/..." in out

    def test_library_root_literal_placeholdered(self):
        out = redact_string(f"正文出现 {ROOT}/objects/res-1/captures/cap-1/summary.md", ROOT)
        assert ROOT not in out
        assert "<library_root>/..." in out

    def test_credential_shapes_redacted(self):
        samples = [
            "Authorization: Bearer AAAABBBBCCCCDDDD",
            "cookie: SESSDATA=xyz,123456",
            "https://x.com/api?token=abcdef1234567890abcdef",
            "__biz=MzA1&chksm=8822",
        ]
        for text in samples:
            out = redact_string(text)
            assert "<redacted>" in out, text

    def test_benign_text_untouched(self):
        text = "缓存一致性要在性能与正确性之间权衡。第 3 章 讲了 92% 命中率。"
        assert redact_string(text) == text

    def test_idempotent(self):
        text = "路径 ~/.secrets/x 与 token=abcdef123456"
        once = redact_string(text)
        assert redact_string(once) == once

    def test_plain_text_passthrough_types(self):
        assert redact_string("") == ""
        assert redact_object(7) == 7
        assert redact_object(None) is None


class TestFindLeaks:
    def test_clean_text_no_hits(self):
        assert find_leaks("普通正文，无敏感形状。", ROOT) == []

    def test_tilde_path_detected(self):
        assert any("tilde-path" in h for h in find_leaks("伪 ~/.secrets/x 路径", ROOT))

    def test_library_root_detected(self):
        assert any("library-root" in h for h in find_leaks(f"{ROOT}/objects/x", ROOT))

    def test_credential_detected_without_value_echo(self):
        hits = find_leaks("Authorization: Bearer AAAABBBBCCCCDDDD")
        assert hits
        assert "AAAABBBB" not in "".join(hits)  # 描述零泄漏原文

    def test_object_scan_serializes_json(self):
        hits = find_leaks({"body": "见 ~/.secrets/k"}, ROOT)
        assert any("tilde-path" in h for h in hits)


class TestRedactObject:
    def test_deep_walk_keys_and_values(self, tmp_path: Path):
        root = tmp_path / "lib"
        obj = {"a": ["x ~/.secrets/k", {"b": f"{root}/f.md"}], "n": 3}
        out = redact_object(obj, root)
        assert "~/" not in str(out)
        assert str(root) not in str(out)
        assert out["n"] == 3


def test_xsec_token_full_assignment_redacted_and_save_site_clean(tmp_path: Path):
    from siftark.export import ExportScope, build_bundle, render_markdown
    from siftark.service import ClipService, LibraryConfig

    raw = "https://www.xiaohongshu.com/explore/abc?xsec_token=DEMO123&xsec_source=pc_feed"
    redacted = redact_string(raw)
    assert "xsec_token" not in redacted
    assert "DEMO123" not in redacted
    assert "xsec_source=pc_feed" in redacted
    assert "<redacted>" in redacted
    assert find_leaks(redacted) == []
    assert redact_string(redacted) == redacted

    # Percent-encoded credential key is detected & redacted; normal UTF-8 query stays intact.
    encoded = "https://www.xiaohongshu.com/#/explore/abc?xsec%5Ftoken=DEMO123&xsec_source=pc_feed"
    encoded_redacted = redact_string(encoded)
    assert "DEMO123" not in encoded_redacted
    assert "xsec%5Ftoken" not in encoded_redacted
    assert "xsec_source=pc_feed" in encoded_redacted
    assert any("编码凭证" in h for h in find_leaks(encoded))
    assert find_leaks(encoded_redacted) == []
    benign_utf8 = "https://example.org/?q=%E4%B8%AD%E6%96%87"
    assert redact_string(benign_utf8) == benign_utf8
    assert find_leaks(benign_utf8) == []

    for quoted_enc in (
        '参考 ?xsec%5Ftoken="NOTE_VAL_999"',
        "参考 ?xsec%5Ftoken='NOTE_VAL_999'",
        r'参考 ?xsec%5Ftoken=\"NOTE_VAL_999\"',
        r"参考 ?xsec%5Ftoken=\'NOTE_VAL_999\'",
    ):
        cleaned_q = redact_string(quoted_enc)
        assert "参考" in cleaned_q
        assert "NOTE_VAL_999" not in cleaned_q
        assert "xsec%5Ftoken" not in cleaned_q
        assert find_leaks(cleaned_q) == []

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    dirty_url = (
        "https://www.xiaohongshu.com/explore/66aa11bb22cc33dd44ee55ff"
        "#/detail?xsec%255Ftoken=DEMO123&xsec_source=pc_feed"
    )
    dirty_note = '参考 ?xsec%5Ftoken="NOTE_VAL_999"'
    saved = service.save_site(dirty_url, title="小红书入口", note=dirty_note)
    reused = service.save_site(
        dirty_url, title="小红书入口", note='追加 ?xsec%5Ftoken="REUSED_SECRET_777"'
    )
    assert reused.reused is True
    with service.catalog_connection() as conn:
        native_id = conn.execute(
            "SELECT native_id FROM resources WHERE resource_id=?",
            (saved.resource_id,),
        ).fetchone()[0]
        submitted = conn.execute(
            "SELECT submitted_url FROM captures WHERE resource_id=?",
            (saved.resource_id,),
        ).fetchone()[0]
        doc_texts = [
            r[0]
            for r in conn.execute(
                "SELECT text FROM documents WHERE capture_id=?",
                (saved.capture_id,),
            ).fetchall()
        ]
        note_bodies = [
            r[0]
            for r in conn.execute(
                "SELECT body FROM user_notes WHERE resource_id=?",
                (saved.resource_id,),
            ).fetchall()
        ]
        assert len(note_bodies) >= 2
        assert any("参考" in b for b in note_bodies)
        assert any("追加" in b for b in note_bodies)
        for stored in (native_id, submitted, *doc_texts, *note_bodies):
            for secret in (
                "DEMO123",
                "NOTE_VAL_999",
                "REUSED_SECRET_777",
                "xsec_token",
                "xsec%5Ftoken",
                "xsec%255Ftoken",
            ):
                assert secret not in stored
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[saved.resource_id]),
            library_root=cfg.library_root,
        )
    bundle_json = str(bundle.to_dict())
    markdown = render_markdown(bundle)
    for blob in (bundle_json, markdown):
        for secret in (
            "DEMO123",
            "NOTE_VAL_999",
            "REUSED_SECRET_777",
            "xsec_token",
            "xsec%5Ftoken",
            "xsec%255Ftoken",
        ):
            assert secret not in blob
    assert find_leaks(bundle.to_dict(), cfg.library_root) == []
    assert find_leaks(markdown, cfg.library_root) == []


def test_url_userinfo_with_tilde_redacted_in_string_and_bundle(tmp_path: Path):
    """B1: URL userinfo containing '~' must be redacted before tilde path replacement."""
    from siftark.export import ExportScope, build_bundle, render_markdown
    from siftark.service import ClipService, LibraryConfig

    raw = "参见 https://alice:demoPW!~suffix@example.org/a 与 https://x.com/@alice"
    cleaned = redact_string(raw, tmp_path / "lib")
    assert "demoPW" not in cleaned
    assert "alice:" not in cleaned
    assert "<redacted>" in cleaned
    assert "https://x.com/@alice" in cleaned
    assert find_leaks(cleaned, tmp_path / "lib") == []
    assert redact_string(cleaned, tmp_path / "lib") == cleaned
    assert find_leaks({"url": "https://example.com", "author": "@alice"}) == []
    multi_at = redact_string("https://alice@corp.com:secretPW@example.org/a", tmp_path / "lib")
    assert "secretPW" not in multi_at
    assert "alice@corp.com" not in multi_at
    assert find_leaks(multi_at, tmp_path / "lib") == []

    apostrophe_raw = "https://o'brien:demoPW@example.org/a"
    apostrophe_cleaned = redact_string(apostrophe_raw, tmp_path / "lib")
    assert "demoPW" not in apostrophe_cleaned
    assert "o'brien" not in apostrophe_cleaned
    assert find_leaks(apostrophe_raw, tmp_path / "lib") != []
    assert find_leaks(apostrophe_cleaned, tmp_path / "lib") == []

    cfg = LibraryConfig(tmp_path / "lib")
    service = ClipService(cfg)
    saved = service.save_site(
        "https://example.org/doc",
        title="凭证脱敏回归",
        note=(
            "凭证样例 https://alice:demoPW!~suffix@example.org/a "
            "以及 https://o'brien:demoPW@example.org/a"
        ),
    )
    with service.catalog_connection() as conn:
        bundle = build_bundle(
            conn,
            ExportScope(resource_ids=[saved.resource_id]),
            library_root=cfg.library_root,
        )
    bundle_dict = bundle.to_dict()
    markdown = render_markdown(bundle)
    assert "demoPW" not in str(bundle_dict)
    assert "demoPW" not in markdown
    assert "o'brien" not in str(bundle_dict)
    assert "o'brien" not in markdown
    assert find_leaks(bundle_dict, cfg.library_root) == []
    assert find_leaks(markdown, cfg.library_root) == []


def test_modern_tokens_home_paths_pem_userinfo_json_sig_and_multi_encoding():
    from siftark.export.public_text import url_has_credentials

    samples = [
        "AKIAIOSFODNN7EXAMPLE",
        "".join(("AIza", "SyD-EXAMPLEKEY12345678901234567890")),
        "".join(("xoxb-", "123456789012-", "1234567890123-", "abcdefghijklmnopqr")),
        "".join(("github_pat_", "11ABCDEFG0123456789_", "abcdefghijklmnop")),
        "".join(("hf_", "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef")),
        "".join(("sk-proj-", "1234567890abcdefghijklmnop")),
        "".join(("ghp_", "1234567890abcdefghijklmnop")),
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature1234",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
        "ftp://alice:s3cr3tpass@example.com/path",
        "postgres://alice:s3cr3tpass@db.example.com/app",
        '{"apiKey": "mysecretvalue123456"}',
        "https://example.com/img?sig=deadbeef1234567890",
        "token%25253Dsupersecret123456",
        "https://example.com/a%25253Ftoken%25253Dsupersecret123456",
        "/Users/alice/Documents/secret-notes.md",
        "/home/alice/.ssh/id_rsa",
    ]
    for sample in samples:
        assert find_leaks(sample, ROOT), f"missed leak: {sample}"
        cleaned = redact_string(sample, ROOT)
        assert cleaned != sample, f"not redacted: {sample}"
        assert find_leaks(cleaned, ROOT) == [], f"residual leak: {sample} -> {cleaned}"
        assert redact_string(cleaned, ROOT) == cleaned, f"not idempotent: {cleaned}"

    assert url_has_credentials("https://example.com/img?sig=deadbeef1234567890") is True
    assert url_has_credentials("https://example.com/a%25253Ftoken%25253Dsupersecret123456") is True


def test_tilde_prose_and_strikethrough_not_mangled():
    from siftark.export.public_text import url_has_credentials

    prose = "Latency dropped to ~12ms and ~50% lower CPU. This is ~~deprecated~~ text."
    assert redact_string(prose, ROOT) == prose
    assert find_leaks(prose, ROOT) == []
    assert find_leaks("Summary ~50% speedup", ROOT) == []

    # Public /~user/ URLs must not be treated as local home paths or credentials.
    user_url = "https://cs.stanford.edu/~karpathy/blog.html"
    assert redact_string(user_url, ROOT) == user_url
    assert find_leaks(user_url, ROOT) == []
    assert url_has_credentials(user_url) is False
    assert find_leaks("read ~alice/.ssh/id_rsa", ROOT)
    assert find_leaks("read ~/.secrets/x", ROOT)


def test_redaction_and_markdown_escape_are_linear_on_long_inputs():
    import time

    from siftark.export.markdown import _display

    adversarial = [
        "a" * 20_000,
        "https://example.com/" + "a" * 20_000,
        "a.b-c+" * 4_000,
        "a://" * 4_000,
        "](" + " " * 10_000 + "x",
        "-----BEGIN PRIVATE KEY----- " * 500,
    ]
    t0 = time.perf_counter()
    for text in adversarial:
        assert redact_string(text, ROOT) == text or "<redacted>" in redact_string(text, ROOT)
        _display(text)
    assert time.perf_counter() - t0 < 1.0
