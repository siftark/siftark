"""One-shot stdio framing and narrowly scoped admission, without a real browser profile."""

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest

from siftark.desktop import bookmark_setup
from siftark.desktop.native_host import HEADER, MAX_PACKET, ORIGIN, serve
from siftark.service import default_config, init_library

PING = {"v": 1, "op": "ping"}
LINK = {"v": 1, "op": "save", "mode": "link", "url": "https://example.org/clip"}
EXT = Path(__file__).resolve().parents[2] / "browser-extension"


def frame(obj):
    payload = json.dumps(obj, ensure_ascii=False).encode()
    return HEADER.pack(len(payload)) + payload


def response(data):
    assert HEADER.unpack(data[:4])[0] == len(data) - 4
    result = json.loads(data[4:])
    assert set(result) == {"v", "status"} and result["v"] == 1
    return result["status"]


def handle(cfg, raw, *, origin=ORIGIN, client="chrome"):
    outgoing = BytesIO()
    serve(BytesIO(raw), outgoing, origin, cfg, client=client)
    return response(outgoing.getvalue())


@pytest.fixture
def cfg(tmp_path):
    result = default_config(tmp_path / "演示库")
    init_library(result)
    return result


def test_chrome_extension_id_and_scope_are_stable():
    manifest = json.loads((EXT / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    extension = "".join(chr(ord("a") + int(nibble, 16)) for nibble in digest)
    assert f"chrome-extension://{extension}/" == ORIGIN
    assert manifest["manifest_version"] == 3 and manifest["incognito"] == "not_allowed"
    assert not manifest.keys() & {"host_permissions", "externally_connectable", "update_url"}
    assert set(manifest["permissions"]) == {
        "alarms",
        "nativeMessaging",
        "contextMenus",
        "storage",
        "activeTab",
        "scripting",
    }
    [content] = manifest["content_scripts"]
    assert content["matches"] == [
        "https://x.com/*",
        "https://twitter.com/*",
        "https://mobile.x.com/*",
        "https://pro.x.com/*",
    ] and not content.get("all_frames")
    for path in [
        *content["js"],
        *manifest["icons"].values(),
        "popup.html",
        manifest["background"]["service_worker"],
    ]:
        assert (EXT / path).is_file()


@pytest.mark.parametrize(
    "origin",
    [
        "",
        ORIGIN + "other",
        ORIGIN.upper(),
        "https://x.com",
        "chrome-extension://not-our-extension/",
    ],
)
def test_only_the_packaged_extension_can_submit(cfg, origin):
    assert handle(cfg, frame(LINK), origin=origin) == "blocked"
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert not db.execute("SELECT * FROM resources").fetchall()


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\x01",
        HEADER.pack(MAX_PACKET + 1),
        HEADER.pack(1) + b"\xff",
        HEADER.pack(0),
        HEADER.pack(8) + b"{}",
        HEADER.pack(3) + b"{a}",
        frame(None),
        frame([]),
        frame({"v": 1, "op": "delete"}),
        frame({**PING, "path": "/tmp/elsewhere"}),
        frame({**LINK, "url": "file:///Users/example/notes.pdf"}),
        frame({**LINK, "url": "http://127.0.0.1/"}),
        frame({**LINK, "url": "https://192.168.1.2/"}),
        frame({**LINK, "url": "http://169.254.169.254/settings"}),
        frame({**LINK, "url": "https://someone:example@example.org/"}),
        frame({**LINK, "url": "https://example.org/?%74oken=dummy"}),
        frame({**LINK, "note": "cookie: synthetic"}),
        frame({**LINK, "tags": ["password=synthetic"]}),
        frame({**LINK, "note": "啊" * 2001}),
        frame({**LINK, "text": "unexpected"}),
        frame({**LINK, "mode": "selection", "text": "a" * 8001}),
        frame({**LINK, "mode": "page", "text": " \t"}),
        frame({**LINK, "mode": "bookmark"}),
        frame({**LINK, "mode": "bookmark_visible", "text": "wrong host"}),
        frame({**LINK, "mode": "post_visible", "url": "https://x.com/a/status/9"}),
        frame({
            **LINK, "mode": "bookmark_visible", "url": "https://x.com/a/status/9", "tags": ["bad"]
        }),
        frame({**LINK, "mode": "bookmark", "url": "https://x.com/a/status/10", "title": "bad"}),
        frame({**LINK, "mode": "bookmark", "url": "https://x.com/a/status/10", "note": "bad"}),
        frame({**LINK, "mode": "bookmark", "url": "https://example.org/a/status/10"}),
        frame({**LINK, "mode": "post", "url": "https://x.com/i/bookmarks"}),
        frame({**LINK, "headers": {"cookie": "dummy"}}),
        frame({**LINK, "root": "elsewhere"}),
        frame({**LINK, "op": "exec"}),
        frame({**LINK, "v": 2}),
    ],
    ids=lambda raw: "packet-" + hashlib.sha256(raw).hexdigest()[:8],
)
def test_malformed_messages_and_private_content_never_enter_library(cfg, raw):
    assert handle(cfg, raw) == "blocked"
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert not db.execute("SELECT * FROM resources").fetchall()
    assert not list(cfg.objects_root.iterdir())


