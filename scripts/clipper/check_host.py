"""Check the signed browser hosts and its reader in a fresh, guarded macOS home."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

from siftark.desktop import bookmark_setup
from siftark.desktop.browser_link import installed_link
from siftark.desktop.native_host import HEADER, ORIGIN
from siftark.service import default_config, init_library

POST = "https://x.com/yetone/status/2136487969930530822"
LOCAL = "https://x.com/fixture/status/400001"
PAGE = "https://example.org/clipper/sample"
LINE = "白鹭从芦苇荡飞起，落在对岸的湿地。"
RUNTIME = Path(sys.executable).resolve()


def verify():
    home = Path.home().resolve()
    cfg = default_config()
    if (
        sys.platform != "darwin"
        or not home.name.startswith("clip-host-")
        or home.parent != Path(tempfile.gettempdir()).resolve()
        or Path.cwd().resolve() != home
        or cfg.library_root.resolve() != home / "Documents/Siftark Library"
        or cfg.library_root.exists()
        or any(home.iterdir())
        or sys.argv[1:] not in ([], ["--public-post"])
    ):
        raise SystemExit("Use the guarded CLI verifier, never the user's home or library.")
    public = bool(sys.argv[1:])
    link = installed_link(cfg, client="chrome")
    arc = installed_link(cfg, client="arc")
    assert link and arc and link.manifest != arc.manifest
    support = home / "Library/Application Support"
    assert link.manifest.parent.resolve() == support / "Google/Chrome/NativeMessagingHosts"
    assert arc.state() == "available"
    # macOS may report /var/... for TMPDIR, while cwd resolves to /private/var/...
    assert link.manifest.resolve().is_relative_to(home)
    assert link.state() == "available"
    # An installed app has no sibling unpacked extension. Registration copies
    # the signed extension to this temporary user's versioned support directory.
    if not link.same_extension():
        assert link.extension.resolve().is_relative_to(support / "Siftark/Chrome")
        assert not link.extension.exists()
    for _ in range(2):
        subprocess.run(
            [RUNTIME, "-IB", "-m", "siftark.desktop.browser_link", "--register-chrome"],
            check=True,
            capture_output=True,
            timeout=20,
        )
        assert link.state() == "registered" and link.same_extension()
    manifest = json.loads(link.manifest.read_text())
    assert manifest == link.expected and manifest["allowed_origins"] == [ORIGIN]
    assert link.host == RUNTIME.parents[2] / "browser/host"
    assert not arc.manifest.exists()

    received = []

    def send(mode=None, url=None, *, origin=ORIGIN, launcher=manifest["path"], **args):
        if mode in ("claim_bookmarks", "confirm_bookmarks"):
            request = {"v": 1, "op": mode, **args}
        elif mode:
            request = {"v": 1, "op": "save", "mode": mode, "url": url, **args}
        else:
            request = {"v": 1, "op": "ping"}
        body = json.dumps(request, ensure_ascii=False).encode()
        # The shipped launcher must ignore any inherited library override.
        result = subprocess.run(
            [launcher, origin],
            input=HEADER.pack(len(body)) + body,
            capture_output=True,
            check=True,
            timeout=45,
            env={**os.environ, "CLIP_LIBRARY_ROOT": str(home / "incorrect-target")},
        )
        assert not result.stderr and not (home / "incorrect-target").exists()
        assert HEADER.unpack(result.stdout[:4])[0] == len(result.stdout) - 4
        reply = json.loads(result.stdout[4:])
        assert set(reply) == {"v", "status"} and reply["v"] == 1
        received.append([mode or "ping", reply["status"]])
        return reply["status"]

    assert send() == "not_ready" and not cfg.catalog_path.exists()
    init_library(cfg)
    policy = cfg.policy_path.read_bytes()
    assert send(origin="chrome-extension://invalid/") == "blocked"
    assert send() == "ready"
    assert bookmark_setup.receipt_path("chrome").resolve().is_relative_to(home)
    delivery = str(uuid.uuid4())
    assert send("claim_bookmarks", delivery=delivery) == "no_setup"
    subprocess.run(
        [RUNTIME, "-IB", "-m", "siftark.desktop.browser_link", "--prepare-x-bookmarks"],
        check=True,
        capture_output=True,
        timeout=20,
    )
    assert bookmark_setup.status("chrome") == "pending"
    assert send("claim_bookmarks", delivery=delivery) == "enable_visible_bookmarks"
    assert bookmark_setup.status("chrome") == "claimed"
    assert send("confirm_bookmarks", delivery=delivery) == "confirmed"
    assert send("claim_bookmarks", delivery=str(uuid.uuid4())) == "no_setup"
    assert bookmark_setup.status("chrome") == "confirmed"
    assert (
        send("page", PAGE, text=LINE, title="沿河笔记", note="个人想法", tags=["自然"]) == "saved"
    )
    assert send("selection", PAGE, text="芦苇荡") == "excerpt"
    assert send("bookmark_visible", LOCAL, text="已展开的帖子文字") == "saved"
    assert send("bookmark_visible", LOCAL, text="已展开的帖子文字") == "exists"
    assert arc.host == RUNTIME.parents[2] / "browser/host"
    assert send(launcher=arc.host) == "ready"
    assert (
        send("bookmark_visible", LOCAL, launcher=arc.host, text="已展开的帖子文字") == "exists"
    )
    if public:
        assert send("bookmark", POST) == "saved"
        assert send("bookmark", POST) == "exists"
    count = 2 + int(public)
    receipt = {
        "isolated_home": True,
        "shipped_executable": "Contents/Resources/browser/host",
        "chrome_ping_and_dedup": True,
        "arc_unchanged": not arc.manifest.exists() and bookmark_setup.status("arc") is None,
        "same_extension": True,
        "chrome_origin": ORIGIN,
        "host_replies": received,
        "no_desktop_client_launched": True,
    }
    with closing(sqlite3.connect(cfg.catalog_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == count
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == count
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == count
        assert db.execute("SELECT DISTINCT kind FROM jobs").fetchall() == [("index",)]
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        assert not db.execute("PRAGMA foreign_key_check").fetchall()

        with subprocess.Popen(
            [RUNTIME, "-IBu", "-m", "siftark.desktop.bridge", "--root", cfg.library_root],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as reader:
            assert reader.stdin and reader.stdout
            seq = 0

            def call(op, **args):
                nonlocal seq
                seq += 1
                msg = {"id": seq, "op": op, "args": args}
                print(json.dumps(msg), file=reader.stdin, flush=True)
                reply = json.loads(reader.stdout.readline())
                assert reply["id"] == seq and "data" in reply, (op, reply.get("error"))
                return reply["data"]

            inbox = call("browser_inbox")
            assert inbox["state"] == "registered" and inbox["client"] == "chrome"
            alternate = call("browser_inbox", client="arc")
            assert alternate["state"] == "available" and alternate["bookmark_setup"] is None
            assert alternate["list"] == inbox["list"]
            assert inbox["bookmark_setup"] == "confirmed"
            receipt["fixture_setup"] = inbox["bookmark_setup"]
            assert inbox["counts"] == {"all": count, "bookmarks": count - 1, "waiting": 0}
            receipt["inbox"] = inbox["counts"]
            assert call("shelf", section="all", page=1, topic=None)["total"] == count
            for item in inbox["list"]["items"]:
                target = item["target"]
                article = call(
                    "article", rid=target["id"], capture=target["capture"], doc=None, cursor=None
                )
                assert article["readable"] and article["capture"] == target["capture"]
                text = "".join(d["text"] for d in article["docs"])
                assert "个人想法" not in text
                if article["url"] == POST:
                    assert item["bookmark"] and article["post_author"] == "@yetone" and text
                    receipt["public_post"] = {
                        "permalink": POST,
                        "author": "@yetone",
                        "source_chars": len(text),
                    }
                elif article["url"] == LOCAL:
                    assert item["bookmark"] and text == "已展开的帖子文字"
                else:
                    assert article["url"] == PAGE and not item["bookmark"] and text == LINE
                    assert "自然" in article["tags"]
                    assert {r["body"] for r in article["notes"]} == {"个人想法", "芦苇荡"}
            assert ("public_post" in receipt) == public
            linked = call("notebook", kind="linked")
            assert linked["total"] == 1 and linked["items"][0]["target"]["doc"]
            receipt["anchored_excerpts"] = linked["total"]
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                jobs = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
                if jobs.keys() <= {"completed"}:
                    break
                time.sleep(0.25)
            assert jobs == {"completed": count}, jobs
            receipt["local_index"] = jobs
            found = call("search", text="白鹭", topic=None, cursor=None, semantic=False)
            hit = found["items"][0]
            source = call(
                "article", rid=hit["id"], capture=hit["capture"], doc=hit["doc"], cursor=None
            )
            assert source["focus"] == hit["doc"] and source["url"] == PAGE
            receipt["search_to_exact_source"] = True
            reader.stdin.close()
            assert reader.wait(timeout=15) == 0
        assert cfg.policy_path.read_bytes() == policy
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        receipt.update(model_requests=0, policy_unchanged=True, fk_errors=0)
    cli = RUNTIME.parents[2] / "bin/siftark"
    if cli.exists():
        proc = subprocess.run(
            [cli, "doctor", "--json"],
            capture_output=True,
            timeout=30,
            check=True,
        )
        assert json.loads(proc.stdout)["ok"] is True
        receipt["packaged_cli_doctor"] = True
    print(json.dumps(receipt, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    verify()
