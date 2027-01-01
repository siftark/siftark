"""Only the public text of the exact linked post is source evidence."""

import json
from urllib.parse import parse_qs

import httpx
import pytest

from siftark.adapters.web.pipeline import capture_web_page
from siftark.jobs import JobState
from siftark.policy import NetworkGuard

URL = "https://x.com/some_owner/status/12345678"
SHARED = URL + "?s=20&preview=do-not-forward"
PARAGRAPH = (
    'First line<br/>Second line, <a href="https://x.com/guest">@guest</a>. '
    '<a href="https://t.co/Link">https://t.co/Link</a>'
)


def embedded(body=PARAGRAPH, *, permalink=URL, **changes):
    return {
        "type": "rich",
        "provider_name": "X",
        "author_url": "https://x.com/some_owner",
        "url": URL,
        "html": (
            '<blockquote class="twitter-tweet"><p lang="en">' + body + "</p>"
            f'&mdash; Display Name (@some_owner) <a href="{permalink}?ref_src=test">'
            "December 5, 2026</a></blockquote>\n"
        ),
        **changes,
    }


@pytest.fixture
def run(db, policy_obj, tmp_path, submit_web):
    def capture(reply, *, url=SHARED):
        result = submit_web(url)
        requests = []

        def respond(request):
            requests.append(request)
            return reply

        outcome = capture_web_page(
            *db,
            result.job_id,
            library_root=tmp_path,
            policy=policy_obj,
            submitted_url=url,
            transport=httpx.MockTransport(respond),
        )
        return outcome, requests

    return capture


@pytest.mark.parametrize("link", [SHARED, URL.replace("x.com", "twitter.com")])
def test_short_public_post_is_readable_and_correctly_scoped(run, db, tmp_path, link):
    outcome, requests = run(httpx.Response(200, json=embedded()), url=link)
    assert outcome.state is JobState.COMPLETED
    [request] = requests
    assert request.method == "GET"
    assert str(request.url).split("?")[0] == "https://publish.x.com/oembed"
    assert parse_qs(request.url.query.decode()) == {"url": [URL], "omit_script": ["true"]}
    assert "cookie" not in request.headers and "authorization" not in request.headers
    conn, _ = db
    [doc] = conn.execute("SELECT text,anchor,origin FROM documents")
    assert tuple(doc) == (
        "First line\nSecond line, @guest. https://t.co/Link",
        "b-000000",
        "source",
    )
    [capture] = conn.execute("SELECT * FROM captures")
    assert capture["submitted_url"] == link
    assert capture["resolved_page_url"] == URL
    assert not capture["coverage_complete"]
    assert json.loads(capture["missing"]) == ["x_embed_text_only"]
    [quality] = conn.execute("SELECT * FROM capture_quality")
    assert quality["extract"] == quality["fetch"] == "ok"
    assert "引用" in quality["missing_detail"]
    [resource] = conn.execute("SELECT title, author FROM resources")
    assert resource["author"] == "@some_owner"
    assert "First line" in resource["title"]
    assert (outcome.capture_dir / "source.html").read_text() == embedded()["html"]
    body = (outcome.capture_dir / "source-text.md").read_text()
    assert URL in body and doc["text"] in body and "Display Name" not in body
    manifest = json.loads(
        (tmp_path / "objects" / outcome.resource_id / "manifest.json").read_text()
    )
    assert manifest["provenance"]["method"] == "x_oembed"
    assert manifest["coverage"]["missing"] == ["x_embed_text_only"]
    assert not manifest["coverage"]["complete"]


@pytest.mark.parametrize(
    "payload",
    [
        embedded(url=URL + "9"),
        embedded(permalink=URL + "9"),
        embedded(url=URL.replace("x.com", "x.com.example.org")),
        embedded(author_url="https://x.com/somebody_else"),
        embedded(provider_name="Unknown"),
        embedded(html=123),
        embedded(html="<p>Sign in</p>"),
        embedded("<script>alert(1)</script>"),
        embedded("a</p><p>unrelated text"),
        embedded(" "),
        embedded("https://t.co/OnlyMedia"),
        embedded("x" * 300000),
    ],
)
def test_incomplete_mismatched_or_nontext_embeds_never_become_articles(run, db, payload):
    outcome, requests = run(httpx.Response(200, json=payload))
    assert len(requests) == 1
    assert outcome.state is JobState.NEEDS_CLIENT
    assert not db[0].execute("SELECT 1 FROM captures").fetchall()
    assert not db[0].execute("SELECT 1 FROM documents").fetchall()


