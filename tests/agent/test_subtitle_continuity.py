"""A subtitle line is a fragment, not a complete citation paragraph."""

from __future__ import annotations

import asyncio
import json

import pytest
from tests.agent.conftest import seed
from tests.agent.test_tools import toolkit


def subtitles(conn, texts, *, origin="ai_subtitle"):
    ids = seed(conn, "r", texts=texts)
    conn.execute("UPDATE documents SET origin=? WHERE capture_id='r-capture'", (origin,))
    conn.commit()
    return ids


@pytest.mark.parametrize("origin", ["ai_subtitle", "manual_subtitle", "asr"])
def test_short_subtitles_keep_a_method_and_its_continuation_together(
    agent_conn, tmp_path, policy, origin
):
    texts = ["已读背景。"] * 39 + ["必须认真证明这个方向", "能否帮助工程师理解产品价值。"]
    ids = subtitles(agent_conn, texts, origin=origin)
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    before = agent_conn.total_changes
    units = asyncio.run(tool.initial_context())["reading"][0]["units"]
    assert agent_conn.total_changes == before
    assert len(units) == 1
    source = tool.sources[0]
    assert "必须认真证明这个方向能否帮助工程师理解产品价值。" in source.text
    assert source.doc_ids == tuple(ids)
    assert source.doc_id == ids[0] and source.ord == 0
    assert source.start_ms == 0 and source.end_ms == 41_000
    assert source.transcription_unverified
    assert [part["doc_id"] for part in units[0]["block_positions"]] == ids
    assert tool.coverage()["complete_blocks"] == len(ids)


def test_subtitle_windows_are_bounded_and_do_not_borrow_the_next_source(
    agent_conn, tmp_path, policy
):
    ids = subtitles(agent_conn, ["字幕。"] * 320 + ["下一段独有的事实。"])
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_id for source in tool.sources] == ids[::160]
    assert [did for source in tool.sources for did in source.doc_ids] == ids
    assert all(len(source.doc_ids) <= 160 and len(source.text) <= 2400
               for source in tool.sources)
    assert all("下一段独有的事实" not in source.text for source in tool.sources[:-1])
    assert tool.coverage()["complete_blocks"] == 321
    assert tool.coverage()["scope_complete"]


def test_long_subtitle_windows_still_stop_at_character_ceiling(agent_conn, tmp_path, policy):
    ids = subtitles(agent_conn, ["完整文字" * 100] * 20)
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert len(tool.sources) > 1
    assert all(len(source.text) <= 2400 for source in tool.sources)
    assert [did for source in tool.sources for did in source.doc_ids] == ids
    assert tool.coverage()["complete_blocks"] == 20


@pytest.mark.parametrize("key", ["speaker", "speaker_id", "speaker_label"])
def test_explicit_speaker_changes_split_subtitle_windows(
    agent_conn, tmp_path, policy, key
):
    ids = subtitles(agent_conn, ["我参与了项目。"] * 45)
    for index, did in enumerate(ids):
        agent_conn.execute("UPDATE documents SET meta=? WHERE doc_id=?",
                           (json.dumps({key: "甲" if index < 41 else "乙"}), did))
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_ids for source in tool.sources] == [tuple(ids[:41]), tuple(ids[41:])]
    assert all(source.transcription_unverified for source in tool.sources)


@pytest.mark.parametrize("meta", ["{broken", "[]", '"unknown"'])
def test_unparseable_speaker_metadata_never_merges_different_documents(
    agent_conn, tmp_path, policy, meta
):
    ids = subtitles(agent_conn, ["一个说法。", "另一个说法。"])
    agent_conn.execute("UPDATE documents SET meta=?", (meta,))
    agent_conn.commit()
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_ids for source in tool.sources] == [(ids[0],), (ids[1],)]


def test_subtitle_budget_cutoff_never_credits_unread_continuation(
    agent_conn, tmp_path, policy, monkeypatch
):
    ids = subtitles(agent_conn, ["已读。", "未读的邻接事实。"])
    monkeypatch.setattr("siftark.agent.tools.MAX_READ_CHARS", len("已读。"))
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.read_source(ids[0], neighbors=1))
    assert tool.sources[0].doc_ids == (ids[0],)
    assert tool.sources[0].end_ms is None
    assert tool.sources[0].text == "已读。"
    assert tool.coverage()["complete_blocks"] == 1
    assert tool.coverage()["partial"]
    asyncio.run(tool.read_source(ids[0], neighbors=1))
    assert all(ids[1] not in source.doc_ids for source in tool.sources)


def test_subtitle_windows_preserve_capture_and_missing_block_boundaries(
    agent_conn, tmp_path, policy
):
    old = subtitles(agent_conn, ["旧版本观点。"] * 42)
    new = seed(agent_conn, "r", capture="new-capture", texts=["新版本观点。"] * 42,
               captured_at="2026-10-08T01:00:00Z")
    agent_conn.execute("UPDATE documents SET origin='ai_subtitle'")
    agent_conn.execute("DELETE FROM documents WHERE doc_id=?", (new[20],))
    agent_conn.commit()
    from siftark.search.scope import SearchScope

    tool = toolkit(agent_conn, tmp_path, policy, scope=SearchScope(history=True), resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_ids for source in tool.sources] == [
        tuple(old), tuple(new[:20]), tuple(new[21:]),
    ]
    assert tool.coverage()["complete_blocks"] == 83


def test_non_transcription_content_keeps_its_smaller_window(agent_conn, tmp_path, policy):
    ids = seed(agent_conn, "r", texts=["普通文档。"] * 41)
    tool = toolkit(agent_conn, tmp_path, policy, resource_id="r")
    asyncio.run(tool.initial_context())
    assert [source.doc_ids for source in tool.sources] == [tuple(ids[:40]), tuple(ids[40:])]
    assert not any(source.transcription_unverified for source in tool.sources)
