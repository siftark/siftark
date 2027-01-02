"""v0.2.0 clipper-core tests: v4 statuses, parallel media, code lang, placeholders, browser_link."""

from __future__ import annotations

import io
import json
import plistlib
import sqlite3
import sys
import threading
import time
from contextlib import closing
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from siftark.desktop import bookmark_setup, browser_link, native_host
from siftark.desktop.native_host import HEADER, ORIGIN, serve
from siftark.plugins import PlatformPlugin, Plugin, register_plugin, reset_plugins
from siftark.policy import network
from siftark.service import default_config, init_library, organize
from siftark.service.browser_pages import (
    _block_markdown,
    _prepare_media,
    _replace_placeholder_title,
    save_rich_page_clip,
)
from siftark.service.browser_records import (
    PageTextBlock,
    RichPageClip,
    register_social_bookmark,
    v4_receipt,
)


def _frame(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return HEADER.pack(len(raw)) + raw


def _decode(raw: bytes) -> dict:
    assert HEADER.unpack(raw[:4])[0] == len(raw) - 4
    return json.loads(raw[4:])


def _send(cfg, obj: dict) -> dict:
    out = BytesIO()
    serve(BytesIO(_frame(obj)), out, ORIGIN, cfg)
    return _decode(out.getvalue())


def _png_bytes(color: tuple[int, int, int] = (20, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])
    c = default_config(tmp_path / "vault")
    init_library(c)
    return c


def test_v4_receipt_preserves_all_distinct_statuses(cfg):
    # Direct _V4_STATUS_MAP parity check.
    for st in (
        "saved",
        "updated",
        "excerpt",
        "linked",
        "file_registered",
        "exists",
        "kept",
        "annotated",
        "not_ready",
        "retry",
        "needs_content",
        "blocked",
        "removed",
    ):
        assert v4_receipt(st, saved_as="page_rich")["status"] == st

    # End-to-end through native_host.serve with v=4 wrapper:
    # 1. linked
    r_link = _send(cfg, {"v": 4, "op": "save", "mode": "link", "url": "https://example.org/a"})
    assert r_link["status"] == "linked" and r_link["saved_as"] == "link"

    # 2. file_registered
    r_file = _send(
        cfg, {"v": 4, "op": "save", "mode": "link", "url": "https://example.org/doc.pdf"}
    )
    assert r_file["status"] == "file_registered" and r_file["saved_as"] == "link"

    # 3. excerpt
    r_sel = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "selection",
            "url": "https://example.org/sel",
            "title": "Sel",
            "text": "Important quote",
        },
    )
    assert r_sel["status"] == "excerpt" and r_sel["saved_as"] == "selection"

    # 4. updated
    r_p1 = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/article",
            "title": "V1",
            "blocks": [{"type": "paragraph", "text": "Body version 1"}],
        },
    )
    assert r_p1["status"] == "saved"
    r_p2 = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/article",
            "title": "V2",
            "blocks": [{"type": "paragraph", "text": "Body version 2"}],
        },
    )
    assert r_p2["status"] == "updated"

    # 5. removed (NEVER collapsed to blocked!)
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.row_factory = sqlite3.Row
        rid = db.execute(
            "SELECT resource_id FROM resources WHERE native_id=?",
            ("https://example.org/article",),
        ).fetchone()[0]
        organize.soft_remove(db, rid)
        db.commit()
    r_rem = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/article",
            "title": "V3",
            "blocks": [{"type": "paragraph", "text": "Body version 3"}],
        },
    )
    assert r_rem["status"] == "removed"

    # 6. kept (NEVER collapsed to exists!)
    r_x1 = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "bookmark_rich",
            "scope": "detail",
            "url": "https://x.com/alice/status/777001",
            "main": {
                "id": "777001",
                "handle": "alice",
                "text": "Full long body from detail page",
            },
        },
    )
    assert r_x1["status"] == "saved"
    r_x2 = _send(
        cfg,
        {
            "v": 4,
            "op": "save",
            "mode": "bookmark_rich",
            "scope": "card",
            "url": "https://x.com/alice/status/777001",
            "main": {"id": "777001", "handle": "alice", "text": "Short card"},
        },
    )
    assert r_x2["status"] == "kept"


