"""Catalog-level behavior through the same import as the one-shot browser host."""

import json
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import parse_qs

import httpx
import pytest

from siftark.application.experience import resource_experience
from siftark.catalog import connect
from siftark.desktop.study import _notebook
from siftark.policy import network
from siftark.service import ClipService, default_config, init_library, organize
from siftark.service.backup import (
    browser_write_window,
    create_backup,
    restore_backup,
    restore_check,
)
from siftark.service.browser_clips import Clip, save_clip

ARTICLE = "https://example.org/read?utm_source=test&story=7#part"
STATUS = "https://x.com/notes/status/123456789"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])
    cfg = default_config(tmp_path / "books")
    init_library(cfg)
    return cfg


def clip(mode="page", text="第一段原文\n\n第二段", url=ARTICLE, **fields):
    return Clip(v=1, op="save", mode=mode, url=url, text=text, **fields)


def bookmark(url=STATUS):
    return clip("bookmark", "", url)


def embedded(request):
    assert request.url.host == "publish.x.com" and request.url.path == "/oembed"
    assert parse_qs(request.url.query.decode()) == {"url": [STATUS], "omit_script": ["true"]}
    assert not ({"cookie", "authorization"} & set(request.headers))
    return httpx.Response(
        200,
        json={
            "type": "rich",
            "provider_name": "X",
            "url": STATUS,
            "author_url": "https://x.com/notes",
            "html": '<blockquote class="twitter-tweet"><p>这一条的公开文字</p>'
            f'<a href="{STATUS}">Today</a></blockquote>',
        },
    )


def test_bookmark_idempotent_public_author_and_one_local_index_job(cfg):
    requests = []

    def respond(request):
        requests.append(request)
        return embedded(request)

    transport = httpx.MockTransport(respond)
    for n, address in enumerate(
        [
            STATUS + "?t=ignored&s=20",
            STATUS.replace("x.com", "twitter.com"),
            STATUS.replace("notes", "renamed_user"),
        ]
    ):
        assert save_clip(cfg, bookmark(address), transport=transport) == (
            "exists" if n else "saved"
        )
    assert len(requests) == 1
    with closing(connect(cfg.catalog_path)) as db:
        [res] = db.execute("SELECT * FROM resources")
        assert res["native_id"] == STATUS and res["author"] == "@notes"
        assert res["title"].startswith("@notes · ")
        [cap] = db.execute("SELECT * FROM captures")
        assert cap["submitted_url"] == STATUS
        assert cap["access_state"] == "public" and not cap["coverage_complete"]
        assert json.loads(cap["missing"]) == ["x_embed_text_only"]
        [doc] = db.execute("SELECT origin,text FROM documents")
        assert tuple(doc) == ("source", "这一条的公开文字")
        assert set(organize.list_tags(db, res["resource_id"])) == {"浏览器剪藏", "X 书签"}
        assert [tuple(r) for r in db.execute("SELECT kind,state FROM jobs")] == [
            ("index", "queued")
        ]
        assert db.execute("SELECT COUNT(*) FROM llm_requests").fetchone()[0] == 0
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("failure", ["bad_post", "private", "no_network", "dns", "internal"])
def test_unavailable_x_stays_a_link_and_user_can_fill_it(cfg, monkeypatch, failure):
    if failure == "internal":
        monkeypatch.setattr(network, "_default_resolver", lambda _: ["127.0.0.1"])
    if failure == "dns":

        def unresolved(_):
            raise socket.gaierror

        monkeypatch.setattr(network, "_default_resolver", unresolved)

    def respond(request):
        if failure == "bad_post":
            data = embedded(request).json()
            data["url"] = "https://x.com/notes/status/8"
            return httpx.Response(200, json=data)
        if failure == "no_network":
            raise httpx.ConnectError("offline")
        assert failure == "private"
        return httpx.Response(403)

    assert save_clip(cfg, bookmark(), transport=httpx.MockTransport(respond)) == "needs_content"
    with closing(connect(cfg.catalog_path)) as db:
        rid = db.execute("SELECT resource_id FROM resources").fetchone()[0]
        assert not db.execute("SELECT * FROM jobs").fetchall()
        assert not db.execute("SELECT * FROM documents").fetchall()
        feedback = resource_experience(db, ClipService(cfg), rid)
        assert feedback["status"] == "needs_content" and not feedback["readable"]
    visible = clip("page", "我主动选择补充的可见文字", STATUS, title="公开帖")
    assert save_clip(cfg, visible) == "updated"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == 1
        assert resource_experience(db, ClipService(cfg), rid)["readable"]


