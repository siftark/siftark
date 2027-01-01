from __future__ import annotations

import asyncio
import json

import pytest
from tests.agent.conftest import seed

from siftark.agent.tools import AgentTools
from siftark.search.scope import SearchScope


def toolkit(conn, tmp_path, policy, *, scope=None, resource_id=None, **kwargs):
    return AgentTools(
        conn,
        library_root=tmp_path,
        policy=policy,
        scope=scope or SearchScope(),
        resource_id=resource_id,
        web_research=False,
        workdir=tmp_path,
        **kwargs,
    )


def test_selected_249_fragments_complete_adjacent_units(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "video", texts=[f"这是转写片段{index}的正文。" for index in range(249)])
    tool = toolkit(agent_conn, tmp_path, policy, scope=SearchScope(capture_id="video-capture"))
    context = asyncio.run(tool.initial_context())
    units = context["reading"][0]["units"]
    assert len(units) == 7
    assert sum(len(unit["blocks"]) for unit in units) == 7
    assert [source.doc_id for source in tool.sources] == ids[::40]
    assert [did for source in tool.sources for did in source.doc_ids] == ids
    assert sum(len(unit["block_positions"]) for unit in units) == 249
    assert all(len(source.doc_ids) <= 40 and len(source.text) <= 2_400 for source in tool.sources)
    assert tool.sources[0].start_ms == 0 and tool.sources[0].end_ms == 40_000
    assert tool.sources[-1].start_ms == 240_000 and tool.sources[-1].end_ms == 249_000
    assert "片段0的正文。这是转写片段1的正文。" in tool.sources[0].text
    assert tool.coverage()["complete_blocks"] == 249
    assert tool.coverage()["scope_complete"] is True
    assert all(unit["approximate_timecodes"] for unit in units)