def test_page_text_block_language_validation_and_fenced_markdown(cfg):
    blk = PageTextBlock(type="code", text="fn main() {}", language="Rust")
    assert blk.language == "rust"
    assert _block_markdown(blk) == "```rust\nfn main() {}\n```"
    assert _block_markdown(PageTextBlock(type="code", text="plain")) == "```\nplain\n```"

    with pytest.raises(ValueError, match="language only allowed on code"):
        PageTextBlock(type="paragraph", text="hello", language="python")
    with pytest.raises(ValueError, match="invalid code language"):
        PageTextBlock(type="code", text="x=1", language="python\n```evil")

    # End-to-end save_rich_page_clip emits ```python fence and still redacts credentials in code.
    clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/code-doc",
            "title": "Code Doc",
            "blocks": [
                {"type": "code", "text": "print('hi') # token=SECRET_VAL", "language": "Python"}
            ],
        }
    )
    assert save_rich_page_clip(cfg, clip) == "saved"
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        rid, path = db.execute(
            "SELECT c.resource_id, a.path FROM captures c "
            "JOIN artifacts a USING(capture_id) WHERE a.kind='source_text'"
        ).fetchone()
    md = (cfg.objects_root / rid / path).read_text(encoding="utf-8")
    assert "```python\n" in md
    assert "SECRET_VAL" not in md
    assert "<redacted>" in md


def test_prepare_media_parallel_fetch_url_dedup_and_shared_budget(cfg):
    from siftark.policy import NetworkGuard, load_policy

    png = _png_bytes()
    active_workers = 0
    max_concurrent = 0
    seen_urls: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4, timeout=3.0)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_workers, max_concurrent
        with lock:
            seen_urls.append(str(request.url))
            active_workers += 1
            max_concurrent = max(max_concurrent, active_workers)
        try:
            # First 4 unique URLs rendezvous to prove true parallel execution!
            if str(request.url).endswith(("/1.png", "/2.png", "/3.png", "/4.png")):
                barrier.wait()
            time.sleep(0.02)
            return httpx.Response(200, headers={"content-type": "image/png"}, content=png)
        finally:
            with lock:
                active_workers -= 1

    # 6 items with 4 unique URLs (ordinals 5 & 6 duplicate 1.png & 2.png).
    clip = RichPageClip.model_validate(
        {
            "v": 3,
            "op": "save",
            "mode": "page_rich",
            "url": "https://example.org/gallery",
            "title": "Gallery",
            "blocks": [{"type": "paragraph", "text": "Pics"}],
            "media": [
                {"ordinal": 1, "role": "remote_image", "url": "https://cdn.example.org/1.png"},
                {"ordinal": 2, "role": "remote_image", "url": "https://cdn.example.org/2.png"},
                {"ordinal": 3, "role": "remote_image", "url": "https://cdn.example.org/3.png"},
                {"ordinal": 4, "role": "remote_image", "url": "https://cdn.example.org/4.png"},
                {"ordinal": 5, "role": "remote_image", "url": "https://cdn.example.org/1.png"},
                {"ordinal": 6, "role": "remote_image", "url": "https://cdn.example.org/2.png"},
            ],
        }
    )
    policy = load_policy(cfg.policy_path)
    saved, failures = _prepare_media(
        clip,
        guard=NetworkGuard(policy),
        transport=httpx.MockTransport(handler),
    )
    assert failures == []
    assert len(saved) == 6
    assert len(seen_urls) == 4, f"expected URL dedup (4 requests), got {len(seen_urls)}"
    assert max_concurrent >= 4, f"expected parallel fetch >= 4 workers, got {max_concurrent}"