def test_new_body_gets_new_version_and_private_notes_never_become_source(cfg):
    original = clip(title="原题", note="私人想法", tags=["阅读", "人文", "阅读"])
    assert save_clip(cfg, original) == "saved"
    assert save_clip(cfg, original) == "exists"
    assert save_clip(cfg, clip(note="后来的批注")) == "annotated"
    assert save_clip(cfg, clip("link", "", title="另一个标题")) == "exists"
    with closing(connect(cfg.catalog_path)) as db:
        [res] = db.execute("SELECT * FROM resources")
        rid = res["resource_id"]
        assert res["native_id"] == "https://example.org/read?story=7"
        assert res["title"] == "原题"
        assert set(organize.list_tags(db, rid)) == {"人文", "阅读", "浏览器剪藏"}
        assert [r[0] for r in db.execute("SELECT text FROM documents ORDER BY ord")] == [
            "第一段原文",
            "第二段",
        ]
        assert {r[0] for r in db.execute("SELECT body FROM user_notes WHERE kind='note'")} == {
            "私人想法",
            "后来的批注",
        }
        [art] = db.execute("SELECT path FROM artifacts")
        stored = cfg.objects_root / rid / art[0]
        assert stored.read_text() == original.text
        manifest = json.loads((cfg.objects_root / rid / "manifest.json").read_text())
        assert manifest["permissions"] == {"asr": False, "vision": False, "cloud_processing": False}
        assert "私人想法" not in str(manifest) and "utm_source" not in str(manifest)
        assert not manifest["coverage"]["complete"]
        assert manifest["provenance"]["method"] == "page"
        assert "可见" in resource_experience(db, ClipService(cfg), rid)["coverage_note"]
        assert save_clip(cfg, clip(text="第三段更新")) == "updated"
        assert stored.read_text() == original.text
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2


def test_selection_from_page_links_only_to_unique_source_without_changing_default(cfg):
    assert save_clip(cfg, clip()) == "saved"
    for text in ("第一段原文", "第二", "未存下来的另一个选段"):
        selection = clip("selection", text)
        assert save_clip(cfg, selection) == "excerpt"
        assert save_clip(cfg, selection) == "exists"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 1
        assert _notebook(db, "", "extract", 1, 20)["total"] == 1
        assert _notebook(db, "", "linked", 1, 20)["total"] == 2
        [unbound] = db.execute("SELECT body FROM user_notes WHERE kind='note' AND doc_id IS NULL")
        assert unbound[0] == "未存下来的另一个选段"


def test_selection_first_only_one_source_then_page_later(cfg):
    excerpt = clip("selection", "一条摘录", title="文章")
    assert save_clip(cfg, excerpt) == "excerpt"
    assert save_clip(cfg, excerpt) == "exists"
    with closing(connect(cfg.catalog_path)) as db:
        [res] = db.execute("SELECT resource_id FROM resources")
        first = resource_experience(db, ClipService(cfg), res[0])
        assert "选中" in first["coverage_note"] and first["readable"]
        assert save_clip(cfg, clip()) == "updated"
        second = resource_experience(db, ClipService(cfg), res[0])
        assert second["capture_id"] != first["capture_id"]
        [note] = _notebook(db, "", "extract", 1, 20)["items"]
        assert note["target"]["capture"] == first["capture_id"]


def test_no_restore_no_retype_or_changing_explicit_intent(cfg):
    service = ClipService(cfg)
    original = service.save_site(ARTICLE, title="原站点")
    assert save_clip(cfg, clip("link", "", note="别忘了再看")) == "annotated"
    with closing(connect(cfg.catalog_path)) as db:
        [res] = db.execute("SELECT * FROM resources")
        assert res["save_intent"] == "site_entry" and res["content_type"] == "site"
        organize.soft_remove(db, original.resource_id)
        assert save_clip(cfg, clip()) == "removed"
        assert organize.get_user_state(db, original.resource_id).removed_at
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 1


@pytest.mark.parametrize("suffix", [".pdf", ".zip", ".csv"])
def test_file_url_registers_only(cfg, suffix):
    assert save_clip(cfg, clip(url="https://example.org/file" + suffix)) == "file_registered"
    with closing(connect(cfg.catalog_path)) as db:
        [res] = db.execute("SELECT * FROM resources")
        assert res["content_type"] == "file" and res["save_intent"] == "file_register"
        assert not db.execute("SELECT * FROM artifacts").fetchall()
        assert not db.execute("SELECT * FROM jobs").fetchall()


def test_concurrent_replays_and_consistent_backup(cfg, tmp_path):
    service = ClipService(cfg)
    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(lambda _: save_clip(cfg, clip(note="保留")), range(8)))
    assert statuses.count("saved") == 1 and statuses.count("exists") == 7
    with browser_write_window(cfg.library_root):
        assert not create_backup(service, tmp_path / "busy", drain_timeout=0.01).ok
    backup = tmp_path / "backup"
    assert create_backup(service, backup).ok and restore_check(backup).ok
    target = tmp_path / "restored"
    assert restore_backup(backup, target).ok
    with closing(connect(target / "catalog.sqlite")) as restored:
        assert restored.execute("SELECT count(*) FROM captures").fetchone()[0] == 1
        assert restored.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1
        assert restored.execute("SELECT count(*) FROM user_notes").fetchone()[0] == 2


def test_rejects_unexpected_schema_without_upgrading(cfg):
    with closing(sqlite3.connect(cfg.catalog_path)) as db:
        db.execute("PRAGMA user_version=5")
        assert save_clip(cfg, clip()) == "not_ready"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == 0