def test_no_catalog_creation_or_migration(tmp_path):
    cfg = default_config(tmp_path / "empty")
    assert handle(cfg, frame(PING)) == "not_ready"
    assert handle(cfg, frame(LINK)) == "not_ready"
    assert not cfg.library_root.exists()
    init_library(cfg)
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.execute("PRAGMA user_version=4")
        assert handle(cfg, frame(PING)) == "not_ready"
        assert handle(cfg, frame(LINK)) == "not_ready"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4


def test_one_shot_subprocess_and_lost_acknowledgement(cfg):
    env = {**os.environ, "CLIP_LIBRARY_ROOT": str(cfg.library_root)}
    msg = {**LINK, "mode": "page", "text": "允许单次响应的正文 🪐", "note": "只属于我"}
    for raw, expected in [
        (frame(PING) + frame(msg), "ready"),
        (frame(msg), "saved"),
        (frame(msg), "exists"),
    ]:
        result = subprocess.run(
            [sys.executable, "-IBu", "-m", "siftark.desktop.native_host", ORIGIN],
            env=env,
            input=raw,
            capture_output=True,
            timeout=25,
            check=True,
        )
        assert not result.stderr and response(result.stdout) == expected
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT text FROM documents").fetchall() == [(msg["text"],)]
        assert db.execute("SELECT body FROM user_notes WHERE kind='note'").fetchall() == [
            (msg["note"],)
        ]

