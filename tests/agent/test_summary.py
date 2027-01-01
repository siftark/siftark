"""Append-only summaries, exact paragraph references and intent cache invalidation."""

import json

import pytest
from tests.summarize.smlib import FakeLlmProvider, seed_article_resource

from siftark.agent.summary import cache_key, summarize_with_agent
from siftark.agent.types import AgentPoint, AgentResult, AgentSource
from siftark.application.brief import point_doc_id, summary_brief
from siftark.application.experience import resource_experience
from siftark.summarize.artifacts import persist_summary
from siftark.summarize.citations import CitationCheck


@pytest.mark.parametrize("category", [
    "output_truncated", "budget_exceeded", "tool_budget", "context_limit", "evidence_unverified",
])
def test_summary_retains_actual_agent_failure_category(tmp_path, monkeypatch, category):
    from siftark.agent.types import AgentError

    seeded = seed_article_resource(tmp_path)

    def fail(*args, **kwargs):
        raise AgentError(category, "fixed public message")

    monkeypatch.setattr("siftark.agent.runtime.run_agent", fail)
    result = summarize_with_agent(seeded.conn, library_root=seeded.library_root,
                                  policy=seeded.policy, provider=FakeLlmProvider([]),
                                  resource_id=seeded.resource_id, capture_id=seeded.capture_id)
    assert not result.ok and result.error_category == category


def test_intent_changes_generate_new_summary_old_bytes_and_sources_survive(tmp_path, monkeypatch):
    seeded = seed_article_resource(tmp_path)
    provider = FakeLlmProvider([], model_id="fake-flash")
    source = AgentSource(
        "来源1",
        "library",
        "教程",
        "教程与组件版本。",
        resource_id=seeded.resource_id,
        capture_id=seeded.capture_id,
        doc_id=seeded.doc_ids[0],
        ord=0,
    )
    questions = []

    def fake_run(conn, **kwargs):
        questions.append(kwargs["question"])
        return AgentResult(
            answer_md="教程与组件版本。[来源1]",
            sources=(source,),
            overview="教程与组件版本。[来源1]",
            points=(AgentPoint("为部署准备组件清单。", ("来源1",)),),
            takeaway="按清单检查组件。",
            coverage={"blocks_used": 3, "total_blocks": 3, "chars": 120, "semantic_review": "ok"},
        )

    monkeypatch.setattr("siftark.agent.runtime.run_agent", fake_run)
    args = {
        "library_root": seeded.library_root,
        "policy": seeded.policy,
        "provider": provider,
        "resource_id": seeded.resource_id,
        "capture_id": seeded.capture_id,
    }
    first = summarize_with_agent(seeded.conn, **args)
    assert first.ok and first.prompt_version == 6
    path = seeded.library_root / "objects" / seeded.resource_id / first.summary_path
    original_bytes = path.read_bytes()
    key_before = cache_key(seeded.conn, seeded.capture_id, provider)
    reused = summarize_with_agent(seeded.conn, **args)
    assert reused.ok and reused.cost_calls == 0 and len(questions) == 1
    assert path.read_bytes() == original_bytes
    assert seeded.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 2
    seeded.conn.execute(
        "INSERT INTO user_notes(note_id,resource_id,kind,body) "
        "VALUES('intent',?,'note','我收藏是为了部署前核对版本')",
        (seeded.resource_id,),
    )
    seeded.conn.commit()
    assert cache_key(seeded.conn, seeded.capture_id, provider) != key_before
    newer = summarize_with_agent(seeded.conn, **args)
    assert newer.ok and newer.summary_path != first.summary_path
    assert "部署前核对版本" in questions[-1]
    assert path.read_bytes() == original_bytes
    assert (
        seeded.conn.execute("SELECT COUNT(*) FROM artifacts WHERE kind='summary'").fetchone()[0]
        == 2
    )
    manifest = json.loads(
        (seeded.library_root / "objects" / seeded.resource_id / "manifest.json").read_text()
    )
    assert len(manifest["artifacts"]) == 4
    evidence = [art for art in manifest["artifacts"] if art["kind"] == "note"]
    assert all(
        (seeded.library_root / "objects" / seeded.resource_id / art["path"]).is_file()
        for art in evidence
    )
    seeded.conn.close()