@pytest.mark.parametrize("mode", ["bookmark_visible", "post_visible"])
def test_only_the_selected_post_text_stays_local(cfg, monkeypatch, mode):
    def forbidden(*args, **kwargs):
        pytest.fail("local text must not cause a DNS lookup or a public request")

    monkeypatch.setattr(network, "_default_resolver", forbidden)
    message = clip(mode, "这条长帖展开后的正文🌱", STATUS + "?s=20")
    assert save_clip(cfg, message, transport=httpx.MockTransport(forbidden)) == "saved"
    assert save_clip(cfg, message, transport=httpx.MockTransport(forbidden)) == "exists"
    with closing(connect(cfg.catalog_path)) as db:
        [resource] = db.execute("SELECT * FROM resources")
        rid = resource["resource_id"]
        assert resource["author"] == "@notes" and resource["native_id"] == STATUS
        assert resource["title"].startswith("@notes · ")
        [c] = db.execute("SELECT * FROM captures")
        assert c["access_state"] == "authenticated" and c["coverage_complete"] == 0
        assert json.loads(c["missing"]) == ["browser_visible_post"]
        assert ("X 书签" in organize.list_tags(db, rid)) == (mode == "bookmark_visible")
        [row] = db.execute("SELECT text,origin FROM documents")
        assert tuple(row) == (message.text, "source")
        feedback = resource_experience(db, ClipService(cfg), rid)
        assert "已展开" in feedback["coverage_note"] and feedback["post_author"] == "@notes"
        assert [r[0] for r in db.execute("SELECT kind FROM jobs")] == ["index"]
        assert not db.execute("SELECT * FROM llm_requests").fetchall()


def test_local_only_empty_post_is_link_until_user_fills_it(cfg, monkeypatch):
    def forbidden(*args):
        pytest.fail("must not fall back to network")

    monkeypatch.setattr(network, "_default_resolver", forbidden)
    empty = clip("bookmark_visible", "", STATUS)
    assert save_clip(cfg, empty) == "needs_content"
    assert save_clip(cfg, empty) == "needs_content"
    assert save_clip(cfg, clip("post_visible", "后来展开了正文", STATUS)) == "updated"
    assert save_clip(cfg, clip("bookmark_visible", "部分", STATUS)) == "exists"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        assert [r[0] for r in db.execute("SELECT text FROM documents")] == ["后来展开了正文"]


@pytest.mark.parametrize("available", [True, False])
def test_first_bookmark_after_link_preserves_user_note_and_attempts_text_once(cfg, available):
    calls = []

    def respond(request):
        calls.append(request)
        return embedded(request) if available else httpx.Response(403)

    transport = httpx.MockTransport(respond)
    assert save_clip(cfg, clip("link", "", STATUS, note="研究这个主题")) == "linked"
    for attempt in range(2):
        expected = ("updated" if not attempt else "exists") if available else "needs_content"
        assert save_clip(cfg, bookmark(), transport=transport) == expected
    assert len(calls) == 1
    with closing(connect(cfg.catalog_path)) as db:
        [resource] = db.execute("SELECT * FROM resources")
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        assert "X 书签" in organize.list_tags(db, resource["resource_id"])
        assert db.execute("SELECT body FROM user_notes WHERE kind='note'").fetchone()[0] == (
            "研究这个主题"
        )
        assert db.execute("SELECT count(*) FROM documents").fetchone()[0] == int(available)
        if not available:
            [pending] = db.execute("SELECT * FROM captures WHERE access_state='client_required'")
            assert pending["coverage_mode"] == "metadata_only"

def test_post_bookmark_completes_a_selection_and_retains_its_original_anchor(cfg):
    assert save_clip(cfg, clip("selection", "公开文字", STATUS)) == "excerpt"
    with closing(connect(cfg.catalog_path)) as db:
        note = db.execute("SELECT * FROM user_notes WHERE kind='note'").fetchone()
        assert note["doc_id"]
    assert save_clip(cfg, bookmark(), transport=httpx.MockTransport(embedded)) == "updated"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT count(*) FROM resources").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM captures").fetchone()[0] == 2
        old = db.execute("SELECT * FROM user_notes WHERE kind='note'").fetchone()
        assert tuple(old) == tuple(note)
        assert db.execute(
            "SELECT text FROM documents WHERE doc_id=?", (old["doc_id"],)
        ).fetchone()[0] == "公开文字"
        current = resource_experience(db, ClipService(cfg), note["resource_id"])
        assert current["readable"] and current["capture_id"] != old["capture_id"]

def test_chinese_tilde_is_source_text_not_a_secret_or_an_export_path(cfg):
    assert save_clip(cfg, clip(text="夜色很美~ 回家吧")) == "saved"
    with closing(connect(cfg.catalog_path)) as db:
        assert db.execute("SELECT text FROM documents").fetchone()[0] == "夜色很美~ 回家吧"
    for text in ["sk-" + "x" * 30, "Bearer synthetic", "ghp_" + "y" * 32]:
        with pytest.raises(ValueError, match="unsafe text"):
            clip(text=text)