def test_large_body_is_read_across_pipe_buffers_without_starting_model_runtime(cfg):
    text = "一段页面可见文字" * 14_000
    wire = frame({**LINK, "mode": "page", "text": text})
    code = (
        "from siftark.desktop.native_host import main; import sys; main();"
        "assert not {'numpy','fastembed','onnxruntime','webview'} & sys.modules.keys()"
    )
    result = subprocess.run(
        [sys.executable, "-IBu", "-c", code, ORIGIN],
        env={**os.environ, "CLIP_LIBRARY_ROOT": str(cfg.library_root)},
        input=wire,
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert not result.stderr and response(result.stdout) == "saved"
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT sum(length(text)) FROM documents").fetchone()[0] == len(text)


def test_setup_is_local_one_time_and_only_acknowledged_after_the_same_claim(
    cfg, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "profile"))
    receipt = bookmark_setup.receipt_path()
    first = {"v": 1, "op": "claim_bookmarks", "delivery": str(uuid.uuid4())}
    confirm = {**first, "op": "confirm_bookmarks"}
    other = {**first, "delivery": str(uuid.uuid4())}
    assert bookmark_setup.status() is None
    assert handle(cfg, frame(first)) == "no_setup" and not receipt.exists()
    assert handle(cfg, frame({"v": 1, "op": "prepare"})) == "blocked"
    bookmark_setup.prepare()
    bookmark_setup.prepare()
    assert receipt.stat().st_mode & 0o777 == 0o600
    for packet in (confirm, {**first, "delivery": "bad"}, {**first, "x": 1}, {**first, "v": True}):
        assert handle(cfg, frame(packet)) == "blocked"
    assert handle(cfg, frame(first), origin="https://x.com") == "blocked"
    assert handle(cfg, frame(PING)) == "ready"
    assert json.loads(receipt.read_bytes()) == bookmark_setup.PENDING
    assert bookmark_setup.status() == "pending"
    assert handle(cfg, frame(first)) == "enable_visible_bookmarks"
    assert handle(cfg, frame(first)) == "enable_visible_bookmarks"
    assert handle(cfg, frame(other)) == "no_setup"
    assert handle(cfg, frame({**other, "op": "confirm_bookmarks"})) == "blocked"
    assert bookmark_setup.status() == "claimed"
    assert handle(cfg, frame(confirm)) == handle(cfg, frame(confirm)) == "confirmed"
    assert handle(cfg, frame(first)) == "no_setup"
    assert bookmark_setup.status() == "confirmed"
    with pytest.raises(ValueError):
        bookmark_setup.prepare()
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        assert not db.execute("SELECT * FROM resources").fetchall()


def test_only_one_chrome_profile_can_claim_a_pending_setup(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bookmark_setup.prepare()
    packets = [
        frame({"v": 1, "op": "claim_bookmarks", "delivery": str(uuid.uuid4())}) for _ in range(5)
    ]
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda raw: handle(cfg, raw), packets))
    assert sorted(results) == ["enable_visible_bookmarks"] + ["no_setup"] * 4