def test_no_sql_cross_thread_and_no_catalog_writes(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "inside", texts=["安全观点与完整正文"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="inside")
    before = agent_conn.total_changes
    asyncio.run(tool.initial_context())
    asyncio.run(tool.read_source(ids[0]))
    assert agent_conn.total_changes == before
    assert tool.coverage()["complete_blocks"] == 1


def test_merge_never_adds_unread_neighbor_after_budget_cutoff(
    agent_conn, tmp_path, policy, monkeypatch
):
    ids = seed(agent_conn, "r", texts=["实际已读。", "没有读到的邻接事实。"])
    monkeypatch.setattr("siftark.agent.tools.MAX_READ_CHARS", len("实际已读。"))
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    first = asyncio.run(tool.read_source(ids[0], neighbors=1))["units"][0]
    assert len(tool.sources) == 1
    assert tool.sources[0].doc_ids == (ids[0],)
    assert tool.sources[0].text == "实际已读。"
    assert [position["doc_id"] for position in first["block_positions"]] == [ids[0]]
    assert tool.coverage()["blocks_used"] == 1
    assert tool.coverage()["complete_blocks"] == 1
    assert tool.coverage()["partial"] is True
    # Reusing a cached, clipped group cannot turn its unread neighbor into proof.
    asyncio.run(tool.read_source(ids[0], neighbors=1))
    assert tool.coverage()["blocks_used"] == 1
    assert all(ids[1] not in source.doc_ids for source in tool.sources)


def test_article_units_are_bounded_and_retain_paragraph_boundaries(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["第一段正文。" * 170, "第二段正文。" * 170, "末段观点。"])
    agent_conn.execute("UPDATE documents SET start_ms=NULL, end_ms=NULL")
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    units = asyncio.run(tool.initial_context())["reading"][0]["units"]
    assert len(units) == 1
    assert tool.sources[0].doc_ids == tuple(ids)
    assert "\n\n第二段正文。" in tool.sources[0].text
    assert len(tool.sources[0].text) <= 2_400
    assert tool.coverage()["complete_blocks"] == 3
    assert not units[0]["approximate_timecodes"]


def test_read_source_merges_only_actually_requested_neighbor_rows(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["当前" + str(index) for index in range(10)])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    result = asyncio.run(tool.read_source(ids[5], neighbors=1))
    assert len(result["units"]) == 1
    assert tool.sources[0].doc_ids == tuple(ids[4:7])
    assert tool.sources[0].doc_id == ids[4]
    assert tool.sources[0].start_ms == 4_000 and tool.sources[0].end_ms == 7_000
    assert tool.coverage()["blocks_used"] == 3
    assert tool.coverage()["scope_complete"] is False


def test_numeric_subtitle_fragments_remain_a_single_supported_number(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["不到7", "0年发生变化。"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert tool.sources[0].text == "不到70年发生变化。"


def test_capture_and_resource_constraint_do_not_read_outside(agent_conn, tmp_path, policy):
    inside = seed(agent_conn, "inside", texts=["范围内安全正文"])
    outside = seed(agent_conn, "outside", texts=["范围外独有秘密内容"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="inside")
    assert asyncio.run(tool.read_source(outside[0]))["state"] == "outside_scope"
    assert asyncio.run(tool.read_resource("outside"))["state"] == "outside_scope"
    assert not asyncio.run(tool.search_library("独有"))["hits"]
    assert asyncio.run(tool.read_source(inside[0]))["units"]


def test_topic_removed_current_and_history_share_scope(agent_conn, tmp_path, policy):
    old = seed(agent_conn, "member", texts=["旧版安全正文"], capture="old")
    new = seed(
        agent_conn, "member", texts=["新版安全正文"], capture="new", captured_at="2026-10-09"
    )
    removed = seed(agent_conn, "removed", texts=["移除安全正文"], removed=True)
    seed(agent_conn, "outsider", texts=["其他专题的安全正文"])
    agent_conn.execute("INSERT INTO topics(topic_id,title) VALUES ('topic','测试专题')")
    agent_conn.executemany(
        "INSERT INTO topic_members(topic_id,resource_id,added_at) VALUES ('topic',?,'2026-10-08')",
        [("member",), ("removed",)],
    )
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, scope=SearchScope(topic_id="topic"))
    asyncio.run(tool.initial_context())
    assert [source.doc_id for source in tool.sources] == new
    assert asyncio.run(tool.read_source(old[0]))["state"] == "outside_scope"
    assert asyncio.run(tool.read_source(removed[0]))["state"] == "outside_scope"
    history = toolkit(
        agent_conn, tmp_path, policy, scope=SearchScope(topic_id="topic", history=True)
    )
    asyncio.run(history.initial_context())
    assert {source.doc_id for source in history.sources} == set(old + new)
    assert {source.doc_ids for source in history.sources} == {tuple(old), tuple(new)}
    explicit = toolkit(agent_conn, tmp_path, policy, scope=SearchScope(capture_id="old"))
    asyncio.run(explicit.initial_context())
    assert [source.doc_id for source in explicit.sources] == old


def test_stale_derivation_excluded_but_explicit_history_can_read(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["旧派生正文"], derivation="old-set")
    agent_conn.execute(
        "INSERT INTO derived_sets(derivation_id,capture_id,kind,revision,is_current) "
        "VALUES ('old-set','r-capture','extraction',1,0)"
    )
    agent_conn.execute(
        "INSERT INTO documents(doc_id,capture_id,ord,text) "
        "VALUES ('current','r-capture',1,'当前正文')"
    )
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_id for source in tool.sources] == ["current"]
    history = toolkit(
        agent_conn, tmp_path, policy, scope=SearchScope(history=True), resource_id="r"
    )
    asyncio.run(history.initial_context())
    assert len(history.sources) == 2
    assert all(len(source.doc_ids) == 1 for source in history.sources)


def test_notes_origin_separate_human_active_only(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["作者观点"])
    agent_conn.executemany(
        "INSERT INTO user_notes(note_id,resource_id,kind,body,author,status) "
        "VALUES (?,'r',?,?,?,?)",
        [
            ("human", "note", "我的不同看法", "user", "active"),
            ("agent", "suggestion", "未确认建议", "agent", "pending"),
            ("agent-active", "suggestion", "已处理建议信封", "agent", "active"),
            ("inactive", "note", "旧状态笔记", "user", "rejected"),
        ],
    )
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    notes = asyncio.run(tool.read_notes("r"))["notes"]
    assert len(notes) == 1
    assert notes[0]["origin"] == "user_note"
    assert notes[0]["text"] == "我的不同看法"
    assert notes[0]["doc_id"] is None
    assert asyncio.run(tool.read_source(ids[0]))["units"][0]["blocks"][0]["origin"] == "library"


def test_notes_keep_latest_fifty_human_entries_in_chronological_order(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["原作者正文"])
    agent_conn.executemany(
        "INSERT INTO user_notes(note_id,resource_id,kind,body,created_at) "
        "VALUES (?,'r','note',?,?)",
        [
            (f"note-{index:03}", f"我的收藏目的{index}", f"2026-10-08T00:00:{index:02}Z")
            for index in range(60)
        ],
    )
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    notes = asyncio.run(tool.read_notes("r"))["notes"]
    assert len(notes) == 50
    assert notes[0]["text"] == "我的收藏目的10"
    assert notes[-1]["text"] == "我的收藏目的59"


def test_web_disabled_and_file_intent_honest(agent_conn, tmp_path, policy):
    seed(agent_conn, "file", title="一个报告登记", intent="file_register")
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="file")
    context = asyncio.run(tool.initial_context())
    item = context["reading"][0]
    assert item["state"] == "body_missing"
    assert item["save_intent"] == "file_register"
    assert tool.sources[0].doc_id is None
    assert asyncio.run(tool.read_public_web("https://example.com"))["state"] == "disabled"
    assert asyncio.run(tool.search_public_web("安全"))["state"] == "disabled"


def test_read_budget_and_long_document_remainder_are_honest(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["正文" * 10_000])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert tool.coverage()["partial"] is True
    assert tool.coverage()["complete_blocks"] == 0
    rest = asyncio.run(tool.read_source(ids[0], offset=12_000))
    assert rest["next_offset"] is None
    assert tool.coverage()["complete_blocks"] == 1
    assert tool.coverage()["scope_complete"] is True


def test_credential_shapes_redacted_before_prompt_and_sources(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["普通正文 token=abcdefghijklmnopqrstuv ~/.secrets/private-key"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    context = json.dumps(asyncio.run(tool.initial_context()), ensure_ascii=False)
    assert "abcdefghijklmnopqrstuv" not in context
    assert ".secrets" not in context
    assert all("abcdefghijklmnopqrstuv" not in source.text for source in tool.sources)


def test_long_credential_assignment_cannot_leak_across_merged_source_boundary(
    agent_conn, tmp_path, policy
):
    seed(
        agent_conn,
        "r",
        texts=["正常正文。" * 450 + " token=" + "FAKE-CREDENTIAL-" * 200 + " 末尾观点。"],
    )
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    context = json.dumps(asyncio.run(tool.initial_context()), ensure_ascii=False)
    assert "FAKE-CREDENTIAL" not in context
    assert all("FAKE-CREDENTIAL" not in source.text for source in tool.sources)
    assert "末尾观点。" in "".join(source.text for source in tool.sources)


@pytest.mark.parametrize("credential,tail", [
    ("Bearer FAKEBEARERCREDENTIALDATA01234567", "CREDENTIALDATA01234567"),
    ("eyJ" + "A" * 24 + "." + "B" * 24 + "." + "C" * 24, "B" * 24),
])
def test_bare_credentials_cannot_leak_across_source_chunks(
    agent_conn, tmp_path, policy, credential, tail,
):
    seed(agent_conn, "r", texts=["正" * 2390 + " " + credential + " 正常末尾正文。"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    context = json.dumps(asyncio.run(tool.initial_context()), ensure_ascii=False)
    assert tail not in context
    assert all(tail not in source.text for source in tool.sources)
    assert "正常末尾正文。" in "".join(source.text for source in tool.sources)


def test_calculation_source_registered_only_for_successful_output(
    agent_conn, tmp_path, policy, monkeypatch,
):
    results = iter([{"state": "completed", "output": "391\n"},
                    {"state": "refused", "message": "隔离不可用"}])
    monkeypatch.setattr("siftark.agent.tools.run_command", lambda *a, **kw: next(results))
    tool = toolkit(agent_conn, tmp_path, policy)
    result = asyncio.run(tool.execute_command("expr 17 '*' 23"))
    assert result["source"]["origin"] == "calculation"
    assert "391" in result["source"]["text"]
    failed = asyncio.run(tool.execute_command("expr 17 '*' 23"))
    assert "source" not in failed and len(tool.sources) == 1


def test_mismatched_resource_capture_never_leaks_search(agent_conn, tmp_path, policy):
    seed(agent_conn, "inside", texts=["范围内正文"])
    seed(agent_conn, "outside", texts=["范围外特殊标记"])
    tool = toolkit(
        agent_conn,
        tmp_path,
        policy,
        resource_id="inside",
        scope=SearchScope(capture_id="outside-capture"),
    )
    assert asyncio.run(tool.search_library("特殊标记"))["hits"] == []
    assert asyncio.run(tool.list_resources())["items"] == []


def test_capture_bound_old_note_obeys_current_history_rules(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["旧正文"], capture="old")
    seed(agent_conn, "r", texts=["当前正文"], capture="new", captured_at="2026-10-09")
    agent_conn.execute(
        "INSERT INTO user_notes(note_id,resource_id,kind,body,capture_id) "
        "VALUES ('old-note','r','note','旧版本笔记','old')"
    )
    agent_conn.commit()
    current = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    assert asyncio.run(current.read_notes("r"))["notes"] == []
    history = toolkit(
        agent_conn,
        tmp_path,
        policy,
        resource_id="r",
        scope=SearchScope(history=True),
    )
    assert asyncio.run(history.read_notes("r"))["notes"][0]["text"] == "旧版本笔记"


def test_full_credential_headers_redacted():
    from siftark.agent.types import safe_text

    cases = [
        "Authorization: Bearer arbitrary-credential-value",
        "authorization: Basic arbitrary-credential-value",
        "Cookie: sessionid=arbitrary-credential-value; other=second-private-value",
        "pass_ticket=arbitrary-credential-value",
        "api_key=arbitrary-credential-value",
    ]
    for text in cases:
        assert "arbitrary-credential-value" not in safe_text(text)
        assert "second-private-value" not in safe_text(text)


def test_original_link_metadata_filters_encoded_credential_queries(agent_conn, tmp_path, policy):
    seed(agent_conn, "r", texts=["安全正文"])
    for key in ("%74oken", "api%5Fkey", "%63ookie", "%2574oken"):
        agent_conn.execute(
            "UPDATE captures SET submitted_url=?",
            ("https://example.com/article?" + key + "=FAKE-CREDENTIAL",),
        )
        tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
        context = asyncio.run(tool.initial_context())
        assert tool.sources[0].url == "https://example.com/article"
        assert "?" not in tool.sources[0].url
        assert "FAKE-CREDENTIAL" not in json.dumps(context)


def test_large_resource_has_next_page_without_character_budget_cutoff(
    agent_conn, tmp_path, policy,
):
    seed(agent_conn, 'r', texts=['小段正文内容。'] * 2002)
    tool = toolkit(agent_conn, tmp_path, policy, resource_id='r')
    first = asyncio.run(tool.read_resource('r'))
    assert first['next_offset'] == 2000
    assert first['coverage']['complete_blocks'] == 2000
    last = asyncio.run(tool.read_resource('r', offset=first['next_offset']))
    assert last['next_offset'] is None and last['coverage']['scope_complete'] is True
    assert len({did for source in tool.sources for did in source.doc_ids}) == 2002