def test_author_cannot_request_media_by_writing_markdown(run, db):
    payload = embedded("Hello ![a](https://example.com/never.png)")
    outcome, requests = run(httpx.Response(200, json=payload))
    assert outcome.state is JobState.COMPLETED
    assert len(requests) == 1
    assert not db[0].execute("SELECT 1 FROM artifacts WHERE kind='image'").fetchall()


@pytest.mark.parametrize(
    ("reply", "state"),
    [
        (httpx.Response(200, text="No content"), JobState.NEEDS_CLIENT),
        (
            httpx.Response(200, content="{", headers={"Content-Type": "application/json"}),
            JobState.NEEDS_CLIENT,
        ),
        (httpx.Response(403), JobState.NEEDS_CLIENT),
        (httpx.Response(404), JobState.UNAVAILABLE),
        (httpx.Response(429), JobState.RETRYABLE_FAILURE),
        (
            httpx.Response(302, headers={"Location": "https://different.example.org/"}),
            JobState.RETRYABLE_FAILURE,
        ),
    ],
)
def test_refusal_and_bad_responses_do_not_read_other_pages(run, db, reply, state):
    outcome, requests = run(reply)
    assert len(requests) == 1
    assert outcome.state is state
    assert not db[0].execute("SELECT 1 FROM artifacts").fetchall()


@pytest.mark.parametrize("blocked", ["x.com", "publish.x.com"])
def test_both_hosts_require_public_dns(run, monkeypatch, blocked):
    def guarded(policy):
        return NetworkGuard(policy, resolver=lambda h: ["127.0.0.1" if h == blocked else "8.8.8.8"])

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", guarded)
    outcome, requests = run(httpx.Response(200, json=embedded()))
    assert not requests and outcome.error_category == "policy_refused"


@pytest.mark.parametrize(
    "url",
    [
        URL.replace("x.com", "x.com.example.org"),
        URL.replace("x.com", "x.com:8443"),
        URL + "/details",
        URL + ".pdf",
        URL.replace("status/", "media/"),
        URL.replace("some_owner", "some-owner"),
        "https://x.com/some_owner",
    ],
)
def test_other_pages_stay_on_the_normal_web_path(run, url):
    _, requests = run(httpx.Response(404), url=url)
    assert requests and all(r.url.host != "publish.x.com" for r in requests)


def test_shared_permalink_reopens_the_same_article_across_readers(tmp_path):
    from siftark.application.workspace import Workspace
    from siftark.contracts.records import X_TEXT_NOTICE
    from siftark.desktop import bridge, views
    from siftark.service import ClipService, LibraryConfig

    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json=embedded())

    svc = ClipService(LibraryConfig(tmp_path / "new"), transport=httpx.MockTransport(respond))
    desk = Workspace(svc)
    try:
        first = bridge.capture(desk, SHARED, "Personal memo", "page", None)
        again = bridge.capture(desk, URL.replace("x.com", "twitter.com"), "", "page", None)
        assert first["id"] == again["id"] and len(calls) == 1
        page = views.article(desk, first["id"], None, None, None)
        assert page["version_note"] == X_TEXT_NOTICE
        assert page["url"] == URL and page["total"] == 1
        assert "Personal memo" not in page["docs"][0]["text"]
        assert "@guest" in page["docs"][0]["text"]
        assert page["post_author"] == "@some_owner" and "First line" in page["title"]
        assert page["docs"][0]["text"].endswith("https://t.co/Link")
        [post] = views.shelf(desk, "all", None, 1)["items"]
        assert post["title"] == "@some_owner" and post["kind"] == "post"
        assert post["excerpt"] == "First line Second line, @guest."
        bridge.organize_article(desk, first["id"], "title", "My own title")
        assert views.shelf(desk, "all", None, 1)["items"][0]["title"] == "My own title"
        renamed = views.article(desk, first["id"], None, None, None)
        assert renamed["title"] == "My own title" and renamed["post_author"] is None
        assert renamed["docs"] == page["docs"]
    finally:
        desk.close()

    assert len(calls) == 1


def test_x_post_charset_span_and_published_date(run):
    """ADAPT-BUG-18: accept ;charset=utf-8, benign <span> inside <p>, and parse footer date."""
    payload = embedded('<span>Hello</span> world <a href="https://x.com/a">@a</a>')
    outcome, _ = run(
        httpx.Response(
            200,
            content=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
    )
    assert outcome.state is JobState.COMPLETED
    source_text = (outcome.capture_dir / "source-text.md").read_text(encoding="utf-8")
    assert 'published_at: "2026-12-05"' in source_text
    assert "Hello world @a" in source_text