def test_generic_plugin_placeholder_title_replacement(cfg):
    reset_plugins()
    try:
        register_plugin(
            Plugin(
                name="demo-social-plugin",
                platforms=(
                    PlatformPlugin(
                        id="demo_social",
                        label="示例社区",
                        source_kind="demo_social",
                        client_required_bookmark=True,
                    ),
                ),
            )
        )
        with closing(sqlite3.connect(cfg.catalog_path)) as db:
            db.row_factory = sqlite3.Row
            # 1. Plugin bookmark default title ("示例社区书签") gets replaced by real title.
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
                "VALUES ('r1','demo_social','https://demo.example/1','article',NULL)"
            )
            register_social_bookmark(
                db, "r1", "https://demo.example/1", platform="demo_social"
            )
            assert (
                db.execute("SELECT title FROM resources WHERE resource_id='r1'").fetchone()[0]
                == "示例社区书签"
            )
            _replace_placeholder_title(db, "r1", "真实文章标题")
            assert (
                db.execute("SELECT title FROM resources WHERE resource_id='r1'").fetchone()[0]
                == "真实文章标题"
            )

            # 2. Plugin note/work placeholder ("示例社区笔记") gets replaced.
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
                "VALUES ('r2','demo_social','https://demo.example/2','article','示例社区笔记')"
            )
            _replace_placeholder_title(db, "r2", "真正标题")
            assert (
                db.execute("SELECT title FROM resources WHERE resource_id='r2'").fetchone()[0]
                == "真正标题"
            )

            # 3. Genuine non-placeholder title is preserved untouched.
            db.execute(
                "INSERT INTO resources(resource_id,platform,native_id,content_type,title) "
                "VALUES ('r3','demo_social','https://demo.example/3','article','用户自定义标题')"
            )
            _replace_placeholder_title(db, "r3", "新标题")
            assert (
                db.execute("SELECT title FROM resources WHERE resource_id='r3'").fetchone()[0]
                == "用户自定义标题"
            )
    finally:
        reset_plugins()


def test_native_host_rejects_unknown_legacy_flag_and_keeps_generic_client(cfg, monkeypatch):
    import logging

    seen: list[tuple[str, str]] = []

    def fake_serve(_in, _out, origin, _cfg, *, client="chrome", **_kwargs):
        seen.append((client, origin))

    monkeypatch.setattr(logging, "disable", lambda _level: None)
    monkeypatch.setattr(native_host, "serve", fake_serve)
    monkeypatch.setattr(native_host, "default_config", lambda: cfg)
    monkeypatch.setattr(native_host, "_parent_executable_path", lambda: None)

    # Unknown legacy flags are NOT recognized as special flags; passing one leaves origin empty!
    legacy_flag = "--" + "e" + "go"
    monkeypatch.setattr(sys, "argv", ["native_host", legacy_flag, ORIGIN])
    native_host.main()
    assert seen[-1] == ("chrome", "")

    # Generic --client <id> works cleanly.
    monkeypatch.setattr(sys, "argv", ["native_host", "--client", "brave", ORIGIN])
    native_host.main()
    assert seen[-1] == ("brave", ORIGIN)


