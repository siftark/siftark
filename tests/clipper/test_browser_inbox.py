"""The browser never receives the trusted desktop configuration commands."""

import json
import os
import plistlib
from contextlib import closing

import httpx
import pytest

from siftark.application.workspace import Workspace
from siftark.catalog import connect
from siftark.desktop import browser_link
from siftark.desktop.bridge import Request, respond
from siftark.desktop.browser_link import BrowserLink, RegistrationError
from siftark.desktop.native_host import HOST_NAME, ORIGIN
from siftark.policy import network
from siftark.service import ClipService, default_config, organize
from siftark.service.browser_clips import Clip, save_clip


def test_inbox_routes_to_actual_capture_and_excludes_removed(tmp_path, monkeypatch):
    cfg = default_config(tmp_path / "library")
    workspace = Workspace(ClipService(cfg), sample=True)
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])

    def call(op="browser_inbox", **args):
        reply = respond(workspace, Request(id=1, op=op, args=args))
        assert "error" not in reply, reply
        return reply["data"]

    try:
        start = call()
        assert start["state"] == "sample" and start["extension"] is None
        assert start["client"] == "chrome" and call(client="arc")["client"] == "arc"
        assert [c["id"] for c in start["clients"]][:6] == [
            "chrome",
            "arc",
            "brave",
            "edge",
            "vivaldi",
            "chromium",
        ]
        for op in ("browser_inbox", "register_browser"):
            for args in ({"client": "../other"}, {"client": "chrome", "path": "x"}):
                assert "error" in respond(workspace, Request(id=3, op=op, args=args))
        for name in ("arc", "chrome"):
            result = respond(workspace, Request(id=3, op="register_browser", args={"client": name}))
            assert "error" in result
        assert start["counts"] == {"all": 0, "bookmarks": 0, "waiting": 0}
        for mode, url, text in [
            ("link", "https://example.org/file.pdf", ""),
            ("selection", "https://example.org/3", "网页上选择的内容"),
            ("bookmark", "https://x.com/owner/status/8", ""),
            ("page", "https://x.com/guest/status/77", "点开网页后保留的文字"),
        ]:
            save_clip(
                cfg,
                Clip(v=1, op="save", mode=mode, url=url, text=text),
                transport=httpx.MockTransport(lambda _: httpx.Response(403)),
            )
        assert call()["counts"] == {"all": 4, "bookmarks": 1, "waiting": 1}
        assert {r["label"] for r in call()["list"]["items"]} == {
            "文件链接",
            "选段",
            "待补正文",
            "网页正文",
        }
        [bookmark] = call(section="bookmarks")["list"]["items"]
        assert bookmark["waiting"] and "@owner" in bookmark["title"]
        assert call(section="waiting")["list"]["items"] == [bookmark]
        result = call(
            "article",
            rid=bookmark["target"]["id"],
            capture=bookmark["target"]["capture"],
            doc=None,
            cursor=None,
        )
        assert result["url"] == "https://x.com/owner/status/8" and not result["readable"]
        save_clip(cfg, Clip(v=1, op="save", mode="page", url=result["url"], text="手动剪藏原帖"))
        assert call()["counts"] == {"all": 4, "bookmarks": 1, "waiting": 0}
        [filled] = call(section="bookmarks")["list"]["items"]
        assert filled["target"]["capture"] != bookmark["target"]["capture"]
        assert filled["label"] == "网页正文"
        with closing(connect(cfg.catalog_path)) as db:
            organize.soft_remove(db, filled["target"]["id"])
        assert call(page=2)["counts"] == {"all": 3, "bookmarks": 0, "waiting": 0}
        assert call(page=2)["list"]["page"] == 1
        assert "error" in respond(workspace, Request(id=2, op="register_chrome", args={}))
        for args in [{"path": str(tmp_path)}, {"root": "/tmp"}, {"reconnect": 1}]:
            reply = respond(workspace, Request(id=3, op="register_chrome", args=args))
            assert "error" in reply
    finally:
        workspace.close()


def fake_bundle(tmp_path):
    bundle = tmp_path / "Siftark.app"
    resources = bundle / "Contents/Resources"
    host = resources / "browser/host"
    host.parent.mkdir(parents=True)
    host.write_text("fixture host")
    host.chmod(0o700)
    extension = host.parent / "extension"
    extension.mkdir()
    (extension / "manifest.json").write_text('{"name":"demo"}')
    (extension / "background.js").write_text("/* bundled script */")
    binary = resources / "runtime/bin/python3"
    binary.parent.mkdir(parents=True)
    binary.write_text("no executable code")
    stamp = resources.parent / "Info.plist"
    stamp.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "app.siftark.desktop",
                "CFBundleShortVersionString": "0.4.0",
            }
        )
    )
    return host, binary


