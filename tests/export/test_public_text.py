"""Tests for single-pass redaction and fast-reject precheck in export.public_text."""

from __future__ import annotations

from pathlib import Path

from siftark.export import public_text
from siftark.export.public_text import _SAFE_EXCERPT_SUSPECT_RE, safe_excerpt
from siftark.export.redact import EXPORT_CREDENTIAL_PATTERNS
from siftark.objects.manifest import MANIFEST_FORBIDDEN_PATTERNS


def test_safe_excerpt_clean_text_skips_credential_scan(monkeypatch, tmp_path: Path) -> None:
    calls = 0
    orig = public_text.all_credential_spans

    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(public_text, "all_credential_spans", spy)

    clean = "这是一段干净的中文正文，不含链接、路径或敏感令牌。"
    assert safe_excerpt(clean, 0, len(clean)) == clean
    assert calls == 0

    lib = tmp_path / "lib"
    with_root = f"内容落盘于 {lib}/objects/a/b.md 这里"
    out = safe_excerpt(with_root, 0, len(with_root), library_root=lib)
    assert str(lib) not in out
    assert "<library_root>/..." in out
    assert calls == 0


def test_safe_excerpt_runs_credential_scan_only_once(monkeypatch, tmp_path: Path) -> None:
    calls = 0
    orig = public_text.all_credential_spans

    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(public_text, "all_credential_spans", spy)

    lib = tmp_path / "lib"
    sample = (
        f"查看 HTTP://EXAMPLE.COM/api?token=SECRET123 与 ~/secret.txt 和 {lib}/x.md "
        "以及 Cookie: SESSDATA=abc123\n下段保留"
    )
    out = safe_excerpt(sample, 0, len(sample), library_root=lib)
    assert calls == 1
    assert "SECRET123" not in out
    assert "SESSDATA" not in out
    assert "abc123" not in out
    assert "~/secret.txt" not in out
    assert str(lib) not in out
    assert "http://example.com/api" in out
    assert "下段保留" in out


def test_safe_excerpt_edge_cases_preserved(tmp_path: Path) -> None:
    lib = tmp_path / "lib"

    # Percent-encoded header spanning boundary
    enc = "前缀 Cookie%3A%20session_id=SUPERSECRET99; extra=1\n正文"
    mid = enc.index("SUPERSECRET99")
    sliced_enc = safe_excerpt(enc, mid, enc.index("\n"), lib)
    assert "SUPERSECRET99" not in sliced_enc
    assert "extra=1" not in sliced_enc

    # Chunk-boundary bare token & assignment
    tok = "sk-proj-1234567890abcdefghijklmnop"
    line = f"前缀 {tok} 尾文"
    assert "1234567890" not in safe_excerpt(line, line.index("1234567890"), len(line), lib)

    # RFC 7617 short Basic auth
    basic_line = "Basic dXNlcjpwYXNz"  # user:pass
    assert "dXNlcjpwYXNz" not in safe_excerpt(basic_line, 0, len(basic_line), lib)

    # Signed URL & userinfo (userinfo redacted by credential_spans, query/fragment stripped)
    signed = "https://alice:pw@example.org/p?sig=deadbeef12345678#frag"
    cleaned_url = safe_excerpt(signed, 0, len(signed), lib)
    assert cleaned_url == "<redacted>example.org/p"
    for leaked in ("alice", "pw", "sig", "deadbeef", "frag"):
        assert leaked not in cleaned_url

    # Malformed URL deletion still safe
    malformed = "sk-123456http://[::bad/78901234567890"
    assert "sk-12345678901234567890" not in safe_excerpt(malformed, 0, len(malformed), lib)

    # Local home paths
    home = "路径 /Users/alice/private.txt 与 /home/bob/.ssh/id_rsa"
    out_home = safe_excerpt(home, 0, len(home), lib)
    assert "/Users/alice" not in out_home
    assert "/home/bob" not in out_home
    assert out_home.count("<library_root>/...") == 2


def test_safe_excerpt_redacts_credential_exposed_by_chunk_split(tmp_path: Path) -> None:
    combined = "正文前缀 SESSION_TOKEN=SUPERSECRET_SPLIT_99 结尾"
    split_pos = combined.index("TOKEN=")
    out = safe_excerpt(combined, split_pos, len(combined), library_root=tmp_path / "lib")
    assert "SUPERSECRET_SPLIT_99" not in out
    assert "<redacted>" in out


def test_suspect_precheck_covers_every_credential_pattern() -> None:
    samples = [
        "Set-Cookie",
        "sessdata=abc",
        "pass_ticket=abc",
        "__biz=abc",
        "chksm=abc",
        "xsec_token=abc",
        "token=abc",
        "access_token=abc",
        "refresh_token=abc",
        "api_key=abc",
        "apikey=abc",
        "access_key=abc",
        "private_key=abc",
        "secret=abc",
        "password=abc",
        "passwd=abc",
        "signature=abc",
        "sig=12345678",
        "authorization: x",
        "Bearer abcdef1234567890",
        "https://user:pass@example.com/a",
        "-----BEGIN RSA PRIVATE KEY-----",
        "AKIAIOSFODNN7EXAMPLE",
        "AIzaSyD-EXAMPLEKEY12345678901234567890",
        "xoxb-123456789012-1234567890123-abcdef",
        "github_pat_11ABCDEFG0123456789_abcdefgh",
        "hf_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef",
        "sk-1234567890abcdefghijklmnop",
        "ghp_1234567890abcdefghijklmnop",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature1234",
        "cookie: abcd",
        "Basic dXNlcjpwYXNz",
        "~/foo",
        "/Users/alice/foo",
        "/home/bob/foo",
        "https://example.com",
        "x%3Dy",
    ]
    for pattern in (*MANIFEST_FORBIDDEN_PATTERNS, *EXPORT_CREDENTIAL_PATTERNS):
        matched_any = any(pattern.search(s) for s in samples)
        assert matched_any, f"Missing sample for pattern: {pattern.pattern}"
        for sample in samples:
            if pattern.search(sample):
                assert _SAFE_EXCERPT_SUSPECT_RE.search(sample), (
                    f"Precheck missed {sample!r} for pattern {pattern.pattern!r}"
                )