def test_browser_link_same_version_rebuild_stale_origin_missing_binary_and_linux_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(browser_link.sys, "platform", "darwin")

    bundle = tmp_path / "Siftark.app"
    resources = bundle / "Contents/Resources"
    host = resources / "browser/host"
    host.parent.mkdir(parents=True)
    host.write_text("#!/bin/sh\n", encoding="utf-8")
    host.chmod(0o700)
    ext = host.parent / "extension"
    ext.mkdir()
    (ext / "manifest.json").write_text('{"version":"0.2.0"}', encoding="utf-8")
    (ext / "popup.js").write_text("// build 1", encoding="utf-8")
    binary = resources / "runtime/bin/python3"
    binary.parent.mkdir(parents=True)
    binary.write_text("", encoding="utf-8")
    (resources.parent / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "app.siftark.desktop",
                "CFBundleShortVersionString": "0.2.0",
            }
        )
    )
    monkeypatch.setattr(browser_link.sys, "executable", str(binary))

    cfg = default_config(tmp_path / "vault")
    link = browser_link.installed_link(cfg, client="chrome")
    assert link is not None and link.state() == "available"
    browser_link.register_local(cfg, client="chrome")
    assert link.state() == "registered"
    assert browser_link.browser_host_status()["chrome"] == "registered"

    # 1. Same-version rebuild updates bundled extension -> state() becomes "moved".
    #    reconnect=False refuses; reconnect=True atomically syncs managed unpacked dir!
    (ext / "popup.js").write_text("// build 2 updated", encoding="utf-8")
    assert link.state() == "moved"
    with pytest.raises(browser_link.RegistrationError):
        link.register(reconnect=False)
    link.register(reconnect=True)
    assert link.state() == "registered"
    assert (link.extension / "popup.js").read_text(encoding="utf-8") == "// build 2 updated"

    # 2. Stale Siftark manifest with previous extension origin -> "moved" & reconnectable.
    stale_origin = "chrome-extension://" + ("a" * 32) + "/"
    stale_manifest = {**link.expected, "allowed_origins": [stale_origin]}
    link.manifest.write_text(json.dumps(stale_manifest), encoding="utf-8")
    assert link.state() == "moved"
    link.register(reconnect=True)
    assert link.state() == "registered"
    assert json.loads(link.manifest.read_text(encoding="utf-8"))["allowed_origins"] == [ORIGIN]

    # 3. Missing or non-executable host binary fails _manifest_looks_registered.
    host.chmod(0o644)
    assert browser_link.browser_host_status()["chrome"] == "conflict"
    host.chmod(0o700)
    assert browser_link.browser_host_status()["chrome"] == "registered"
    host.unlink()
    assert browser_link.browser_host_status()["chrome"] == "conflict"

    # 4. Linux browser_host_status() probes ~/.config/<browser>/NativeMessagingHosts.
    monkeypatch.setattr(browser_link.sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    linux_host = tmp_path / "linux-bin/host"
    linux_host.parent.mkdir(parents=True)
    linux_host.write_text("#!/bin/sh\n", encoding="utf-8")
    linux_host.chmod(0o755)
    chrome_nmh = home / ".config/google-chrome/NativeMessagingHosts"
    chrome_nmh.mkdir(parents=True)
    (chrome_nmh / f"{browser_link.HOST_NAME}.json").write_text(
        json.dumps(
            {
                "name": browser_link.HOST_NAME,
                "description": "Siftark Native Messaging Host",
                "path": str(linux_host),
                "type": "stdio",
                "allowed_origins": [ORIGIN],
            }
        ),
        encoding="utf-8",
    )
    (home / ".config/BraveSoftware/Brave-Browser").mkdir(parents=True)
    (home / ".config/vivaldi").mkdir(parents=True)
    linux_status = browser_link.browser_host_status()
    assert linux_status["chrome"] == "registered"
    assert linux_status["brave"] == "detected"
    assert linux_status["vivaldi"] == "detected"
    assert linux_status["chromium"] == "not_installed"
    assert linux_status["edge"] == "not_installed"
    assert linux_status["arc"] == "not_installed"


def test_bookmark_setup_receipt_path_aligns_with_custom_host_name_and_os(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(bookmark_setup.sys, "platform", "darwin")

    default_path = bookmark_setup.receipt_path("chrome")
    assert default_path == (
        home / "Library/Application Support/Siftark/Chrome/x-bookmarks-setup.json"
    ).resolve(strict=False)

    custom_host = "com.acme.vault.clipper"
    custom_path = bookmark_setup.receipt_path("chrome", host_name=custom_host)
    assert custom_path == (
        home / "Library/Application Support" / custom_host / "Chrome/x-bookmarks-setup.json"
    ).resolve(strict=False)

    # Linux uses XDG_CONFIG_HOME / ~/.config and lowercased "siftark" or custom host_name.
    monkeypatch.setattr(bookmark_setup.sys, "platform", "linux")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert bookmark_setup.receipt_path("chrome") == (
        home / ".config/siftark/Chrome/x-bookmarks-setup.json"
    ).resolve(strict=False)
    assert bookmark_setup.receipt_path("chrome", host_name=custom_host) == (
        home / ".config" / custom_host / "Chrome/x-bookmarks-setup.json"
    ).resolve(strict=False)

    xdg = tmp_path / "xdg-cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    assert bookmark_setup.receipt_path("chrome") == (
        xdg / "siftark/Chrome/x-bookmarks-setup.json"
    ).resolve(strict=False)
