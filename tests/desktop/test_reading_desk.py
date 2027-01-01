"""A reading queue is made of saved evidence. Only deliberate notes can enter the notebook."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from siftark.application.workspace import Workspace
from siftark.desktop import bridge
from siftark.service import ClipService, LibraryConfig, derivations, organize


@pytest.fixture
def library(tmp_path):
    workspace = Workspace(ClipService(LibraryConfig(tmp_path / "library")))

    def call(op, **args):
        response = bridge.respond(workspace, bridge.Request(id=1, op=op, args=args))
        assert "data" in response, response
        return response["data"]

    def article(name, text):
        file = tmp_path / f"{name}.md"
        file.write_text(f"# {name}\n\n{text}")
        result = call(
            "capture", url=f"https://paper.example/{name}", note="", file=str(file), intent="page"
        )
        page = call("article", rid=result["id"], capture=None, doc=None, cursor=None)
        return {"rid": page["id"], "capture": page["capture"], "doc": page["docs"][-1]["id"]}

    yield workspace, call, article
    workspace.close()


def test_daily_and_time_filter_exclude_empty_and_manual_entries(library):
    workspace, call, article = library
    assert call("today")["picks"] == []
    short = article("short", "潮水退了，石阶上留下了细沙。")
    long = article("long", "阳光从窗户照进来，留下一道方形的影子。" * 140)
    call(
        "capture", url="https://manual.example", note="私人保存原因", file=None, intent="site_entry"
    )
    call("mark", rid=long["rid"], field="pin", enabled=True)
    first = call("today")
    assert first == call("today")
    assert first["eligible"] == 2 and first["recall"] is None
    assert first["picks"][0]["target"]["id"] == long["rid"]
    assert first["picks"][0]["minutes"] > 5
    assert call("today", offset=1)["picks"][0]["target"]["id"] == short["rid"]
    assert call("today", minutes=5)["picks"] == first["picks"][1:]
    assert call("today", minutes=15) == first
    assert "私人" not in str(first)
    assert call("notebook")["items"][0]["quote"] is None
    call("mark", rid=long["rid"], field="read", enabled=True)
    assert call("today")["picks"][0]["target"]["id"] == short["rid"]
    for args in ({"offset": -1}, {"minutes": 4}, {"minutes": "5"}):
        assert "error" in bridge.respond(workspace, bridge.Request(id=1, op="today", args=args))


def test_resume_and_notebook_stay_on_the_same_version(library):
    workspace, call, article = library
    old = article("sand", "原句写的是风。\n\n沙粒落在空隙之间。")
    call("bookmark", capture=old["capture"], doc=old["doc"])
    call("annotate", **old, text="自己的问题，不是原话。")
    with workspace.service.catalog_connection() as db, db:
        derivation = derivations.new_derivation(db, old["capture"], "extraction")
        db.execute(
            "INSERT INTO documents (doc_id,capture_id,ord,text,derivation_id)"
            " VALUES ('fresh',?,0,'新的内容只写雨。',?)",
            (old["capture"], derivation),
        )
    today = call("today")
    assert today["resume"]["target"]["doc"] == old["doc"]
    assert today["resume"]["position"] == 3 and not today["picks"]
    assert today["recall"]["quote"] == "沙粒落在空隙之间。"
    assert "自己的问题" in today["recall"]["body"]
    opened = call("article", **old, cursor=None)
    assert opened["focus"] == old["doc"] and opened["docs"][0]["text"] == today["recall"]["quote"]
    call("mark", rid=old["rid"], field="read", enabled=True)
    next_day = call("today")
    assert next_day["resume"] is None and next_day["picks"][0]["target"]["doc"] == "fresh"
    with workspace.service.catalog_connection() as db:
        organize.soft_remove(db, old["rid"])
    assert call("today")["recall"] is None and not call("today")["picks"]
    assert call("notebook")["total"] == call("navigation")["notebook_count"] == 0
    assert "error" in bridge.respond(
        workspace, bridge.Request(id=1, op="collect_passage", args=old)
    )


def test_notebook_filters_and_duplicate_collects_are_atomic(library):
    work, call, article = library
    item = article("river", "河流有了新的支流，岸上也换了路牌。")
    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(lambda _: call("collect_passage", **item), range(3)))
    assert len({o["id"] for o in outcomes}) == 1
    call("annotate", **item, text="沿路牌走，能到小渡口吗？")
    assert call("navigation")["notebook_count"] == call("notebook")["total"] == 2
    extracts = call("notebook", kind="extract")["items"]
    assert len(extracts) == 1 and extracts[0]["body"] == ""
    assert extracts[0]["quote"] == "河流有了新的支流，岸上也换了路牌。"
    comments = call("notebook", kind="comment")["items"]
    assert len(comments) == 1 and comments[0]["body"] == "沿路牌走，能到小渡口吗？"
    assert call("notebook", text="支流")["total"] == 2
    assert call("notebook", text="渡口")["total"] == 1
    assert call("notebook", text="%")["total"] == 0
    # Several notes on one original stay separate in the notebook, with a single practice item.
    assert call("today")["review_count"] == 1
    card = call("review", note=comments[0]["id"])
    assert card["hint"] is None
    assert card["card"]["id"] == comments[0]["id"] and card["card"]["next_id"] is None
    assert card["card"]["sequence"] == 1 and card["total"] == 1
    assert call("review", note=extracts[0]["id"])["card"]["next_id"] is None
    assert "error" in bridge.respond(
        work, bridge.Request(id=1, op="review", args={"note": "missing"})
    )
    for i in range(26):
        call("annotate", **item, text=f"笔记 {i}")
    assert len(call("notebook", page=2)["items"]) == 4
    assert call("notebook", page=3)["page"] == 1
    with work.service.catalog_connection() as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        assert (
            db.execute("SELECT text FROM documents WHERE doc_id=?", (item["doc"],)).fetchone()[0]
            == extracts[0]["quote"]
        )


def test_foreign_targets_suggestions_and_non_sources_stay_out(library):
    workspace, call, article = library
    a = article("first", "甲段原文。")
    b = article("second", "乙段原文。")
    with workspace.service.catalog_connection() as db, db:
        db.execute(
            "INSERT INTO user_notes (note_id,resource_id,kind,author,status,body)"
            " VALUES ('x',?,'suggestion','agent','pending','建议不要展示')",
            (a["rid"],),
        )
        db.execute("UPDATE documents SET origin='user_note' WHERE capture_id=?", (b["capture"],))
        db.execute(
            "INSERT INTO capture_progress (capture_id,track,position,updated_at)"
            " VALUES (?,'article',?,'2026-01-01')",
            (b["capture"], json.dumps({"doc_id": b["doc"]})),
        )
    assert call("notebook")["items"] == []
    assert call("today")["eligible"] == 1 and call("today")["resume"] is None
    for bad in (b, {**a, "doc": b["doc"]}, {**a, "rid": b["rid"]}, {**a, "text": "fake"}):
        assert "error" in bridge.respond(
            workspace, bridge.Request(id=1, op="collect_passage", args=bad)
        )
    assert call("navigation")["notebook_count"] == 0


def test_practice_answers_are_explicit_version_bound_and_do_not_expand_the_queue(library):
    w, call, article = library
    previous = article("old", "再读旧版。")
    earlier = call("collect_passage", **previous)["id"]
    target = article("new", "第一版写着要记住的话。")
    note = call("collect_passage", **target)["id"]
    before = call("review", note=note)
    assert before["total"] == 2 and before["card"]["next_id"] == earlier
    article("new", "新版本。")
    answer = "用我自己的话记下来。"
    with ThreadPoolExecutor(max_workers=3) as pool:
        ids = list(
            pool.map(lambda _: call("save_reflection", note=note, text=answer)["id"], range(3))
        )
    assert len(set(ids)) == 1 and call("notebook")["total"] == 3
    assert call("review", note=note) == before
    saved = call("review", note=ids[0])
    assert saved["card"]["target"] == before["card"]["target"]
    assert saved["card"]["body"] == answer and saved["card"]["next_id"] == earlier
    assert call("today")["review_count"] == 2
    assert call("notebook", text=answer)["items"][0]["quote"] == "第一版写着要记住的话。"
    with w.service.catalog_connection() as db:
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        organize.soft_remove(db, target["rid"])
    assert "error" in bridge.respond(
        w, bridge.Request(id=3, op="save_reflection", args={"note": note, "text": "x"})
    )


def test_picks_reuse_one_readonly_snapshot_until_another_connection_commits(library):
    w, call, article = library
    one = article("one", "在河边。")
    two = article("two", "在山上。")
    index = w.reading_index
    with index.snapshot() as (db, cached):
        assert len(cached) == 2
        assert db.in_transaction
    assert not db.in_transaction
    call("today", minutes=5, offset=1)
    with index.snapshot() as (_, reused):
        assert reused is cached
    # A second service simulates another app. All display state must be refreshed.
    peer = ClipService(w.service.cfg)
    with peer.catalog_connection() as db:
        organize.soft_remove(db, one["rid"])
    now = call("today")
    assert now["readable"] == 1 and now["picks"][0]["target"]["id"] == two["rid"]
    with index.snapshot() as (db, refreshed):
        assert refreshed is not cached
    w.service.begin_backup_window(drain_timeout=0.2)
    w.service.end_backup_window()
    index.close()
    assert call("today") == now


def test_short_slot_offers_a_real_passage_without_counting_it_as_a_short_article(library):
    _, call, article = library
    item = article("long", "这是长文的第一个自然段。\n\n" + "从桥头走到桥尾。" * 900)
    short = call("today", minutes=5)
    assert not short["picks"] and not short["eligible"]
    passage = short["passage"]
    assert passage["minutes"] > 5 and passage["excerpt"] == "这是长文的第一个自然段。"
    assert passage["target"]["capture"] == item["capture"]
    source = call(
        "article",
        rid=item["rid"],
        capture=item["capture"],
        doc=passage["target"]["doc"],
        cursor=None,
        context=True,
    )
    assert source["docs"][1]["text"] == passage["excerpt"]
    assert call("today")["passage"] is None
    call("bookmark", capture=item["capture"], doc=item["doc"])
    assert call("today", minutes=5)["resume"]["target"]["doc"] == item["doc"]


def test_pairing_rechecks_both_notes_and_keeps_different_version_origins(library):
    w, call, article = library
    old = article("bridge", "东边有一座石桥。")
    left = call("collect_passage", **old)["id"]
    call("annotate", **old, text="桥是什么时候建的？")
    comment = call("notebook", kind="comment")["items"][0]["id"]
    latest = article("bridge", "东边的石桥已修复。")
    right = call("collect_passage", **latest)["id"]
    pair = call("compare_passages", left=comment, right=right)
    assert pair["left"]["quote"] == "东边有一座石桥。" and "什么时候" in pair["left"]["body"]
    assert pair["right"]["quote"] == "东边的石桥已修复。"
    assert pair["left"]["target"]["capture"] != pair["right"]["target"]["capture"]
    for bad in [comment, left, "missing"]:
        assert "error" in bridge.respond(
            w, bridge.Request(id=6, op="compare_passages", args={"left": left, "right": bad})
        )
    with w.service.catalog_connection() as db:
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        organize.soft_remove(db, old["rid"])
    assert "error" in bridge.respond(
        w, bridge.Request(id=7, op="compare_passages", args={"left": left, "right": right})
    )