def test_setup_rejects_symlinks_and_invalid_or_public_files(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bookmark_setup.prepare()
    receipt = bookmark_setup.receipt_path()
    first = frame({"v": 1, "op": "claim_bookmarks", "delivery": str(uuid.uuid4())})
    receipt.chmod(0o644)
    assert handle(cfg, first) == "blocked"
    receipt.chmod(0o600)
    receipt.write_text("malformed")
    assert bookmark_setup.status() == "unavailable"
    assert handle(cfg, first) == "blocked"
    reference = tmp_path / "other"
    receipt.rename(reference)
    receipt.symlink_to(reference)
    assert handle(cfg, first) == "blocked"
    with pytest.raises(ValueError):
        bookmark_setup.prepare()
    assert reference.read_text() == "malformed"


def test_ego_and_chrome_never_share_delivery_or_confirm_each_other(cfg, tmp_path, monkeypatch):
    from siftark.plugins import BrowserClientSpec, Plugin, register_plugin

    register_plugin(
        Plugin(
            name="test-ego-browser-plugin",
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
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bookmark_setup.prepare("ego")
    claim = {"v": 1, "op": "claim_bookmarks", "delivery": str(uuid.uuid4())}
    confirm = frame({**claim, "op": "confirm_bookmarks"})
    assert bookmark_setup.receipt_path("ego") != bookmark_setup.receipt_path("chrome")
    assert bookmark_setup.status() is None
    assert handle(cfg, frame(claim)) == "no_setup"
    assert handle(cfg, frame({**claim, "client": "ego"})) == "blocked"
    assert handle(cfg, frame(claim), origin="", client="ego") == "blocked"
    assert bookmark_setup.status("ego") == "pending"
    assert handle(cfg, frame(claim), client="ego") == "enable_visible_bookmarks"
    assert handle(cfg, confirm) == "no_setup"
    assert bookmark_setup.status("ego") == "claimed"
    assert handle(cfg, confirm, client="ego") == "confirmed"
    assert bookmark_setup.status("ego") == "confirmed"
    bookmark_setup.prepare("chrome")
    assert handle(cfg, frame(claim), client="ego") == "no_setup"
    assert bookmark_setup.status("chrome") == "pending"
    assert handle(cfg, confirm) == "blocked"


def test_capabilities_negotiates_v3_social(cfg):
    assert handle(cfg, frame({"v": 1, "op": "capabilities"})) == "v2"
    assert handle(cfg, frame({"v": 1, "op": "capabilities", "target": "v3"})) == "v3"
    assert handle(cfg, frame({"v": 1, "op": "capabilities", "target": "v3_social"})) == "v3_social"


@pytest.mark.parametrize(
    ("parent_exe", "expected"),
    [
        ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "chrome"),
        ("/Applications/Arc.app/Contents/MacOS/Arc", "arc"),
        (
            "/Applications/Brave Browser.app/Contents/Frameworks/Brave Browser Framework.framework/"
            "Helpers/Brave Browser Helper.app/Contents/MacOS/Brave Browser Helper",
            "brave",
        ),
        ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "edge"),
        ("/Applications/Vivaldi.app/Contents/MacOS/Vivaldi", "vivaldi"),
        ("/Applications/Chromium.app/Contents/MacOS/Chromium", "chromium"),
        ("/usr/bin/python3", None),
        (None, None),
    ],
)
def test_infer_client_from_parent_path_core_browsers(parent_exe, expected):
    from siftark.desktop.native_host import _infer_client_from_parent_path

    assert _infer_client_from_parent_path(parent_exe) == (expected, False)


def test_infer_client_from_parent_path_matches_plugin_browser(monkeypatch):
    from siftark.desktop import native_host
    from siftark.plugins import BrowserClientSpec

    custom = BrowserClientSpec(
        id="custom",
        display_name="Custom Browser",
        app_support_relpath="Acme/Custom Browser",
        launcher_name="custom-host",
    )
    chrome = BrowserClientSpec(
        id="chrome",
        display_name="Chrome",
        app_support_relpath="Google/Chrome",
        launcher_name="host",
    )
    monkeypatch.setattr(
        native_host, "browser_clients", lambda: {"chrome": chrome, "custom": custom}
    )
    assert native_host._infer_client_from_parent_path(
        "/Applications/Custom Browser.app/Contents/Frameworks/Helper.app/Contents/MacOS/Helper"
    ) == ("custom", False)


def test_infer_client_prefers_exact_display_name_and_blocks_ambiguous_setup(
    cfg, tmp_path, monkeypatch
):
    from siftark.desktop import native_host
    from siftark.plugins import BrowserClientSpec

    spec_a = BrowserClientSpec(
        id="orbit_beta",
        display_name="Orbit Beta",
        app_support_relpath="Acme/Orbit",
        launcher_name="host",
    )
    spec_b = BrowserClientSpec(
        id="orbit",
        display_name="Orbit",
        app_support_relpath="Orbit/User Data",
        launcher_name="host",
    )
    monkeypatch.setattr(
        native_host, "browser_clients", lambda: {"orbit_beta": spec_a, "orbit": spec_b}
    )
    # Exact display_name "Orbit" must beat spec_a's trailing dir segment "Orbit".
    assert native_host._infer_client_from_parent_path(
        "/Applications/Orbit.app/Contents/MacOS/Orbit"
    ) == ("orbit", False)

    # Ambiguous directory heuristic fails closed and blocks claim_bookmarks.
    dup_a = BrowserClientSpec(
        id="dup_a",
        display_name="Alpha Browser",
        app_support_relpath="VendorA/Shared",
        launcher_name="host",
    )
    dup_b = BrowserClientSpec(
        id="dup_b",
        display_name="Beta Browser",
        app_support_relpath="VendorB/Shared",
        launcher_name="host",
    )
    monkeypatch.setattr(native_host, "browser_clients", lambda: {"dup_a": dup_a, "dup_b": dup_b})
    assert native_host._infer_client_from_parent_path(
        "/Applications/Shared.app/Contents/MacOS/Shared"
    ) == (None, True)

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bookmark_setup.prepare("chrome")
    claim = {"v": 1, "op": "claim_bookmarks", "delivery": str(uuid.uuid4())}
    outgoing = BytesIO()
    native_host.serve(BytesIO(frame(claim)), outgoing, ORIGIN, cfg, allow_setup=False)
    assert response(outgoing.getvalue()) == "blocked"
    assert bookmark_setup.status("chrome") == "pending"


def test_main_uses_inferred_client_unless_explicitly_passed(cfg, monkeypatch):
    import logging

    from siftark.desktop import native_host

    seen: list[tuple[str, bool]] = []

    def fake_serve(_in, _out, _origin, _cfg, *, client="chrome", allow_setup=True):
        seen.append((client, allow_setup))

    monkeypatch.setattr(logging, "disable", lambda _level: None)
    monkeypatch.setattr(native_host, "serve", fake_serve)
    monkeypatch.setattr(native_host, "default_config", lambda: cfg)
    monkeypatch.setattr(
        native_host,
        "_parent_executable_path",
        lambda: "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    )

    monkeypatch.setattr(sys, "argv", ["native_host", ORIGIN])
    native_host.main()
    monkeypatch.setattr(sys, "argv", ["native_host", "--client", "vivaldi", ORIGIN])
    native_host.main()
    assert seen == [("brave", True), ("vivaldi", True)]


def test_plugin_display_name_collision_with_core_browser_is_rejected(monkeypatch):
    from siftark.plugins import BrowserClientSpec

    colliding = BrowserClientSpec(
        id="brave_beta",
        display_name="Brave",
        app_support_relpath="BraveSoftware/Brave-Beta",
        launcher_name="host",
    )
    monkeypatch.setattr(bookmark_setup, "iter_browser_clients", lambda: (colliding,))
    with pytest.warns(UserWarning, match="brave_beta"):
        assert bookmark_setup.safe_plugin_browser_clients() == []
    assert "brave_beta" not in bookmark_setup.browser_clients()


def test_main_blocks_ambiguous_setup_and_allows_ping(cfg, tmp_path, monkeypatch):
    import logging

    from siftark.desktop import native_host
    from siftark.plugins import BrowserClientSpec

    dup_a = BrowserClientSpec(
        id="dup_a",
        display_name="Alpha Browser",
        app_support_relpath="VendorA/Shared",
        launcher_name="host",
    )
    dup_b = BrowserClientSpec(
        id="dup_b",
        display_name="Beta Browser",
        app_support_relpath="VendorB/Shared",
        launcher_name="host",
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    bookmark_setup.prepare("chrome")
    monkeypatch.setattr(logging, "disable", lambda _level: None)
    monkeypatch.setattr(native_host, "browser_clients", lambda: {"dup_a": dup_a, "dup_b": dup_b})
    monkeypatch.setattr(native_host, "default_config", lambda: cfg)
    monkeypatch.setattr(
        native_host,
        "_parent_executable_path",
        lambda: "/Applications/Shared.app/Contents/MacOS/Shared",
    )
    monkeypatch.setattr(sys, "argv", ["native_host", ORIGIN])

    delivery = str(uuid.uuid4())
    for packet, expected in (
        ({"v": 1, "op": "claim_bookmarks", "delivery": delivery}, "blocked"),
        ({"v": 1, "op": "confirm_bookmarks", "delivery": delivery}, "blocked"),
        (PING, "ready"),
    ):
        class _FakeStdStream:
            def __init__(self, data: bytes = b""):
                self.buffer = BytesIO(data)

        fake_in = _FakeStdStream(frame(packet))
        fake_out = _FakeStdStream()
        monkeypatch.setattr(sys, "stdin", fake_in)
        monkeypatch.setattr(sys, "stdout", fake_out)
        native_host.main()
        assert response(fake_out.buffer.getvalue()) == expected
    assert bookmark_setup.status("chrome") == "pending"
