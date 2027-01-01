"""专题/段落批注/资源关系/建议确认流服务测试（R03-T20，验收 V27 后端半边）。

契约：docs/superpowers/specs/2026-10-06-url-knowledge-agent-contracts.md §1.4
（topics/topic_members/user_notes 协作列/relations 用户确认集）。全部离线
临时库；SQL 造数（直接插行，不跑抓取管道）；软移除/标签用 organize 真实
代码路径（互操作校验）。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.service import topics
from siftark.service.notes import attach_note, latest_note, list_notes
from siftark.service.organize import add_tag, soft_remove
from siftark.service.topics import (
    UnknownCapture,
    UnknownDocument,
    UnknownMember,
    UnknownRelation,
    UnknownSuggestion,
    UnknownTopic,
)


def _db(tmp_path) -> sqlite3.Connection:
    """空 v5 库（最新 schema：topics/user_notes 协作列已就绪）。"""
    return init_db(tmp_path / "catalog.sqlite")


def _seed_resource(
    conn: sqlite3.Connection,
    rid: str,
    *,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    created_at: str = "2026-01-01T00:00:00.000Z",
) -> None:
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id,"
        " content_type, title, created_at) VALUES (?, ?, ?, NULL, ?, ?, ?)",
        (rid, platform, f"{platform}://{rid}", content_type, title, created_at),
    )


def _seed_capture(
    conn: sqlite3.Connection,
    cid: str,
    rid: str,
    *,
    captured_at: str = "2026-01-02T00:00:00.000Z",
) -> None:
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, missing, dir)"
        " VALUES (?, ?, ?, ?, 'public', 'full_text', '[]', 'objects/x')",
        (cid, rid, f"https://example.com/{cid}", captured_at),
    )


def _seed_doc(
    conn: sqlite3.Connection, did: str, cid: str, ord: int, text: str
) -> None:
    conn.execute(
        "INSERT INTO documents (doc_id, capture_id, ord, text) VALUES (?, ?, ?, ?)",
        (did, cid, ord, text),
    )


def _seed_relation(
    conn: sqlite3.Connection, src: str, dst: str, rtype: str, note: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO relations (src_resource_id, dst_resource_id, type, note)"
        " VALUES (?, ?, ?, ?)",
        (src, dst, rtype, note),
    )


def _note_row(conn: sqlite3.Connection, note_id: str) -> sqlite3.Row:
    return conn.execute(
        "SELECT note_id, resource_id, kind, body, author, status, capture_id,"
        " doc_id, updated_at FROM user_notes WHERE note_id = ?",
        (note_id,),
    ).fetchone()


def _set_topic_updated_at(
    conn: sqlite3.Connection, topic_id: str, value: str
) -> None:
    conn.execute(
        "UPDATE topics SET updated_at = ? WHERE topic_id = ?", (value, topic_id)
    )


@pytest.fixture
def library(tmp_path) -> sqlite3.Connection:
    """三资源两专题基线库：r1（双 capture 带 docs）、r2（单 capture）、r3。"""
    conn = _db(tmp_path)
    _seed_resource(conn, "r1", title="文章一")
    _seed_resource(conn, "r2", title="文章二", platform="bilibili", content_type="video")
    _seed_resource(conn, "r3", title="文章三")
    _seed_capture(conn, "c1", "r1", captured_at="2026-01-02T00:00:00.000Z")
    _seed_doc(conn, "d1a", "c1", 0, "第一段")
    _seed_doc(conn, "d1b", "c1", 1, "第二段")
    _seed_capture(conn, "c2", "r1", captured_at="2026-03-01T00:00:00.000Z")
    _seed_doc(conn, "d2a", "c2", 0, "新版第一段")
    _seed_capture(conn, "c9", "r2", captured_at="2026-02-01T00:00:00.000Z")
    conn.commit()
    yield conn
    conn.close()


# ---------------------------------------------------------------------------
# 专题 CRUD
# ---------------------------------------------------------------------------


class TestTopicCrud:
    def test_create_strips_and_normalizes(self, library):
        summary = topics.create_topic(
            library, title="  R03 整理  ", description="  \n"
        )
        assert summary.title == "R03 整理"
        assert summary.description is None
        assert summary.member_count == 0 and summary.tags == ()

    def test_create_blank_title_rejected(self, library):
        for title in ("", "   \n\t "):
            with pytest.raises(ValueError, match="标题不能为空"):
                topics.create_topic(library, title=title)

    def test_rename_and_clear_description(self, library):
        created = topics.create_topic(library, title="旧名", description="旧说明")
        tid = created.topic_id
        renamed = topics.rename_topic(library, tid, "  新名 ")
        assert renamed.title == "新名" and renamed.description == "旧说明"
        cleared = topics.set_description(library, tid, "  ")
        assert cleared.description is None
        assert renamed.updated_at <= cleared.updated_at  # 落账单调

    def test_rename_blank_rejected(self, library):
        tid = topics.create_topic(library, title="t").topic_id
        with pytest.raises(ValueError, match="标题不能为空"):
            topics.rename_topic(library, tid, " ")

    def test_unknown_topic_lookup_error_sanitized(self, library):
        missing = "01AAAABBBBCCCCDDDEEEEFFFF"
        with pytest.raises(LookupError) as exc_info:
            topics.rename_topic(library, missing, "x")
        message = str(exc_info.value)
        assert missing[:8] in message and "…" in message
        assert missing not in message  # 整值不外泄

    def test_delete_topic_only_removes_topic_rows(self, library):
        tid = topics.create_topic(library, title="待删").topic_id
        topics.add_member(library, tid, "r1", reason="参考")
        note_id = topics.annotate(library, resource_id="r1", body="批注", capture_id="c1")
        topics.delete_topic(library, tid)
        with pytest.raises(UnknownTopic):
            topics.topic_details(library, tid)
        # 资源/批注/笔记全保留（契约 §1.4：删除专题不动资源与笔记）
        assert library.execute(
            "SELECT COUNT(*) FROM resources WHERE resource_id='r1'"
        ).fetchone()[0] == 1
        assert _note_row(library, note_id)["body"] == "批注"
        members = library.execute(
            "SELECT COUNT(*) FROM topic_members WHERE topic_id = ?", (tid,)
        ).fetchone()[0]
        assert members == 0

    def test_delete_unknown_topic(self, library):
        with pytest.raises(UnknownTopic):
            topics.delete_topic(library, "nope")

    def test_list_topics_order_and_counts(self, library):
        t_old = topics.create_topic(library, title="旧").topic_id
        t_new = topics.create_topic(library, title="新").topic_id
        topics.add_member(library, t_old, "r1")
        topics.add_member(library, t_old, "r2")
        add_tag(library, "r1", "检索")
        add_tag(library, "r2", "检索")
        add_tag(library, "r2", "视频")
        # 固定 updated_at 消除毫秒精度并列（测试可直接写库）
        _set_topic_updated_at(library, t_old, "2026-01-01T00:00:00.000Z")
        _set_topic_updated_at(library, t_new, "2026-02-01T00:00:00.000Z")
        library.commit()
        summaries = topics.list_topics(library)
        assert [s.topic_id for s in summaries] == [t_new, t_old]  # updated_at DESC
        old = summaries[1]
        assert old.member_count == 2
        assert old.tags == (
            topics.TagCount(tag="检索", count=2),
            topics.TagCount(tag="视频", count=1),
        )  # 与 organize.all_tags 同源聚合形态

    def test_topic_details_member_order_and_removed_flag(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r1", reason="一")
        topics.add_member(library, tid, "r2", reason="二")
        soft_remove(library, "r2")
        details = topics.topic_details(library, tid)
        assert [m.resource_id for m in details.members] == ["r1", "r2"]
        assert details.members[1].removed is True
        assert details.members[1].effective_title == "文章二"
        assert details.members[1].reason == "二"


# ---------------------------------------------------------------------------
# 专题成员
# ---------------------------------------------------------------------------


class TestMembers:
    def test_add_member_reason_and_sort_keys(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        assert topics.add_member(library, tid, "r1", reason=" 核心参考 ")
        details = topics.topic_details(library, tid)
        assert details.members[0].reason == "核心参考"
        assert details.members[0].sort_key == 0
        topics.add_member(library, tid, "r2")
        assert topics.topic_details(library, tid).members[1].sort_key == 1

    def test_add_member_unknown_topic_or_resource(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        with pytest.raises(UnknownTopic):
            topics.add_member(library, "nope", "r1")
        with pytest.raises(LookupError, match="资源不存在"):
            topics.add_member(library, tid, "ghost")

    def test_add_member_idempotent_updates_reason(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        first = topics.add_member(library, tid, "r1", reason="旧理由")
        second = topics.add_member(library, tid, "r1", reason="新理由")
        assert first.created is True and second.created is False
        details = topics.topic_details(library, tid)
        assert len(details.members) == 1
        assert details.members[0].reason == "新理由"

    def test_add_member_repeat_without_reason_keeps_reason(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r1", reason="理由")
        topics.add_member(library, tid, "r1")  # 粗心重放不清空理由
        assert topics.topic_details(library, tid).members[0].reason == "理由"

    def test_soft_removed_resource_can_join_and_is_flagged(self, library):
        soft_remove(library, "r3")
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r3")  # 不报错
        topics.add_member(library, tid, "r1")
        summary = topics.list_topics(library)[0]
        assert summary.member_count == 2
        assert summary.removed_member_count == 1
        assert topics.topic_details(library, tid).members[0].removed is True

    def test_remove_member_keeps_resource_state(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r1")
        topics.remove_member(library, tid, "r1")
        assert topics.topic_details(library, tid).members == ()
        assert library.execute(
            "SELECT COUNT(*) FROM resources WHERE resource_id='r1'"
        ).fetchone()[0] == 1

    def test_remove_unknown_member(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        with pytest.raises(UnknownMember):
            topics.remove_member(library, tid, "r1")
        with pytest.raises(UnknownTopic):
            topics.remove_member(library, "nope", "r1")

    def test_reorder_members_requires_permutation(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r1")
        topics.add_member(library, tid, "r2")
        topics.add_member(library, tid, "r3")
        assert topics.reorder_members(library, tid, ["r3", "r1", "r2"]) == 3
        assert [m.resource_id for m in topics.topic_details(library, tid).members] == [
            "r3",
            "r1",
            "r2",
        ]
        with pytest.raises(ValueError, match="缺 1 个成员"):
            topics.reorder_members(library, tid, ["r1", "r2"])
        with pytest.raises(ValueError, match="重复"):
            topics.reorder_members(library, tid, ["r1", "r1", "r2", "r3"])
        with pytest.raises(UnknownMember):
            topics.reorder_members(library, tid, ["r1", "r2", "r3", "ghost"])


# ---------------------------------------------------------------------------
# 范围适配（SearchScope 专题维度 / 问答范围共用）
# ---------------------------------------------------------------------------


class TestScopeAdapters:
    def test_topic_resource_ids_excludes_removed_by_default(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r1")
        topics.add_member(library, tid, "r3")
        soft_remove(library, "r3")
        assert topics.topic_resource_ids(library, tid) == ("r1",)
        assert topics.topic_resource_ids(library, tid, include_removed=True) == (
            "r1",
            "r3",
        )

    def test_topic_resource_ids_unknown_topic(self, library):
        with pytest.raises(UnknownTopic):
            topics.topic_resource_ids(library, "nope")

    def test_topic_scope_note_counts(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        assert topics.topic_scope_note(library, tid) == "专题成员 0 个（默认有效 0，软移除 0）"
        topics.add_member(library, tid, "r1")
        topics.add_member(library, tid, "r3")
        soft_remove(library, "r3")
        assert topics.topic_scope_note(library, tid) == "专题成员 2 个（默认有效 1，软移除 1）"

    def test_topic_resource_ids_follows_member_order(self, library):
        tid = topics.create_topic(library, title="专题").topic_id
        topics.add_member(library, tid, "r2")
        topics.add_member(library, tid, "r1")
        assert topics.topic_resource_ids(library, tid) == ("r2", "r1")
        topics.reorder_members(library, tid, ["r1", "r2"])
        assert topics.topic_resource_ids(library, tid) == ("r1", "r2")


# ---------------------------------------------------------------------------
# 段落批注（V27：重抓后旧 capture 旧 doc_id 原位置保留）
# ---------------------------------------------------------------------------


class TestAnnotations:
    def test_annotate_binds_capture_and_doc(self, library):
        note_id = topics.annotate(
            library,
            resource_id="r1",
            body=" 关键定义 ",
            capture_id="c1",
            doc_id="d1a",
        )
        row = _note_row(library, note_id)
        assert row["kind"] == "note" and row["author"] == "user"
        assert row["status"] == "active"
        assert row["capture_id"] == "c1" and row["doc_id"] == "d1a"
        assert row["body"] == "关键定义"
        assert row["updated_at"] is not None

    def test_annotate_doc_only_derives_capture(self, library):
        note_id = topics.annotate(
            library, resource_id="r1", body="批注", doc_id="d1b"
        )
        row = _note_row(library, note_id)
        assert row["capture_id"] == "c1" and row["doc_id"] == "d1b"

    def test_annotate_resource_level_without_capture(self, library):
        note_id = topics.annotate(library, resource_id="r1", body="资源级")
        row = _note_row(library, note_id)
        assert row["capture_id"] is None and row["doc_id"] is None

    def test_annotate_blank_body_rejected(self, library):
        with pytest.raises(ValueError, match="正文不能为空"):
            topics.annotate(library, resource_id="r1", body="  ")

    def test_annotate_unknown_doc_or_capture(self, library):
        with pytest.raises(UnknownDocument):
            topics.annotate(library, resource_id="r1", body="x", doc_id="ghost")
        with pytest.raises(UnknownCapture):
            topics.annotate(library, resource_id="r1", body="x", capture_id="ghost")

    def test_annotate_mismatch_and_foreign_capture(self, library):
        with pytest.raises(ValueError, match="不匹配"):
            topics.annotate(
                library, resource_id="r1", body="x", capture_id="c2", doc_id="d1a"
            )
        with pytest.raises(ValueError, match="不属于该资源"):
            topics.annotate(library, resource_id="r1", body="x", capture_id="c9")

    def test_refetch_keeps_old_capture_annotations(self, library):
        """V27 主链：批注绑旧 capture/doc，重抓（新 capture c2）后仍可按旧 capture 查出。"""
        topics.annotate(
            library, resource_id="r1", body="旧版批注", capture_id="c1", doc_id="d1a"
        )
        # 模拟重抓：再插一个更新的 capture（夹具已含 c2=2026-03 新版本）
        groups = topics.list_annotations(library, "r1")
        assert [g.capture_id for g in groups] == ["c1"]
        old_group = topics.resource_annotations(library, "r1", "c1")
        assert old_group.captured_at == "2026-01-02T00:00:00.000Z"
        assert old_group.items[0].doc_id == "d1a"
        assert old_group.items[0].doc_ord == 0
        assert old_group.items[0].body == "旧版批注"
        # 新 capture 单视图：空组壳可用（UI 新旧对照）
        new_group = topics.resource_annotations(library, "r1", "c2")
        assert new_group.items == () and new_group.capture_id == "c2"

    def test_list_annotations_groups_newest_capture_first(self, library):
        topics.annotate(library, resource_id="r1", body="旧批注A", capture_id="c1")
        topics.annotate(library, resource_id="r1", body="旧批注B", capture_id="c1")
        topics.annotate(library, resource_id="r1", body="新批注", capture_id="c2")
        groups = topics.list_annotations(library, "r1")
        assert [g.capture_id for g in groups] == ["c2", "c1"]
        assert [a.body for a in groups[1].items] == ["旧批注A", "旧批注B"]

    def test_resource_level_notes_not_in_annotation_view(self, library):
        attach_note(library, "r1", "资源级备注", source="manual")
        topics.annotate(library, resource_id="r1", body="段落批注", capture_id="c1")
        groups = topics.list_annotations(library, "r1")
        assert len(groups) == 1
        assert [a.body for a in groups[0].items] == ["段落批注"]

    def test_resource_annotations_unknown_or_foreign(self, library):
        with pytest.raises(UnknownCapture):
            topics.resource_annotations(library, "r1", "ghost")
        with pytest.raises(ValueError, match="不属于该资源"):
            topics.resource_annotations(library, "r1", "c9")


# ---------------------------------------------------------------------------
# 资源关系（用户确认集写；结构关系只读）
# ---------------------------------------------------------------------------


class TestRelations:
    def test_add_relation_creates_row(self, library):
        result = topics.add_relation(
            library, src="r1", dst="r2", rtype="supports", note=" 论据 "
        )
        assert result.created is True
        row = library.execute(
            "SELECT src_resource_id, dst_resource_id, type, note FROM relations"
        ).fetchone()
        assert (row["src_resource_id"], row["dst_resource_id"]) == ("r1", "r2")
        assert row["type"] == "supports" and row["note"] == "论据"

    def test_add_relation_idempotent_updates_note(self, library):
        topics.add_relation(library, src="r1", dst="r2", rtype="related")
        again = topics.add_relation(
            library, src="r1", dst="r2", rtype="related", note="补充说明"
        )
        assert again.created is False
        count = library.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
        note = library.execute(
            "SELECT note FROM relations WHERE src_resource_id='r1'"
            " AND dst_resource_id='r2' AND type='related'"
        ).fetchone()["note"]
        assert count == 1 and note == "补充说明"

    def test_add_relation_rejects_structural_and_unknown_types(self, library):
        for rtype in ("part_of", "embedded_in", "repost", "bogus"):
            with pytest.raises(ValueError, match="封闭集"):
                topics.add_relation(library, src="r1", dst="r2", rtype=rtype)

    def test_add_relation_rejects_self_and_unknown(self, library):
        with pytest.raises(ValueError, match="同一资源"):
            topics.add_relation(library, src="r1", dst="r1", rtype="related")
        with pytest.raises(LookupError, match="资源不存在"):
            topics.add_relation(library, src="r1", dst="ghost", rtype="related")

    def test_list_relations_bidirectional_grouped(self, library):
        _seed_relation(library, "r1", "r9col", "part_of")  # 结构：r1 是合集分集
        _seed_relation(library, "r2", "r1", "embedded_in", "内嵌")  # 结构：r2 嵌入 r1 文
        topics.add_relation(library, src="r1", dst="r2", rtype="supports", note="论据")
        topics.add_relation(library, src="r3", dst="r1", rtype="contradicts")
        library.commit()
        groups = topics.list_relations(library, "r1")
        assert {i.rtype for i in groups.structural} == {"part_of", "embedded_in"}
        assert {i.rtype for i in groups.user_confirmed} == {"supports", "contradicts"}
        outgoing = [i for i in groups.user_confirmed if i.direction == "outgoing"]
        incoming = [i for i in groups.user_confirmed if i.direction == "incoming"]
        assert [(i.dst, i.rtype) for i in outgoing] == [("r2", "supports")]
        assert [(i.src, i.rtype) for i in incoming] == [("r3", "contradicts")]
        structural_in = [i for i in groups.structural if i.direction == "incoming"]
        assert structural_in[0].note == "内嵌"

    def test_list_relations_marks_removed_other_side(self, library):
        topics.add_relation(library, src="r1", dst="r3", rtype="related")
        soft_remove(library, "r3")
        groups = topics.list_relations(library, "r1")
        assert groups.user_confirmed[0].other_removed is True  # 保留但标注，无悬挂删除

    def test_remove_relation_user_type_only(self, library):
        topics.add_relation(library, src="r1", dst="r2", rtype="related")
        topics.remove_relation(library, src="r1", dst="r2", rtype="related")
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0

    def test_remove_relation_structural_rejected(self, library):
        _seed_relation(library, "r1", "rcol", "part_of")
        for rtype in ("part_of", "embedded_in"):
            with pytest.raises(ValueError, match="结构关系"):
                topics.remove_relation(
                    library, src="r1", dst="rcol", rtype=rtype
                )

    def test_remove_relation_missing_row(self, library):
        with pytest.raises(UnknownRelation):
            topics.remove_relation(library, src="r1", dst="r2", rtype="related")


# ---------------------------------------------------------------------------
# Agent 建议确认流
# ---------------------------------------------------------------------------


class TestSuggestions:
    def test_suggest_note_pending_row_shape(self, library):
        note_id = topics.suggest_note(
            library, resource_id="r1", body="建议笔记", basis="两文互证"
        )
        row = _note_row(library, note_id)
        assert row["kind"] == "suggestion"
        assert row["author"] == "agent" and row["status"] == "pending"
        envelope = json.loads(row["body"])
        assert envelope == {
            "basis": "两文互证",
            "suggest": "note",
            "text": "建议笔记",
        }

    def test_suggest_note_validation(self, library):
        with pytest.raises(ValueError, match="正文不能为空"):
            topics.suggest_note(library, resource_id="r1", body=" ", basis="b")
        with pytest.raises(ValueError, match="basis"):
            topics.suggest_note(library, resource_id="r1", body="x", basis=" ")
        with pytest.raises(LookupError, match="资源不存在"):
            topics.suggest_note(library, resource_id="ghost", body="x", basis="b")

    def test_pending_suggestions_invisible_in_notes_views(self, library):
        """pending 不进 list_notes/latest_note 默认视图（kind 分层，notes.py 零改动）。"""
        topics.suggest_note(library, resource_id="r1", body="待确认", basis="b")
        assert list_notes(library, "r1") == []
        assert latest_note(library, "r1") is None
        count = library.execute(
            "SELECT COUNT(*) FROM user_notes WHERE kind='note'"
        ).fetchone()[0]
        assert count == 0

    def test_suggest_relation_writes_no_relations_row(self, library):
        topics.suggest_relation(
            library, src="r1", dst="r2", rtype="supports", basis="引用一致"
        )
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0

    def test_suggest_relation_validation(self, library):
        with pytest.raises(ValueError, match="封闭集"):
            topics.suggest_relation(
                library, src="r1", dst="r2", rtype="part_of", basis="b"
            )
        with pytest.raises(ValueError, match="同一资源"):
            topics.suggest_relation(
                library, src="r1", dst="r1", rtype="related", basis="b"
            )

    def test_decide_accept_note_materializes_user_note(self, library):
        suggestion_id = topics.suggest_note(
            library, resource_id="r1", body="好观点", basis="两文互证"
        )
        decision = topics.decide_suggestion(library, suggestion_id, accept=True)
        assert decision.status == "active"
        assert decision.note_id is not None and decision.note_id != suggestion_id
        materialized = _note_row(library, decision.note_id)
        assert materialized["kind"] == "note" and materialized["author"] == "user"
        assert materialized["body"] == "好观点"
        # 物化笔记进既有视图；建议行留档（信封与 basis 不丢）
        assert latest_note(library, "r1")["body"] == "好观点"
        suggestion = _note_row(library, suggestion_id)
        assert suggestion["status"] == "active"
        assert json.loads(suggestion["body"])["basis"] == "两文互证"

    def test_decide_accept_relation_writes_relations_now(self, library):
        suggestion_id = topics.suggest_relation(
            library, src="r1", dst="r2", rtype="supports", basis="引用一致"
        )
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0
        decision = topics.decide_suggestion(library, suggestion_id, accept=True)
        assert decision.relation_written is True
        row = library.execute(
            "SELECT src_resource_id, dst_resource_id, type, note FROM relations"
        ).fetchone()
        assert (row["src_resource_id"], row["dst_resource_id"], row["type"]) == (
            "r1",
            "r2",
            "supports",
        )
        assert row["note"] is None  # agent 依据留在建议行，不冒充用户备注

    def test_decide_accept_relation_idempotent_existing_row(self, library):
        topics.add_relation(library, src="r1", dst="r2", rtype="supports")
        suggestion_id = topics.suggest_relation(
            library, src="r1", dst="r2", rtype="supports", basis="重复建议"
        )
        decision = topics.decide_suggestion(library, suggestion_id, accept=True)
        assert decision.relation_written is False  # 幂等：不重复插
        assert decision.status == "active"
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 1

    def test_decide_reject_no_materialization(self, library):
        note_suggestion = topics.suggest_note(
            library, resource_id="r1", body="拒收", basis="b"
        )
        rel_suggestion = topics.suggest_relation(
            library, src="r1", dst="r2", rtype="related", basis="b"
        )
        assert topics.decide_suggestion(library, note_suggestion, accept=False).status == (
            "rejected"
        )
        assert topics.decide_suggestion(library, rel_suggestion, accept=False).status == (
            "rejected"
        )
        assert list_notes(library, "r1") == []
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0
        assert _note_row(library, note_suggestion)["status"] == "rejected"

    def test_decide_twice_rejected(self, library):
        suggestion_id = topics.suggest_note(
            library, resource_id="r1", body="x", basis="b"
        )
        topics.decide_suggestion(library, suggestion_id, accept=True)
        with pytest.raises(ValueError, match="不可重复决定"):
            topics.decide_suggestion(library, suggestion_id, accept=False)

    def test_decide_unknown_or_not_suggestion(self, library):
        with pytest.raises(UnknownSuggestion):
            topics.decide_suggestion(library, "ghost", accept=True)
        plain = attach_note(library, "r1", "普通笔记", source="manual")
        with pytest.raises(ValueError, match="不是 Agent 建议行"):
            topics.decide_suggestion(library, plain.note_id, accept=True)

    def test_decide_by_agent_rejected(self, library):
        suggestion_id = topics.suggest_note(
            library, resource_id="r1", body="x", basis="b"
        )
        with pytest.raises(ValueError, match="决策者"):
            topics.decide_suggestion(
                library, suggestion_id, accept=True, by="agent"
            )

    def test_decide_corrupt_envelope_no_dirty_writes(self, library):
        """信封损坏 → 如实 ValueError，不写 relations、状态保持 pending。"""
        suggestion_id = new_ulid()
        library.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author,"
            " status) VALUES (?, 'r1', 'suggestion', ?, 'agent', 'pending')",
            (suggestion_id, "不是 JSON"),
        )
        with pytest.raises(ValueError, match="信封"):
            topics.decide_suggestion(library, suggestion_id, accept=True)
        assert _note_row(library, suggestion_id)["status"] == "pending"
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0

    def test_decide_envelope_structural_rtype_rejected(self, library):
        suggestion_id = new_ulid()
        payload = json.dumps(
            {"basis": "b", "dst": "r2", "rtype": "part_of", "src": "r1", "suggest": "relation"}
        )
        library.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author,"
            " status) VALUES (?, 'r1', 'suggestion', ?, 'agent', 'pending')",
            (suggestion_id, payload),
        )
        with pytest.raises(ValueError, match="封闭集"):
            topics.decide_suggestion(library, suggestion_id, accept=True)
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0

    def test_list_suggestions_filters(self, library):
        pending_a = topics.suggest_note(library, resource_id="r1", body="a", basis="b")
        pending_b = topics.suggest_relation(
            library, src="r2", dst="r3", rtype="related", basis="b"
        )
        assert [s.note_id for s in topics.list_suggestions(library)] == [
            pending_b,
            pending_a,
        ]  # 新→旧
        only_r1 = topics.list_suggestions(library, "r1")
        assert [s.note_id for s in only_r1] == [pending_a]
        assert only_r1[0].suggest == "note" and only_r1[0].text == "a"
        topics.decide_suggestion(library, pending_b, accept=False)
        rejected = topics.list_suggestions(library, status="rejected")
        assert [s.note_id for s in rejected] == [pending_b]
        assert rejected[0].rtype == "related" and rejected[0].src == "r2"
        with pytest.raises(ValueError, match="封闭集"):
            topics.list_suggestions(library, status="bogus")

    def test_list_suggestions_lenient_on_corrupt_body(self, library):
        library.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author,"
            " status) VALUES ('broken', 'r1', 'suggestion', '{{{', 'agent', 'pending')"
        )
        rows = topics.list_suggestions(library, "r1")
        assert rows[0].note_id == "broken"
        assert rows[0].suggest is None and rows[0].basis == "{{{"


# ---------------------------------------------------------------------------
# 事务边界（notes.py「调用方管」惯例：写方法零 BEGIN/COMMIT）
# ---------------------------------------------------------------------------


class TestTransactionBoundary:
    def test_rollback_discards_uncommitted_writes(self, library):
        topics.create_topic(library, title="未提交专题")
        assert len(topics.list_topics(library)) == 1  # 同连接可见
        library.rollback()
        assert topics.list_topics(library) == ()  # 调用方 ROLLBACK 即整批丢弃

    def test_commit_survives_reopen(self, tmp_path, library):
        tid = topics.create_topic(library, title="持久专题").topic_id
        topics.annotate(library, resource_id="r1", body="持久批注", capture_id="c1")
        library.commit()
        library.close()
        reopened = init_db(tmp_path / "catalog.sqlite")
        try:
            assert [s.title for s in topics.list_topics(reopened)] == ["持久专题"]
            groups = topics.list_annotations(reopened, "r1")
            assert groups[0].items[0].body == "持久批注"
            assert topics.topic_details(reopened, tid).title == "持久专题"
        finally:
            reopened.close()

    def test_decide_accept_is_atomic_under_caller_rollback(self, library):
        """accept 关系建议 = 状态落账 + 写 relations 两条写：调用方回滚即整体消失。"""
        suggestion_id = topics.suggest_relation(
            library, src="r1", dst="r2", rtype="supports", basis="引用一致"
        )
        library.commit()  # 建议行先落库（上一请求边界）
        decision = topics.decide_suggestion(library, suggestion_id, accept=True)
        assert decision.relation_written is True
        library.rollback()  # 本请求异常 → 整批回滚
        assert library.execute("SELECT COUNT(*) FROM relations").fetchone()[0] == 0
        assert _note_row(library, suggestion_id)["status"] == "pending"
