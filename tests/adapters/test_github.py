"""Unit tests for GitHub repository profile capture and README sanitization."""

from __future__ import annotations

import json

import httpx
import pytest

from siftark.adapters.web.github import (
    REPO_PROFILE_KIND,
    capture_github_repo,
    parse_github_repo,
    rewrite_readme_relative_urls,
    sanitize_readme_markdown,
)
from siftark.catalog import init_db
from siftark.identity.parsers import parse
from siftark.jobs import JobQueue, JobState
from siftark.policy import PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.network import NetworkGuard


def _setup(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(DEFAULT_POLICY_DICT), encoding="utf-8")
    policy = load_policy(p)
    conn = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))
    guard = NetworkGuard(policy, resolver=lambda _host: ["93.184.216.34"])
    return conn, queue, policy, guard


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/owner/repo", ("owner", "repo")),
        ("https://github.com/owner/repo/", ("owner", "repo")),
        ("https://github.com/owner/repo?tab=readme", ("owner", "repo")),
        ("https://github.com/owner/repo?tab=readme-ov-file", ("owner", "repo")),
        ("https://github.com/owner/repo.git", ("owner", "repo")),
        ("https://github.com/owner/repo/issues/1", None),
        ("https://github.com/owner/repo/blob/main/README.md", None),
        ("https://github.com/topics/rust", None),
        ("https://github.com/settings/profile", None),
    ],
)
def test_parse_github_repo_boundaries(url, expected):
    assert parse_github_repo(url) == expected


def test_rewrite_and_sanitize_readme():
    raw = (
        "![logo](./docs/logo.png)\n"
        "[guide](docs/guide.md)\n"
        "`![ignored](a.png)`\n"
        "<script>alert(1)</script>\n"
        '<img src="img/pic.png" onerror="alert(2)">\n'
        "[bad](javascript:alert(3))\n"
    )
    sanitized = sanitize_readme_markdown(raw)
    assert "<script" not in sanitized.lower()
    assert "onerror=" not in sanitized.lower()
    assert "javascript:" not in sanitized.lower()
    rewritten = rewrite_readme_relative_urls(sanitized, owner="acme", repo="demo", branch="main")
    assert "https://raw.githubusercontent.com/acme/demo/main/docs/logo.png" in rewritten
    assert "https://github.com/acme/demo/blob/main/docs/guide.md" in rewritten
    assert "https://raw.githubusercontent.com/acme/demo/main/img/pic.png" in rewritten
    assert "`![ignored](a.png)`" in rewritten
    escaped = rewrite_readme_relative_urls(
        "![x](../../other/secret.png)\n[y](../../other/file.md)\n"
        '<img src="../../other/evil.png">',
        owner="acme",
        repo="demo",
        branch="main",
    )
    assert "![x](../../other/secret.png)" in escaped
    assert "[y](../../other/file.md)" in escaped
    assert '<img src="../../other/evil.png">' in escaped


def test_capture_github_repo_api_and_missing_readme(tmp_path):
    conn, queue, _policy, guard = _setup(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/acme/demo":
            return httpx.Response(
                200,
                json={
                    "full_name": "acme/demo",
                    "description": "Demo repo",
                    "language": "Rust",
                    "license": {"spdx_id": "MIT"},
                    "default_branch": "main",
                    "stargazers_count": 42,
                    "forks_count": 7,
                    "open_issues_count": 1,
                    "topics": ["rust", "gpui"],
                    "pushed_at": "2026-12-01T10:00:00Z",
                },
            )
        if req.url.path == "/repos/acme/demo/readme":
            return httpx.Response(404)
        return httpx.Response(404)

    res = queue.submit(parse("https://github.com/acme/demo"))
    queue.transition(res.job_id, JobState.PROBING)
    out = capture_github_repo(
        conn,
        queue,
        res.job_id,
        resource_id=res.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/demo",
        submitted_url="https://github.com/acme/demo",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(handler),
    )
    assert out is not None and out.state is JobState.COMPLETED
    art = conn.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind=?",
        (out.capture_id, REPO_PROFILE_KIND),
    ).fetchone()
    assert art is not None
    profile_path = tmp_path / "objects" / res.resource_id / art["path"]
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    assert profile["full_name"] == "acme/demo"
    assert profile["stars"] == 42
    cap = conn.execute(
        "SELECT missing FROM captures WHERE capture_id=?", (out.capture_id,)
    ).fetchone()
    assert "readme_missing" in json.loads(cap["missing"])
    conn.close()