def test_first_paragraph_reference_is_exact_and_readable(tmp_path, monkeypatch):
    seeded = seed_article_resource(tmp_path)
    from siftark.agent.summary import _render

    source = AgentSource(
        "来源1",
        "library",
        "教程",
        "原文",
        resource_id=seeded.resource_id,
        capture_id=seeded.capture_id,
        doc_id=seeded.doc_ids[0],
        ord=0,
    )
    result = AgentResult(
        "概述",
        sources=(source,),
        overview="概述",
        points=(AgentPoint("先检查环境。", ("来源1",)),),
        takeaway="收藏收获",
        coverage={"blocks_used": 3, "total_blocks": 3},
    )
    rendered = _render(
        result,
        {
            "capture_id": seeded.capture_id,
            "blocks": [{}, {}, {}],
            "capture": {"coverage_complete": 1},
        },
    )
    point = summary_brief(rendered).points[0]
    assert point_doc_id(point) == seeded.doc_ids[0]
    assert f"(#rd-{seeded.doc_ids[0]})" in rendered
    persist_summary(
        seeded.conn,
        seeded.library_root,
        resource_id=seeded.resource_id,
        capture_id=seeded.capture_id,
        summary_text=rendered,
        model_revision="fake-flash",
        check=CitationCheck(True, 1, 1, (), ()),
        dropped_points=(),
        number_warnings=(),
        prompt_version=6,
        filename="summary-agent-test.md",
    )
    from types import SimpleNamespace

    service = SimpleNamespace(
        cfg=SimpleNamespace(library_root=seeded.library_root), policy=seeded.policy
    )
    experience = resource_experience(seeded.conn, service, seeded.resource_id)
    assert f"focus={seeded.doc_ids[0]}" in experience["points"][0]["href"]
    assert f"focus={seeded.doc_ids[1]}" not in experience["points"][0]["href"]
    seeded.conn.close()


def test_personal_notes_keep_their_source_type():
    from siftark.agent.summary import _render

    result = AgentResult(
        "回答", sources=(AgentSource("来源1", "user_note", "收藏意图", "我想了解部署方法"),),
        overview="根据收藏意图整理", points=(AgentPoint("关注部署方法。", ("来源1",)),),
    )
    text = _render(result, {"blocks": [], "capture": {"coverage_complete": 1}})
    assert "（个人笔记）" in text and "来源1 · 个人笔记" in text
    assert "联网补充" not in text and "来源1 · 收藏原文" not in text


def test_cached_grouped_source_requires_every_contributing_document(tmp_path):
    from dataclasses import replace

    from siftark.agent.summary import _basis, _usable

    seeded = seed_article_resource(tmp_path)
    source = AgentSource(
        "来源1", "library", "教程", "组件清单", resource_id=seeded.resource_id,
        capture_id=seeded.capture_id, doc_id=seeded.doc_ids[0], doc_ids=tuple(seeded.doc_ids),
    )
    result = AgentResult(
        "回答", overview="概述", sources=(source,),
        points=(AgentPoint("检查清单。", ("来源1",)),),
    )
    basis = _basis(seeded.conn, seeded.capture_id)
    assert _usable(result, basis)
    invalid = replace(result, sources=(replace(source, doc_ids=(*source.doc_ids, "other")),))
    assert not _usable(invalid, basis)
    assert not _usable(replace(result, sources=(replace(invalid.sources[0], origin="user_note"),)),
                       basis)
    note = replace(source, origin="user_note", doc_id=None, doc_ids=())
    assert _usable(replace(result, sources=(note,)), basis)
    seeded.conn.close()
