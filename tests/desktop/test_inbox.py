"""Native collection and subscription boundaries. Only use explicit fixture transports."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from siftark.adapters.web.syndication import MAX_XML, FeedError, parse_index
from siftark.application.inbox import EXAMPLE
from siftark.application.workspace import Workspace
from siftark.desktop.bridge import Request, respond
from siftark.policy import network
from siftark.service import ClipService, LibraryConfig, create_backup, organize, restore_backup
from siftark.service.subscriptions import FILENAME

URL = "https://journal.example/latest.xml"
RSS = b"""<rss version="2.0"><channel><title>News &amp; Recipes</title>
<item><title>First</title><link>/story?utm_source=feed</link>
<description><![CDATA[<p>Hello</p><script>never()</script><img src="/image"/>]]></description>
<pubDate>Fri, 25 Dec 2026 18:10:00 GMT</pubDate><enclosure url="/podcast"/></item>
<item><title>Repeat</title><link>/story#same</link></item>
<item><guid>https://texts.example/b</guid></item>
<item><link>https://127.0.0.1/private</link></item>
<item><link>https://x.example/?token=not-public</link></item>
<item><guid isPermaLink="false">abc</guid></item>
<item><title>File</title><link>https://journal.example/index.pdf</link></item>
</channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://pages.example/books/">
<title>Books</title>
<entry><title>First</title><updated>2026-12-25T09:00:00Z</updated>
<link rel="self" href="private"/><link rel="enclosure" href="album.mp3"/>
<link href="a"/><summary type="html">&lt;em&gt;Visitor&lt;/em&gt;</summary>
</entry></feed>"""


@pytest.fixture
def desk(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(network, "_default_resolver", lambda host: ["93.184.216.34"])

    def serve(req):
        calls.append(str(req.url))
        assert "Cookie" not in req.headers and "Authorization" not in req.headers
        if req.url.path == "/latest.xml":
            return httpx.Response(302, headers={"Location": "/index", "Set-Cookie": "x=y"})
        if req.url.path == "/index":
            return httpx.Response(200, content=RSS, headers={"Content-Type": "application/rss+xml"})
        pytest.fail("preview followed a linked resource")

    w = Workspace(
        ClipService(LibraryConfig(tmp_path / "lib"), transport=httpx.MockTransport(serve))
    )

    def call(op, *, error=False, **args):
        reply = respond(w, Request(id=7, op=op, args=args))
        assert ("error" in reply) == error, reply
        return reply["error" if error else "data"]

    yield w, call, calls
    w.close()


def test_preview_and_import_do_not_fetch_articles_or_duplicate_saved_entries(desk):
    w, call, calls = desk
    assert not call("subscriptions")["sources"]
    preview = call("preview_feed", url=URL)
    assert preview["title"] == "News & Recipes"
    assert preview["skipped"] == 4
    one, two, three = preview["items"]
    assert one["summary"] == "Hello" and one["date"] == "2026-12-25"
    assert two["url"] == "https://texts.example/b" and three["status"] == "file"
    assert "not-public" not in str(preview)
    assert calls == [URL, "https://journal.example/index"]
    with w.service.catalog_connection() as db:
        for table in ("resources", "jobs", "llm_requests"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    saved = w.service.save_site("https://journal.example/story")
    entry = call("preview_feed", url=URL)["items"][0]
    assert entry["status"] == "saved" and entry["id"] == saved.resource_id
    assert call("collect_link", url=entry["url"])["state"] == "duplicate"
    with w.service.catalog_connection() as db:
        organize.soft_remove(db, saved.resource_id)
    assert len(call("preview_feed", url=URL)["items"]) == 2
    call("collect_link", url=entry["url"], error=True)
    assert len(calls) == 6


def test_atom_base_alternate_and_xml_validation():
    (item,) = parse_index(ATOM, URL)["items"]
    assert item["url"] == "https://pages.example/books/a"
    assert item["date"] == "2026-12-25" and item["summary"] == "Visitor"
    for xml in [
        b"<html/>",
        b"<rss>",
        b"<rss/>",
        b'<!DOCTYPE feed [<!ENTITY x SYSTEM "file:///nope">]><feed><title>&x;</title></feed>',
    ]:
        with pytest.raises(FeedError):
            parse_index(xml, URL)
    many = b"<feed>" + b'<entry><link href="/article"/></entry>' * 51 + b"</feed>"
    assert len(parse_index(many, URL)["items"]) == 50


@pytest.mark.parametrize(
    "case", ["redirect", "secret", "binary", "large", "timeout", "blocked", "encoded"]
)
def test_no_request_past_boundary_or_implicit_file_body(desk, case):
    w, call, _ = desk
    attempts = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("should not consume this body")

    def source(req):
        attempts.append(str(req.url))
        assert len(attempts) == 1
        if case == "encoded":
            return httpx.Response(
                200, headers={"content-type": "text/xml", "content-encoding": "gzip"}, stream=Body()
            )
        if case == "timeout":
            raise httpx.ReadTimeout("not-public")
        if case == "secret":
            return httpx.Response(302, headers={"location": "/story?token=not-public"})
        if case == "redirect":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/data"})
        if case == "large":
            return httpx.Response(
                200, headers={"content-type": "text/xml"}, content=b"X" * (MAX_XML + 1)
            )
        mime = "application/pdf"
        return httpx.Response(200, headers={"content-type": mime}, stream=Body())

    w.service.transport = httpx.MockTransport(source)
    url = "http://127.1/foo" if case == "blocked" else URL
    error = call("preview_feed", url=url, error=True)
    assert "not-public" not in error and URL not in error
    assert len(attempts) == (0 if case == "blocked" else 1)


def test_opml_import_add_remove_and_backup_are_offline_and_round_trip(desk, tmp_path):
    w, call, calls = desk
    file = tmp_path / "list.opml"
    file.write_text(f"""<opml><body><outline text="Group">
      <outline text="Rust &amp; friends" xmlUrl="{URL}" />
      <outline text="Repeat" xmlUrl="{URL}" />
      <outline text="not-public" xmlUrl="https://news.example/feed?api_key=not-public" />
      <outline text="Local" xmlUrl="http://localhost/index.rss"/>
      <outline text="Second" xmlUrl="https://paper.example/atom" />
    </outline></body></opml>""")
    info = call("import_feeds", file=str(file))
    assert len(info["sources"]) == 2 and "重复 1" in info["message"] and "跳过 2" in info["message"]
    first = info["sources"][0]
    assert first["title"] == "Rust & friends" and first["url"] == URL
    path = w.service.cfg.library_root / FILENAME
    assert info["path"] == str(path) and "not-public" not in path.read_text()
    original = path.read_bytes()
    call("follow_feed", url=URL, title="New title", follow=True)
    assert path.read_bytes() == original
    dest, restored = tmp_path / "backup", tmp_path / "restore"
    assert create_backup(w.service, dest).ok
    assert restore_backup(dest, restored).ok and (restored / FILENAME).read_bytes() == original
    call("follow_feed", url=URL, title=first["title"], follow=False)
    assert call("subscriptions")["sources"] == info["sources"][1:]
    call("import_feeds", file=str(restored / FILENAME))
    assert len(call("subscriptions")["sources"]) == 2 and not calls


def test_bad_or_hostile_lists_do_not_overwrite_local_opml(desk, tmp_path):
    w, call, _ = desk
    path = w.service.cfg.library_root / FILENAME
    file = tmp_path / "outside.opml"
    file.write_text('<!DOCTYPE opml [<!ENTITY entity SYSTEM "file:///nope">]><opml/>')
    call("import_feeds", file=str(file), error=True)
    path.symlink_to(file)
    call("follow_feed", url=URL, title="A", follow=True, error=True)
    assert path.is_symlink() and not create_backup(w.service, tmp_path / "bad").ok
    assert "DOCTYPE" in file.read_text()


def test_concurrent_subscription_additions_merge_and_keep_existing_entries(desk):
    _, call, calls = desk

    def add(i):
        return call("follow_feed", url=f"https://paper.example/feed/{i}", title=str(i), follow=True)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(add, range(8)))
    assert len(call("subscriptions")["sources"]) == 8 and not calls


def test_plan_is_offline_bounded_and_uses_capture_identity(desk):
    w, call, calls = desk
    w.service.save_site("https://journal.example/story")
    text = "\n".join(
        [
            "https://journal.example/story?utm_medium=email",
            "看看 https://paper.example/a#one。",
            "https://paper.example/a#two",
            "https://x.com/test/status/12345?s=20",
            "https://x.com/test/status/12345",
            "https://paper.example/book.pdf",
            "https://bit.ly/abc",
            "https://u:pw@docs.example",
            "http://[::1]/",
            "local-file",
            "http://docs.example/?token=not-public",
            "https://one.example https://two.example",
            "双链接：https://one.example，https://two.example",
        ]
    )
    result = call("plan_links", text=text)
    assert [item["status"] for item in result["items"]] == [
        "saved",
        "new",
        "duplicate",
        "new",
        "duplicate",
        "file",
        "short",
        *["invalid"] * 6,
    ]
    rows = result["items"]
    assert rows[1]["identity"] == rows[2]["identity"]
    assert rows[3]["identity"] == rows[4]["identity"]
    assert rows[5]["identity"] != rows[3]["identity"]
    assert "not-public" not in str(result) and "u:pw" not in str(result)
    call("plan_links", text="https://paper.example/\n" * 21, error=True)
    call("collect_link", url="http://127.0.0.1/", error=True)
    assert not calls


def test_capture_outage_never_becomes_a_success_on_recheck(desk):
    w, call, requests = desk
    url = "https://weekly.example/unavailable"

    def outage(req):
        requests.append(str(req.url))
        return httpx.Response(503)

    w.service.transport = httpx.MockTransport(outage)
    saved = call("collect_link", url=url)
    assert saved["state"] not in ("completed", "duplicate")
    assert "打开记录" in saved["message"]
    before = list(requests)
    assert before
    (row,) = call("plan_links", text=url)["items"]
    assert row["status"] == "attention" and row["id"] == saved["id"]
    assert row["result"] == saved["message"]
    repeated = call("collect_link", url=url)
    assert repeated["state"] == "attention" and repeated["id"] == saved["id"]
    assert requests == before


def test_example_collection_never_opens_a_real_feed(desk):
    w, call, calls = desk
    w.sample = True
    call("preview_feed", url=URL, error=True)
    call("import_feeds", file="/none.opml", error=True)
    call("follow_feed", url=URL, title="Example", follow=True, error=True)
    item = call("preview_feed", url=EXAMPLE)["items"][0]
    result = call("collect_link", url=item["url"])
    assert "网站入口" in result["message"]
    assert call("preview_feed", url=EXAMPLE)["items"][0]["id"] == result["id"]
    assert not calls