def test_scope_and_safe_setup_after_moving_signed_app(tmp_path, monkeypatch):
    home = tmp_path / "isolated"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(browser_link.sys, "platform", "darwin")
    cfg = default_config(home / "Documents/Siftark Library")
    host, binary = fake_bundle(tmp_path)
    monkeypatch.setattr(browser_link.sys, "executable", str(binary))
    assert not browser_link.installed_link(cfg, sample=True)
    # Custom library roots are allowed for OSS users!
    assert browser_link.installed_link(default_config(tmp_path / "custom")) is not None
    link = browser_link.installed_link(cfg)
    assert link and link.state() == "available" and not cfg.library_root.exists()
    browser_link.register_local(cfg)
    assert link.state() == "registered"
    assert link.manifest.name == HOST_NAME + ".json" and link.manifest.is_relative_to(home)
    assert json.loads(link.manifest.read_text()) == {
        "name": HOST_NAME,
        "type": "stdio",
        "path": str(host),
        "description": "Siftark Native Messaging Host",
        "allowed_origins": [ORIGIN],
    }
    assert link.manifest.stat().st_mode & 0o777 == 0o600
    assert (link.extension / "manifest.json").is_file()
    assert link.extension.is_relative_to(home) and not cfg.library_root.exists()
    before = link.manifest.stat()
    link.register()
    assert os.path.samestat(before, link.manifest.stat())
    new_host, _ = fake_bundle(tmp_path / "new")
    moved = BrowserLink(new_host, link.extension, link.manifest)
    assert moved.state() == "moved"
    with pytest.raises(RegistrationError):
        moved.register()
    assert link.state() == "registered"
    moved.register(reconnect=True)
    assert moved.state() == "registered"
    assert json.loads(link.manifest.read_text())["path"] == str(new_host)


@pytest.mark.parametrize("foreign", ["symlink", "unknown", "malformed", "directory", "wildcard"])
def test_do_not_replace_unrelated_or_broken_chrome_registration(tmp_path, foreign):
    host, _ = fake_bundle(tmp_path)
    path = tmp_path / "Chrome" / (HOST_NAME + ".json")
    path.parent.mkdir()
    link = BrowserLink(host, tmp_path / "extension", path)
    marker = tmp_path / "protected"
    marker.write_text("keep me")
    if foreign == "symlink":
        path.symlink_to(marker)
    elif foreign == "directory":
        path.mkdir()
    elif foreign == "wildcard":
        path.write_text(json.dumps({**link.expected, "allowed_origins": ["*"]}))
    else:
        path.write_text("not-json" if foreign == "malformed" else '{"name":"other"}')
    previous = path.lstat()
    assert link.state() == "conflict"
    with pytest.raises(RegistrationError):
        link.register(reconnect=True)
    assert os.path.samestat(previous, path.lstat())
    assert marker.read_text() == "keep me" and not link.extension.exists()


def test_edited_extension_never_overwritten(tmp_path):
    host, _ = fake_bundle(tmp_path)
    extension = tmp_path / "extension"
    extension.mkdir()
    (extension / "manifest.json").write_text("another extension")
    link = BrowserLink(host, extension, tmp_path / "host.json")
    with pytest.raises(RegistrationError):
        link.register()
    assert not link.manifest.exists()
    assert (extension / "manifest.json").read_text() == "another extension"


def test_retry_is_a_single_explicit_public_read_and_keeps_first_accepted_capture(
    tmp_path, monkeypatch
):
    cfg = default_config(tmp_path / "books")
    url = "https://x.com/walk/status/707"
    calls = []
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])

    def respond_post(request):
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(403)
        return httpx.Response(
            200,
            json={
                "type": "rich",
                "provider_name": "X",
                "author_url": "https://x.com/walk",
                "url": url,
                "html": '<blockquote class="twitter-tweet"><p>可以重新阅读了</p>'
                f'<a href="{url}">x</a></blockquote>',
            },
        )

    mock = httpx.MockTransport(respond_post)
    workspace = Workspace(ClipService(cfg, transport=mock))
    try:
        assert (
            save_clip(cfg, Clip(v=1, op="save", mode="bookmark", url=url), transport=mock)
            == "needs_content"
        )
        info = respond(workspace, Request(id=1, op="browser_inbox", args={}))["data"]
        pending = info["list"]["items"][0]
        rid = pending["target"]["id"]
        article = respond(
            workspace,
            Request(
                id=2,
                op="article",
                args={
                    "rid": rid,
                    "capture": pending["target"]["capture"],
                    "doc": None,
                    "cursor": None,
                },
            ),
        )["data"]
        assert article["action"] == "retry_public_post" and article["title"] == "@walk · 帖子 707"
        action = Request(id=3, op="retry_public_post", args={"rid": rid})
        assert respond(workspace, action)["data"]["id"] == rid
        assert "error" in respond(workspace, action)
        assert calls == ["publish.x.com", "publish.x.com"]
        assert respond(workspace, Request(id=4, op="browser_inbox", args={}))["data"]["counts"] == {
            "all": 1,
            "bookmarks": 1,
            "waiting": 0,
        }
        with closing(connect(cfg.catalog_path)) as db:
            assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
            assert [r[0] for r in db.execute("SELECT kind FROM jobs")] == ["index"]
            assert not db.execute("SELECT * FROM llm_requests").fetchall()
    finally:
        workspace.close()

