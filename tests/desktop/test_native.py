"""Native desktop contract, using a fresh library and a real SDK with no network."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from siftark.application.appearance import saved_theme
from siftark.application.workspace import Workspace
from siftark.cli import main
from siftark.desktop import bridge, native, sample, views
from siftark.service import ClipService, LibraryConfig, organize


@pytest.fixture
def work(tmp_path):
    workspace = Workspace(ClipService(LibraryConfig(tmp_path / "library")))
    yield workspace
    workspace.close()


def call(w, op, **kwargs):
    reply = bridge.respond(w, bridge.Request(id=1, op=op, args=kwargs))
    assert "data" in reply, reply
    return reply["data"]


def insert(w, tmp_path, text, slug="read"):
    file = tmp_path / "中文.md"
    file.write_text(text, encoding="utf-8")
    receipt = call(
        w, "capture", url=f"https://books.example/{slug}", note="", file=str(file), intent="page"
    )
    return call(w, "article", rid=receipt["id"], capture=None, doc=None, cursor=None)


def test_list_boot_avoids_picture_decoders_webview_and_agent_sdk():
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys, siftark.desktop.bridge; "
            "heavy = {'PIL.Image', 'webview', 'uvicorn', 'siftark.desktop.app', "
            "'pydantic_ai', 'fastembed'} & sys.modules.keys(); "
            "assert not heavy, heavy",
        ],
        check=True,
        timeout=15,
    )


def test_shelf_does_not_repeat_the_headline_as_preview(work, tmp_path):
    headline = "Listening to a street"
    body = "Before the shops open, the street sounds different."
    insert(work, tmp_path, f"# {headline}\n\n{body}")
    row = call(work, "shelf", section="all", page=1, topic=None)["items"][0]
    assert row["title"] == headline
    assert row["excerpt"] == body


def test_native_theme_preserves_the_web_banner_and_existing_theme_on_contention(work):
    import fcntl

    root = work.service.cfg.library_root
    path = root / "appearance.json"
    pic = {"kind": "asset", "rid": "a", "cid": "b", "path": "assets/test.png"}
    path.write_text(json.dumps({"theme": "light", "banner": pic}))
    assert call(work, "navigation")["theme"] == "light"
    assert call(work, "set_theme", theme="dark") == {"theme": "dark"}
    assert saved_theme(root) == "dark"
    assert json.loads(path.read_bytes()) == {"theme": "dark", "banner": pic}
    with (root / "appearance.lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        request = bridge.Request(id=2, op="set_theme", args={"theme": "system"})
        assert "未保存" in bridge.respond(work, request)["error"]
        assert saved_theme(root) == "dark"
    assert call(work, "set_theme", theme="system") == {"theme": "system"}
    assert call(work, "navigation")["theme"] == "system"
    before = path.read_bytes()
    assert "error" in bridge.respond(
        work, bridge.Request(id=3, op="set_theme", args={"theme": "unknown"})
    )
    assert "error" in bridge.respond(
        work, bridge.Request(id=4, op="set_theme", args={"theme": "light", "banner": {}})
    )
    assert path.read_bytes() == before


def test_annotate_find_read_and_file_with_metadata(work, tmp_path):
    a = insert(work, tmp_path, "## 看树与路\n\n风吹过草地，树影沿着河岸不断移动。")
    rid, cid = a["id"], a["capture"]
    first = call(work, "search", text="草地", topic=None, cursor=None)["items"][0]
    doc = first["doc"]
    assert first["capture"] == cid
    call(work, "annotate", rid=rid, capture=cid, doc=doc, text="傍晚再走一遍。")
    call(work, "bookmark", capture=cid, doc=doc)
    call(work, "organize_article", rid=rid, field="tag", text="城市散步")
    call(work, "organize_article", rid=rid, field="title", text="河岸的树影")
    tid = call(work, "topic", rid=rid, title="城市", topic=None)["id"]
    call(work, "mark", rid=rid, field="read", enabled=True)
    call(work, "mark", rid=rid, field="pin", enabled=True)
    view = call(work, "article", rid=rid, capture=cid, doc=doc, cursor=None)
    assert view["focus"] == view["docs"][0]["id"] == view["bookmark"] == doc
    assert view["read"] and view["pinned"] and view["topics"] == [tid]
    assert len(view["notes"]) == 1
    note_hit = call(work, "search", text="傍晚", topic=None, cursor=None)["items"][0]
    assert note_hit["note"] == view["notes"][0]["id"]
    assert note_hit["capture"] == cid and note_hit["doc"] == doc
    assert call(work, "search", text="城市散步", topic=None, cursor=None)["items"][0]["tag"]
    assert view["notes"][0]["doc"] == doc and "傍晚" in view["notes"][0]["body"]
    assert view["tags"] == ["城市散步"] and view["title"] == "河岸的树影"
    assert call(work, "navigation")["unread"] == 0
    assert call(work, "shelf", section="unread", page=1, topic=None)["total"] == 0
    assert call(work, "shelf", section="pinned", page=1, topic=tid)["total"] == 1
    results = call(work, "search", text="草地", topic=tid, cursor=None)
    assert results["total"] == 1
    assert results["items"][0]["title"] == view["title"]
    assert call(work, "activity", page=1)["items"][0]["resource_id"] == rid
    for capture, topic in [(cid, None), (None, tid)]:
        result = call(work, "export", capture=capture, topic=topic)
        path = Path(result["path"])
        assert path.is_file() and path.is_relative_to(work.service.cfg.library_root / "exports")
        assert "草地" in path.read_text(encoding="utf-8")
        assert path.with_suffix(".json").is_file()


def test_paging_filter_counts_exclude_removed_and_do_not_filter_after_limit(work, monkeypatch):
    monkeypatch.setattr(views, "PAGE_SIZE", 2)
    t = call(work, "topic", rid=None, title="散步", topic=None)["id"]
    for n in range(7):
        rid = call(
            work,
            "capture",
            url=f"https://walk.example/{n}",
            intent="site_entry",
            file=None,
            note="",
        )["id"]
        if n < 4:
            call(work, "topic", rid=rid, title="", topic=t)
            call(work, "mark", rid=rid, field="pin", enabled=True)
        if n == 0:
            with work.service.catalog_connection() as db:
                organize.soft_remove(db, rid)
    page = call(work, "shelf", section="all", topic=t, page=2)
    assert (page["total"], page["pages"], len(page["items"])) == (3, 2, 1)
    assert call(work, "navigation")["pinned"] == 3
    assert call(work, "shelf", section="pinned", topic=None, page=1)["total"] == 3
    assert call(work, "navigation")["total"] == 6


def test_reference_keeps_old_capture_and_article_pages_advance(work, tmp_path):
    old = insert(work, tmp_path, "第一份原文。\n\n草木在五月变绿。")
    doc = old["docs"][-1]["id"]
    rid, cid = old["id"], old["capture"]
    call(work, "annotate", rid=rid, capture=cid, doc=doc, text="仅旧版本")
    current = insert(work, tmp_path, "\n\n".join(f"不同版本，第 {i} 段。" for i in range(52)))
    assert current["capture"] != cid and current["id"] == rid
    target = views.reference(f"/read/{rid}?capture={cid}&focus={doc}#rd-{doc}")
    assert target == {"id": rid, "capture": cid, "doc": doc}
    earlier = call(work, "article", rid=rid, capture=cid, doc=doc, cursor=None)
    assert "五月" in earlier["docs"][0]["text"] and len(earlier["versions"]) == 2
    assert not current["notes"] and earlier["notes"][0]["doc"] == doc
    assert current["next"] and len(current["docs"]) == 30
    for version, expected in [(current["capture"], []), (cid, ["仅旧版本"])]:
        path = Path(call(work, "export", capture=version, topic=None)["path"])
        item = json.loads(path.with_suffix(".json").read_text())["items"][0]
        assert [note["body"] for note in item["notes"]] == expected
    hit = call(work, "search", text="仅旧版本", topic=None, cursor=None)["items"][0]
    assert (hit["capture"], hit["doc"]) == (cid, doc)
    second = call(
        work, "article", rid=rid, capture=current["capture"], doc=None, cursor=current["next"]
    )
    assert second["docs"][0]["pos"] == 30 and second["next"] is None
    for url in ["https://a.example/read/id?capture=abc", "file:///tmp/a", "/read/a", "https://["]:
        assert views.reference(url) is None
    bad = bridge.Request(
        id=5,
        op="article",
        args={"rid": rid, "capture": current["capture"], "doc": doc, "cursor": None},
    )
    assert "error" in bridge.respond(work, bad)


def test_cannot_approve_import_a_secret_or_start_a_real_model(work, tmp_path, monkeypatch):
    secret = tmp_path / ".secrets" / "fake.md"
    secret.parent.mkdir()
    secret.write_text("fixture-only", encoding="utf-8")
    alias = tmp_path / "link.md"
    alias.symlink_to(secret)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    url = "https://walk.example/test"
    for op, args in [
        ("approve", {"scopes": ["asr"]}),
        ("capture", dict(url=url, file="relative.md", intent="page", note="")),
        ("capture", dict(url=url, file=str(alias), intent="page", note="")),
        ("shelf", dict(section="invalid", page=1, topic=None)),
        ("activity", dict(page=0)),
        ("topic", dict(rid="missing", title="不应保留", topic=None)),
        (
            "ask",
            dict(
                question="示例",
                request_id="offline-12",
                web=False,
                session=None,
                topic=None,
                capture=None,
            ),
        ),
        ("export", {"capture": None, "topic": None}),
    ]:
        result = bridge.respond(work, bridge.Request(id=4, op=op, args=args))
        assert "error" in result and "fixture-only" not in str(result)
    assert call(work, "navigation")["topics"] == []
    assert call(work, "navigation")["total"] == 0
    assert call(work, "usage", days=30)["summary"]["requests"] == 0
    assert call(work, "navigation")["chats"] == []


def test_private_channel_reports_errors_and_demultiplexes(work):
    with pytest.raises(ValidationError):
        bridge.Request(id="1", op="navigation", args={})
    stream = io.StringIO(
        'broken\n{"id":1,"op":"unknown","args":{}}\n'
        '{"id":2,"op":"search","args":{"text":"树荫","topic":null,"cursor":null}}\n'
        '{"id":3,"op":"navigation","args":{}}\n'
    )
    output = io.StringIO()
    bridge.serve(work, stream, output)
    replies = {r["id"]: r for r in map(json.loads, output.getvalue().splitlines())}
    assert set(replies) == {0, 1, 2, 3}
    assert "error" in replies[0] and "error" in replies[1]
    assert replies[2]["data"]["items"] == []
    assert replies[3]["data"]["total"] == 0


def test_real_sdk_private_session_follows_up_and_recovers_after_restart(tmp_path):
    turns = []

    async def fixed_model(messages, info):
        turns.append(len(messages))
        if not info.output_tools:
            return ModelResponse(parts=[TextPart('{"valid": true, "issues": []}')])
        tool = info.output_tools[0]
        reply = (
            {"valid": True, "issues": []}
            if "valid" in tool.parameters_json_schema.get("properties", {})
            else {"answer_md": "树影沿着河岸不断移动。[来源1]"}
        )
        return ModelResponse(parts=[ToolCallPart(tool.name, reply)])

    cfg = LibraryConfig(tmp_path / "lib")
    w = Workspace(ClipService(cfg), agent_model=FunctionModel(fixed_model))
    try:
        a = insert(w, tmp_path, "树影沿着河岸不断移动。")
        events = w.runner.subscribe()
        session = None
        for n, q in enumerate(["资料里说树影怎样变化？", "再简短说明一下。"]):
            args = {
                "question": q,
                "request_id": f"offline-request-{n}",
                "session": session,
                "topic": None,
                "capture": a["capture"] if not session else None,
                "web": False,
            }
            record = call(w, "ask", **args)
            session = record["session_id"]
            assert events.get(timeout=8)["run_id"] == record["run_id"]
            assert call(w, "ask", **args)["run_id"] == record["run_id"]
            chat = call(w, "conversation", session=session)
            beside = dict(rid=a["id"], capture=a["capture"], doc=None, cursor=None, companion=True)
            assert call(w, "article", **beside, thread=session)["chat"] == chat
            assert call(w, "article", **beside)["threads"][0]["id"] == session
            assert call(w, "article", **{**beside, "companion": False})["threads"] == []
            foreign = bridge.Request(
                id=4, op="conversation", args={"session": session, "capture": "some-other-article"}
            )
            assert "error" in bridge.respond(w, foreign)
            assert chat["active"] is None, chat["active"]
            assert len(chat["messages"]) == 2 * (n + 1)
            citation = chat["messages"][-1]["sources"][0]
            assert citation["target"] == {
                "id": a["id"],
                "capture": a["capture"],
                "doc": a["docs"][0]["id"],
            }
        assert len(turns) == 4
        with w.service.catalog_connection() as db:
            stored = db.execute(
                "SELECT sources_json FROM agent_messages WHERE role='assistant'"
            ).fetchall()
        call(w, "organize_article", rid=a["id"], field="title", text="我的树影")
        chat = call(w, "conversation", session=session)
        assert chat["messages"][-1]["sources"][0]["title"] == "我的树影"
        with w.service.catalog_connection() as db:
            assert (
                stored
                == db.execute(
                    "SELECT sources_json FROM agent_messages WHERE role='assistant'"
                ).fetchall()
            )
        mismatched = {**args, "capture": "other", "request_id": "bad-scope-01"}
        assert "error" in bridge.respond(w, bridge.Request(id=3, op="ask", args=mismatched))
        # Same scope, fresh conversation and no inherited SDK history.
        fork = {**args, "restart": True, "request_id": "new-scope-01", "question": "另问一件事。"}
        restarted = call(w, "ask", **fork)
        assert events.get(timeout=8)["run_id"] == restarted["run_id"]
        assert call(w, "ask", **fork)["run_id"] == restarted["run_id"]
        assert restarted["session_id"] != session and turns[-2:] == turns[:2]
        other = call(w, "conversation", session=restarted["session_id"])
        assert len(other["messages"]) == 2
        assert other["messages"][-1]["sources"][0]["target"] == citation["target"]
        assert call(w, "conversation", session=session) == chat
        assert len(turns) == 6
    finally:
        w.close()
    reopened = Workspace(ClipService(cfg))
    try:
        assert call(reopened, "conversation", session=session) == chat
        assert {item["id"] for item in call(reopened, "navigation")["chats"]} == {
            restarted["session_id"],
            session,
        }
        assert call(reopened, "usage", days=30)["summary"]["requests"] == 0
        assert len(turns) == 6
    finally:
        reopened.close()


def test_sample_is_isolated_and_idempotent(tmp_path):
    root = tmp_path / "sample"
    sample.prepare_sample(root)
    sample.prepare_sample(root)
    w = Workspace(ClipService(LibraryConfig(root)), sample=True)
    try:
        w.start()
        assert not w.stages.running()
        activity_active = call(w, "activity", page=1)
        assert activity_active["items"] == []
        assert activity_active["counts"] == {"active": 0, "completed": 8, "all": 8}
        activity = call(w, "activity", page=1, filter="all")
        assert all(item["status"] == "ready" for item in activity["items"])
        assert sum(item["label"] == "附示例摘要" for item in activity["items"]) == 1
        for op, args in (
            ("ask", {}),
            ("retry", {"rid": "test", "refetch": True}),
            ("summarize", {}),
            ("translate", {}),
            ("capture", dict(url="https://example.org", file=None, intent="page", note="")),
        ):
            assert "体验库" in bridge.respond(w, bridge.Request(id=1, op=op, args=args))["error"]
        nav = call(w, "navigation")
        assert (nav["total"], nav["pinned"], nav["unread"]) == (8, 2, 4)
        assert len(nav["chats"]) == 3 and not nav["ai_ready"]
        read = call(w, "conversation", session=nav["chats"][0]["id"])
        target = read["messages"][1]["sources"][0]["target"]
        page = call(
            w, "article", rid=target["id"], capture=target["capture"], doc=None, cursor=None
        )
        assert page["platform"] == "studio.example"
        assert len(page["points"]) == 3
        assert not page["summary_clipped"] and "#rd-" not in str(page["summary"])
        links = [ref for line in page["summary"] for ref in line["refs"]]
        assert len(links) == 3
        assert [ln["doc"] for ln in links] == [page["docs"][i]["id"] for i in (2, 4, 6)]
        assert all(
            pt["target"]["doc"] == link["doc"]
            for pt, link in zip(page["points"], links, strict=True)
        )
        with w.service.catalog_connection() as db:
            forged = views._summary_lines(db, target["capture"], "文中[出处](#rd-another_capture)")
            assert forged == [{"heading": False, "text": "文中出处", "refs": []}]
        assert all(
            call(w, "conversation", session=c["id"])["messages"][-1]["sources"]
            for c in nav["chats"]
        )
        assert call(w, "usage", days=30)["summary"]["requests"] == 0
    finally:
        w.close()
    with pytest.raises(ValueError):
        sample.prepare_sample(tmp_path)
    with pytest.raises(ValueError):
        sample.prepare_sample(sample.DEFAULT_LIBRARY_ROOT)


def test_old_catalog_is_not_migrated_by_launch(tmp_path):
    db = tmp_path / "catalog.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA user_version = 2")
    before = db.read_bytes()
    process = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "siftark.desktop.bridge", "--root", str(tmp_path)],
        text=True,
        check=True,
        input="",
        capture_output=True,
        timeout=15,
    )
    assert "版本 2" in json.loads(process.stdout)["error"]
    assert db.read_bytes() == before and not (tmp_path / "policy").exists()


def test_cli_preserves_the_explicit_root_and_does_not_initialise_it(tmp_path, monkeypatch):
    received = []
    monkeypatch.setattr(native, "launch", lambda root, sample: received.append((root, sample)) or 0)
    target = tmp_path / "unused"
    assert main(["native", "--sample", "--root", str(target)]) == 0
    assert received == [(str(target), True)]
    assert not target.exists()


@pytest.mark.parametrize("command", ["native"])
def test_native_qa_never_falls_back_to_a_visible_client(command, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLIP_NATIVE_QA", str(tmp_path / "shots"))
    # A regression must fail before any path that can create a real window.
    monkeypatch.setattr("siftark.cli.app.default_config", lambda *_: pytest.fail("GUI entry"))
    assert main([command]) == 2
    assert "native-offscreen" in capsys.readouterr().err


def test_registered_site_reason_is_a_note_and_never_original_content(work):
    from siftark.service.summary_requests import request_manual_summary

    saved = call(
        work,
        "capture",
        url="https://entry.example/",
        intent="site_entry",
        note="这是一条仅供自己看的旅行资料收藏理由",
        file=None,
    )
    a = call(work, "article", rid=saved["id"], capture=None, doc=None, cursor=None)
    assert a["status"] == "registered" and not a["readable"] and a["docs"] == []
    assert len(a["notes"]) == 1
    path = Path(call(work, "export", capture=a["capture"], topic=None)["path"])
    item = json.loads(path.with_suffix(".json").read_text())["items"][0]
    assert not item["origin_blocks"]
    assert len(item["notes"]) == 1
    assert path.read_text().count("旅行资料收藏理由") == 1
    assert not call(work, "shelf", section="all", page=1, topic=None)["items"][0]["excerpt"]
    hit = call(work, "search", text="旅行资料", topic=None, cursor=None)["items"][0]
    assert hit["note"] == a["notes"][0]["id"] and hit["doc"] is None
    with work.service.catalog_connection() as db:
        job = request_manual_summary(db, work.service.cfg.library_root, a["capture"], fresh=False)
        assert not job.job_id and "尚未取得正文" in job.message


def test_native_limits_preserve_destination_permissions_and_every_unrelated_option(work, tmp_path):
    from siftark.application.settings import edit_policy
    from siftark.policy import load_policy

    path = work.service.cfg.policy_path
    with edit_policy(work.service) as policy:
        policy["llm"] = {
            "provider": "deepseek",
            "model": "deepseek-flash",
            "key_ref": str(tmp_path / "unused-fixture-reference"),
            "base_url": "https://endpoint.example/v1?custom=private-test",
            "options": {"review_thinking": False, "answer_max_tokens": 4028},
        }
        policy["permissions_default"]["cloud_processing"] = False
    before = json.loads(path.read_text())
    status = call(work, "usage", days=7)
    config = status["config"]
    assert not config["has_key"] and not config["allowed"]
    assert config["host"] == "endpoint.example"
    assert "private-test" not in json.dumps(status) and str(tmp_path) not in json.dumps(status)
    limits = dict(max_model_calls=12, max_tool_calls=18, request_timeout_s=195)
    for change in (
        {"max_model_calls": 1},
        {"max_model_calls": 17},
        {"max_tool_calls": 0},
        {"max_tool_calls": 41},
        {"request_timeout_s": 601},
        {"request_timeout_s": 14},
        {"max_model_calls": True},
        {"key": "unused"},
        {"cloud_processing": True},
        {"model": "other"},
        {"base_url": "https://unknown.example"},
    ):
        res = bridge.respond(work, bridge.Request(id=1, op="save_limits", args=limits | change))
        assert "error" in res and json.loads(path.read_text()) == before
    assert "下一轮" in call(work, "save_limits", **limits)["message"]
    before["llm"]["options"].update(limits)
    assert json.loads(path.read_text()) == before
    assert load_policy(path) == work.service.policy
    assert call(work, "usage", days=7)["config"]["limits"] == limits
    assert not call(work, "navigation")["ai_ready"]
    # Simulate a different running window saving a new value first.
    new = ClipService(work.service.cfg)
    with edit_policy(new) as policy:
        policy["llm"]["options"]["max_tool_calls"] = 24
    changed = path.read_bytes()
    result = bridge.respond(work, bridge.Request(id=1, op="save_limits", args=limits))
    assert "设置已更改" in result["error"]
    assert path.read_bytes() == changed


def test_native_limits_unconfigured_and_failed_validation_are_non_mutating(work):
    from siftark.application.settings import edit_policy
    from siftark.policy import PolicyLoadError

    path = work.service.cfg.policy_path
    before = path.read_bytes()
    limits = dict(max_model_calls=10, max_tool_calls=8, request_timeout_s=80)
    assert call(work, "usage", days=30)["config"] is None
    assert "error" in bridge.respond(work, bridge.Request(id=1, op="save_limits", args=limits))
    with pytest.raises(PolicyLoadError), edit_policy(work.service) as policy:
        policy["permissions_default"]["cloud_processing"] = "invalid"
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".policy.*.tmp"))


def test_search_typing_is_keyword_only_and_semantic_is_explicit(work, tmp_path):
    from siftark.search.embeddings import FakeEmbeddingProvider
    from siftark.search.vecindex import index_documents, open_vec

    class RecordedEmbedding(FakeEmbeddingProvider):
        calls = 0

        def embed_texts(self, texts):
            self.calls += 1
            return super().embed_texts(texts)

    saved = insert(work, tmp_path, "松鼠收集榛子，等到冬季再从林间运回巢穴。")
    embedding = RecordedEmbedding(dim=1024)
    with work.service.catalog_connection() as db, db:
        open_vec(db)
        assert index_documents(db, embedding, capture_id=saved["capture"]) > 0
    work.service.embedder = embedding
    embedding.calls = 0
    args = dict(text="榛子", topic=None, cursor=None)
    plain = call(work, "search", **args)
    assert plain["items"] and not plain["shifted"] and embedding.calls == 0
    semantic = call(work, "search", **args, semantic=True)
    assert semantic["mode"].startswith("hybrid_") and embedding.calls == 1
    assert semantic["items"][0]["id"] == saved["id"]
    assert call(work, "search", **args) == plain and embedding.calls == 1


def test_full_conversation_history_includes_old_matches_without_model_context(work, tmp_path):
    from siftark.agent import store

    item = insert(work, tmp_path, "老街的声音与钟楼。")
    with work.service.catalog_connection() as db:
        for n in range(83):
            run, created = store.enqueue(
                db,
                question=f"旧问题 {n}",
                request_id=f"history-{n}",
                owner="test-worker",
                scope=({"capture": item["capture"]} if n == 0 else {}),
                scope_label="钟楼记录" if n == 0 else "全部收藏",
                web_research=False,
            )
            assert created
            if n == 0:
                first = run["session_id"]
            store.finish(
                db,
                run["run_id"],
                state="completed",
                label="已完成",
                text=("街边" * 100 + "\n## 清晨的Bell响过 50%。[来源1]" if n == 0 else f"回答 {n}"),
                history_json='[{"internal":"不会展示的内部上下文"}]',
            )
            db.execute(
                "UPDATE agent_sessions SET updated_at=? WHERE session_id=?",
                (f"2026-12-24T01:{n // 10:02d}:{n % 10:02d}Z", run["session_id"]),
            )
            db.commit()
    assert first not in [r["id"] for r in call(work, "navigation")["chats"]]
    pages = [call(work, "history", text="", page=n) for n in (1, 2, 3)]
    assert [len(p["items"]) for p in pages] == [40, 40, 3]
    assert all(p["total"] == 83 and p["pages"] == 3 for p in pages)
    assert len({r["id"] for p in pages for r in p["items"]}) == 83
    for term in ("旧问题 0", "bell", "钟楼记录", "50%"):
        rows = call(work, "history", text=term, page=1)["items"]
        assert len(rows) == 1 and rows[0]["id"] == first
        if term == "bell":
            assert rows[0]["excerpt"].endswith(" 清晨的Bell响过 50%。")
    assert not call(work, "history", text="内部上下文", page=1)["items"]
    assert call(work, "conversation", session=first)["label"] == "钟楼记录"
    assert call(work, "usage", days=30)["summary"]["requests"] == 0


def test_native_recovery_uses_typed_targets_and_respects_other_clients(work, tmp_path):
    from siftark.agent import store

    item = insert(work, tmp_path, "一条河穿过街道。")
    original = {"id": item["id"], "capture": item["capture"], "doc": None}
    for category, action in [
        ("evidence_unverified", {"kind": "source", "target": original}),
        ("budget_exceeded", {"kind": "settings"}),
        ("scope_unavailable", {"kind": "library"}),
        ("context_limit", {"kind": "restart"}),
        ("upstream_error", None),
    ]:
        with work.service.catalog_connection() as db:
            run, _ = store.enqueue(
                db,
                question="举个例子",
                request_id=category,
                scope={"capture": item["capture"]},
                scope_label="原始文章",
                web_research=False,
                owner="other-client",
            )
            session = run["session_id"]
            active = call(work, "conversation", session=session)["active"]
            assert not active["can_stop"] and "另一个客户端" in active["detail"]
            reply = bridge.respond(
                work, bridge.Request(id=2, op="cancel", args={"run": run["run_id"]})
            )
            assert "另一个客户端" in reply["error"]
            assert store.run(db, run["run_id"])["state"] == "queued"
            store.finish(
                db,
                run["run_id"],
                state="failed",
                label="失败",
                error_category=category,
                detail="internal-unsafe-detail",
            )
            failed = call(work, "conversation", session=session)["active"]
            assert failed.get("recovery") == action
            assert "href" not in failed and "internal-unsafe-detail" not in str(failed)
            assert not failed["can_stop"]
    assert call(work, "usage", days=30)["summary"]["requests"] == 0