def test_capture_github_repo_rate_limit_html_fallback(tmp_path):
    conn, queue, _policy, guard = _setup(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.github.com":
            return httpx.Response(429)
        html = (
            '<html><head><meta property="og:description" content="Fallback desc"></head>'
            '<body><article class="markdown-body">'
            "<h1>Demo</h1><p>Hello repo</p></article></body></html>"
        )
        return httpx.Response(200, headers={"content-type": "text/html"}, content=html.encode())

    res = queue.submit(parse("https://github.com/acme/fallback"))
    queue.transition(res.job_id, JobState.PROBING)
    out = capture_github_repo(
        conn,
        queue,
        res.job_id,
        resource_id=res.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/fallback",
        submitted_url="https://github.com/acme/fallback",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(handler),
    )
    assert out is not None and out.state is JobState.COMPLETED
    cap = conn.execute(
        "SELECT missing FROM captures WHERE capture_id=?", (out.capture_id,)
    ).fetchone()
    assert json.loads(cap["missing"]) == []
    conn.close()


def test_github_blockers_b1_b3_b4_b5_b6(tmp_path, monkeypatch):
    """Regression coverage for B1/B3/B4/B5/B6 blockers."""
    import socket

    from siftark.adapters.web import github as gh_mod
    from siftark.export.redact import redact_credentials
    from siftark.jobs.ulid import new_ulid
    from siftark.objects.manifest import ManifestInvalid, validate_manifest

    # B1: redact_credentials + validate_manifest reject URL userinfo
    assert "secretpw" not in redact_credentials("https://alice:secretpw@example.com/a")
    assert redact_credentials("https://x.com/@alice") == "https://x.com/@alice"
    with pytest.raises(ManifestInvalid):
        validate_manifest(
            {
                "schema_version": 1,
                "resource_id": new_ulid(),
                "capture_id": new_ulid(),
                "submitted_url": "https://alice:pw@github.com/acme/demo",
                "resolved_page_url": "https://github.com/acme/demo",
                "canonical_identity": {
                    "platform": "web",
                    "native_id": "https://github.com/acme/demo",
                    "part_id": None,
                },
                "content_type": "article",
                "access_state": "public",
                "captured_at": "2026-12-29T00:00:00Z",
                "published_at": None,
                "provenance": {"adapter": "web", "adapter_revision": "v1", "method": "m"},
                "coverage": {"mode": "full_text", "complete": True, "missing": []},
                "permissions": {"asr": False, "vision": False, "cloud_processing": False},
                "artifacts": [],
                "relations": [],
            }
        )

    conn, queue, _policy, guard = _setup(tmp_path)
    img_requests: list[str] = []
    raw_readme = (
        "# Title\n\n"
        "```html\n<script>alert(1)</script>\n![demo](https://93.184.216.34/example.png)\n```\n\n"
        "Regular text.\n"
    )

    def api_with_code(req: httpx.Request) -> httpx.Response:
        if req.url.host == "93.184.216.34":
            img_requests.append(str(req.url))
            return httpx.Response(404)
        if req.url.path == "/repos/acme/code":
            return httpx.Response(
                200,
                json={
                    "full_name": "acme/code",
                    "description": "Code demo",
                    "default_branch": "main",
                },
            )
        if req.url.path == "/repos/acme/code/readme":
            return httpx.Response(200, text=raw_readme)
        return httpx.Response(404)

    r1 = queue.submit(parse("https://github.com/acme/code"))
    queue.transition(r1.job_id, JobState.PROBING)
    o1 = capture_github_repo(
        conn,
        queue,
        r1.job_id,
        resource_id=r1.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/code",
        submitted_url="https://user:secretpass@github.com/acme/code?token=xyz",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(api_with_code),
    )
    assert o1 is not None and o1.state is JobState.COMPLETED
    assert img_requests == []  # B4: image inside code fence was NOT requested
    sub = conn.execute(
        "SELECT submitted_url FROM captures WHERE capture_id=?", (o1.capture_id,)
    ).fetchone()["submitted_url"]
    assert "secretpass" not in sub and "token=" not in sub  # B1
    raw_art = conn.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind='readme_raw'",
        (o1.capture_id,),
    ).fetchone()
    assert raw_art is not None  # B4
    saved_raw = (tmp_path / "objects" / r1.resource_id / raw_art["path"]).read_text("utf-8")
    assert "<script>alert(1)</script>" in saved_raw
    source_text = (
        tmp_path
        / "objects"
        / r1.resource_id
        / "captures"
        / o1.capture_id
        / "source-text.md"
    ).read_text("utf-8")
    assert "<script>alert(1)</script>" in source_text  # B4: preserved verbatim in code fence

    # B3: README HTTP 500 & empty 200 -> coverage_complete=0 + readme_unavailable
    for name, resp in (
        ("err500", httpx.Response(500)),
        ("empty200", httpx.Response(200, text="   ")),
    ):
        def _handler(req: httpx.Request, r=resp, n=name) -> httpx.Response:
            if req.url.path == f"/repos/acme/{n}":
                return httpx.Response(
                    200, json={"full_name": f"acme/{n}", "default_branch": "main"}
                )
            if req.url.path == f"/repos/acme/{n}/readme":
                return r
            return httpx.Response(502)

        rx = queue.submit(parse(f"https://github.com/acme/{name}"))
        queue.transition(rx.job_id, JobState.PROBING)
        ox = capture_github_repo(
            conn,
            queue,
            rx.job_id,
            resource_id=rx.resource_id,
            library_root=tmp_path,
            fetch_url=f"https://github.com/acme/{name}",
            submitted_url=f"https://github.com/acme/{name}",
            resolved_page_url=None,
            permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
            guard=guard,
            transport=httpx.MockTransport(_handler),
        )
        assert ox is not None and ox.state is JobState.COMPLETED
        cap = conn.execute(
            "SELECT coverage_complete, missing FROM captures WHERE capture_id=?",
            (ox.capture_id,),
        ).fetchone()
        assert cap["coverage_complete"] == 0
        assert "readme_unavailable" in json.loads(cap["missing"])

    # B6: DB registration failure on refetch restores old manifest.json
    manifest_path = tmp_path / "objects" / r1.resource_id / "manifest.json"
    old_manifest = manifest_path.read_bytes()
    j2 = new_ulid()
    perms = '{"asr":false,"vision":false,"cloud_processing":false}'
    conn.execute(
        "INSERT INTO jobs (job_id, resource_id, kind, state, permissions) "
        "VALUES (?, ?, 'capture', 'probing', ?)",
        (j2, r1.resource_id, perms),
    )
    conn.commit()
    monkeypatch.setattr(
        gh_mod,
        "register_article_capture",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db locked")),
    )
    o_fail = capture_github_repo(
        conn,
        queue,
        j2,
        resource_id=r1.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/code",
        submitted_url="https://github.com/acme/code",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(api_with_code),
    )
    assert o_fail is not None and o_fail.state is JobState.RETRYABLE_FAILURE
    assert manifest_path.read_bytes() == old_manifest

    # B5: DNS gaierror -> RETRYABLE_FAILURE/network_error (not probing)
    monkeypatch.undo()
    dns_guard = NetworkGuard(
        _policy, resolver=lambda _host: (_ for _ in ()).throw(socket.gaierror("dns down"))
    )
    r_dns = queue.submit(parse("https://github.com/acme/dnsfail"))
    queue.transition(r_dns.job_id, JobState.PROBING)
    o_dns = capture_github_repo(
        conn,
        queue,
        r_dns.job_id,
        resource_id=r_dns.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/dnsfail",
        submitted_url="https://github.com/acme/dnsfail",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=dns_guard,
    )
    assert o_dns is not None and o_dns.state is JobState.RETRYABLE_FAILURE
    assert o_dns.error_category == "network_error"

    # B4: non-UTF-8 API README bytes preserved verbatim in readme-raw.md
    raw_non_utf8 = b"# Demo\n\n\xff\xfe\x80\n"

    def api_binary_readme(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/acme/bytes":
            return httpx.Response(
                200, json={"full_name": "acme/bytes", "default_branch": "main"}
            )
        if req.url.path == "/repos/acme/bytes/readme":
            return httpx.Response(200, content=raw_non_utf8)
        return httpx.Response(404)

    r_bytes = queue.submit(parse("https://github.com/acme/bytes"))
    queue.transition(r_bytes.job_id, JobState.PROBING)
    o_bytes = capture_github_repo(
        conn,
        queue,
        r_bytes.job_id,
        resource_id=r_bytes.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/bytes",
        submitted_url="https://github.com/acme/bytes",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(api_binary_readme),
    )
    assert o_bytes is not None and o_bytes.state is JobState.COMPLETED
    raw_bytes_row = conn.execute(
        "SELECT path FROM artifacts WHERE capture_id=? AND kind='readme_raw'",
        (o_bytes.capture_id,),
    ).fetchone()
    assert raw_bytes_row is not None
    assert (
        tmp_path / "objects" / r_bytes.resource_id / raw_bytes_row["path"]
    ).read_bytes() == raw_non_utf8

    # B4: HTML fallback saves source.html (no readme_raw) & keeps code blocks isolated
    fb_img_hits: list[str] = []
    fb_html = (
        '<html><body><article class="markdown-body">'
        "<h1>Fallback</h1>"
        '<pre><code class="language-md">![code](https://93.184.216.34/in-pre.png)</code></pre>'
        "<p>Inline <code>![inline](https://93.184.216.34/in-code.png)</code> text.</p>"
        "<ul><li><pre>![li-pre](https://93.184.216.34/in-li-pre.png)</pre></li></ul>"
        "</article></body></html>"
    )

    def html_fb_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "93.184.216.34":
            fb_img_hits.append(str(req.url))
            return httpx.Response(404)
        if req.url.path == "/repos/acme/htmlfb":
            return httpx.Response(
                200, json={"full_name": "acme/htmlfb", "default_branch": "main"}
            )
        if req.url.path == "/repos/acme/htmlfb/readme":
            return httpx.Response(500)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=fb_html.encode())

    r_fb = queue.submit(parse("https://github.com/acme/htmlfb"))
    queue.transition(r_fb.job_id, JobState.PROBING)
    o_fb = capture_github_repo(
        conn,
        queue,
        r_fb.job_id,
        resource_id=r_fb.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/htmlfb",
        submitted_url="https://github.com/acme/htmlfb",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(html_fb_handler),
    )
    assert o_fb is not None and o_fb.state is JobState.COMPLETED
    assert fb_img_hits == []
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE capture_id=? AND kind='readme_raw'",
            (o_fb.capture_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE capture_id=? AND kind='source_html'",
            (o_fb.capture_id,),
        ).fetchone()[0]
        == 1
    )

    # B3 suggestion: blank HTML fallback does not raise ParserError
    def blank_html_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/acme/blankfb":
            return httpx.Response(
                200, json={"full_name": "acme/blankfb", "default_branch": "main"}
            )
        if req.url.path == "/repos/acme/blankfb/readme":
            return httpx.Response(500)
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"   ")

    r_blank = queue.submit(parse("https://github.com/acme/blankfb"))
    queue.transition(r_blank.job_id, JobState.PROBING)
    o_blank = capture_github_repo(
        conn,
        queue,
        r_blank.job_id,
        resource_id=r_blank.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/blankfb",
        submitted_url="https://github.com/acme/blankfb",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(blank_html_handler),
    )
    assert o_blank is not None and o_blank.state is JobState.COMPLETED
    blank_cap = conn.execute(
        "SELECT coverage_complete, missing FROM captures WHERE capture_id=?",
        (o_blank.capture_id,),
    ).fetchone()
    assert blank_cap["coverage_complete"] == 0
    assert "readme_unavailable" in json.loads(blank_cap["missing"])

    # B6: symlinked manifest.json rejected before journal write
    from siftark.service.capture_journal import ARTICLE_PUBLISH_PENDING_DIR

    outside = tmp_path / "outside-manifest.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")
    r_sym = queue.submit(parse("https://github.com/acme/sym"))
    queue.transition(r_sym.job_id, JobState.PROBING)
    sym_dir = tmp_path / "objects" / r_sym.resource_id
    sym_dir.mkdir(parents=True, exist_ok=True)
    (sym_dir / "manifest.json").symlink_to(outside)
    pending_dir = tmp_path / ARTICLE_PUBLISH_PENDING_DIR
    before_journals = set(pending_dir.iterdir()) if pending_dir.exists() else set()
    def sym_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/repos/acme/sym":
            return httpx.Response(
                200, json={"full_name": "acme/sym", "default_branch": "main"}
            )
        if req.url.path == "/repos/acme/sym/readme":
            return httpx.Response(200, text="# Sym\n\nBody.\n")
        return httpx.Response(404)

    o_sym = capture_github_repo(
        conn,
        queue,
        r_sym.job_id,
        resource_id=r_sym.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/acme/sym",
        submitted_url="https://github.com/acme/sym",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(sym_handler),
    )
    assert o_sym is not None and o_sym.state is JobState.RETRYABLE_FAILURE
    after_journals = set(pending_dir.iterdir()) if pending_dir.exists() else set()
    assert after_journals == before_journals
    conn.close()