def test_readable_browser_article_stays_selected_after_newer_link(tmp_path):
    cfg = default_config(tmp_path / "mixed")
    workspace = Workspace(ClipService(cfg), sample=True)
    try:
        assert save_clip(
            cfg,
            Clip(v=1, op="save", mode="page", url="https://example.org/news", text="一篇可读文章"),
        ) == "saved"
        with closing(connect(cfg.catalog_path)) as db:
            [source] = db.execute("SELECT * FROM captures")
            db.execute(
                """INSERT INTO captures(capture_id, resource_id, submitted_url, captured_at,
                   access_state, adapter, adapter_revision, coverage_mode, coverage_complete, dir)
                   VALUES ('new_link', ?, ?, '2099-01-01T00:00:00Z', 'client_required',
                           'another_source','1','metadata_only',0,'')""",
                (source["resource_id"], source["submitted_url"]),
            )
            db.commit()
        inbox = respond(workspace, Request(id=1, op="browser_inbox", args={}))["data"]
        assert inbox["counts"] == {"all": 1, "bookmarks": 0, "waiting": 0}
        [article] = inbox["list"]["items"]
        assert article["target"]["capture"] == source["capture_id"]
        assert article["label"] == "网页正文"
    finally:
        workspace.close()


def test_ego_registration_selects_its_own_launcher_and_rejects_foreign_targets(
    tmp_path, monkeypatch
):
    from siftark.plugins import BrowserClientSpec, Plugin, register_plugin

    register_plugin(
        Plugin(
            name="test-custom-browser",
            browsers=(
                BrowserClientSpec(
                    id="ego",
                    display_name="Custom Browser",
                    app_support_relpath="DemoCorp/CustomBrowser",
                    launcher_name="ego-host",
                    preferred=True,
                ),
            ),
        )
    )
    home = tmp_path / "isolated"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(browser_link.sys, "platform", "darwin")
    cfg = default_config(home / "Documents/Siftark Library")
    host, binary = fake_bundle(tmp_path)
    monkeypatch.setattr(browser_link.sys, "executable", str(binary))
    assert browser_link.preferred_client() == "chrome"
    assert not browser_link.installed_link(cfg, client="ego")
    ego_host = host.with_name("ego-host")
    ego_host.write_text("fixture ego host")
    ego_host.chmod(0o700)
    assert not browser_link.installed_link(cfg, client="ego", sample=True)
    ego = browser_link.installed_link(cfg, client="ego")
    chrome = browser_link.installed_link(cfg)
    support = home / "Library/Application Support"
    assert ego.manifest == (
        support / "DemoCorp/CustomBrowser/NativeMessagingHosts" / (HOST_NAME + ".json")
    )
    assert chrome.manifest == support / "Google/Chrome/NativeMessagingHosts" / (HOST_NAME + ".json")
    chrome.register()
    before = chrome.manifest.read_bytes()
    assert "Custom Browser" in browser_link.register_local(cfg, client="ego")["message"]
    assert ego.state() == chrome.state() == "registered"
    assert ego.host == ego_host and ego.extension != chrome.extension
    assert ego.manifest.stat().st_mode & 0o777 == 0o600
    assert json.loads(ego.manifest.read_bytes())["allowed_origins"] == [ORIGIN]
    assert browser_link.preferred_client() == "ego"
    assert chrome.manifest.read_bytes() == before and not cfg.library_root.exists()
    ego.manifest.write_bytes(before)
    assert ego.state() == "conflict"
    with pytest.raises(RegistrationError):
        ego.register(reconnect=True)
    assert ego.manifest.read_bytes() == before