def test_github_regressions_redirects_dotfiles_tables_html_imgs_and_badges(tmp_path):
    """ADAPT-BUG-04, 10, 12, 28 regressions."""
    import io

    from PIL import Image

    from siftark.adapters.web.github import _parse_html_fallback

    # ADAPT-BUG-10: ./.github/logo.png keeps leading dot; ./..//foo.png stays untouched
    rw = rewrite_readme_relative_urls(
        "![logo](./.github/logo.png)\n![esc](./..//foo.png)\n",
        owner="acme",
        repo="demo",
        branch="main",
    )
    assert "https://raw.githubusercontent.com/acme/demo/main/.github/logo.png" in rw
    assert "![esc](./..//foo.png)" in rw

    # ADAPT-BUG-12: HTML fallback keeps <table> and <ol>
    fb_html = (
        '<html><body><article class="markdown-body">'
        "<h1>T</h1><ol><li>One</li><li>Two</li></ol>"
        "<table><tr><th>K</th><th>V</th></tr><tr><td>a</td><td>b</td></tr></table>"
        "</article></body></html>"
    )
    _prof, fb_md = _parse_html_fallback(fb_html, owner="acme", repo="demo")
    assert "1. One" in fb_md and "2. Two" in fb_md
    assert "| K | V |" in fb_md and "| a | b |" in fb_md

    # ADAPT-BUG-04 + 12 + 28: follow 301 safely, localize raw HTML <img>, ignore SVG badges
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 20, 30)).save(buf, format="PNG")
    png = buf.getvalue()
    conn, queue, _policy, guard = _setup(tmp_path)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.github.com" and req.url.path == "/repos/old/demo":
            return httpx.Response(301, headers={"Location": "https://api.github.com/repos/new/demo"})
        if req.url.host == "api.github.com" and req.url.path == "/repos/new/demo":
            return httpx.Response(
                200, json={"full_name": "new/demo", "default_branch": "main"}
            )
        if req.url.host == "api.github.com" and req.url.path == "/repos/old/demo/readme":
            return httpx.Response(
                200,
                text=(
                    '# Demo\n\n<img src="https://cdn.example.com/pic.png" alt="Pic">\n\n'
                    "![CI](https://img.shields.io/badge/ci-passing-green.svg)\n"
                ),
            )
        if str(req.url) == "https://cdn.example.com/pic.png":
            return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})
        if req.url.host == "img.shields.io":
            return httpx.Response(
                200, content=b"<svg></svg>", headers={"Content-Type": "image/svg+xml"}
            )
        return httpx.Response(404)

    res = queue.submit(parse("https://github.com/old/demo"))
    queue.transition(res.job_id, JobState.PROBING)
    out = capture_github_repo(
        conn,
        queue,
        res.job_id,
        resource_id=res.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/old/demo",
        submitted_url="https://github.com/old/demo",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(handler),
    )
    assert out is not None and out.state is JobState.COMPLETED
    cap = conn.execute(
        "SELECT coverage_complete, missing FROM captures WHERE capture_id=?",
        (out.capture_id,),
    ).fetchone()
    assert cap["coverage_complete"] == 1
    assert json.loads(cap["missing"]) == []
    img_rows = conn.execute(
        "SELECT COUNT(*) FROM artifacts WHERE capture_id=? AND kind='image'",
        (out.capture_id,),
    ).fetchone()[0]
    assert img_rows == 1  # raw HTML <img> was localized!

    # Redirect to loopback is blocked
    def evil_redir(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})

    r_evil = queue.submit(parse("https://github.com/evil/redir"))
    queue.transition(r_evil.job_id, JobState.PROBING)
    o_evil = capture_github_repo(
        conn,
        queue,
        r_evil.job_id,
        resource_id=r_evil.resource_id,
        library_root=tmp_path,
        fetch_url="https://github.com/evil/redir",
        submitted_url="https://github.com/evil/redir",
        resolved_page_url=None,
        permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        guard=guard,
        transport=httpx.MockTransport(evil_redir),
    )
    assert o_evil is not None and o_evil.state is JobState.UNAVAILABLE
    assert o_evil.error_category == "policy_refused"
    conn.close()
