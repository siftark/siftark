"""个人元数据检索测试（R03-T09）：V12 反例全链 + origins 路由 + 修改同步。

V12 冻结反例（probes.py:79-98 / probes.json user_metadata）：
``capture_note/manual_note/custom_title`` 三类搜索 0 命中、
``original_title/tag`` 可命中——修复后三类全部可搜且命中带 origin
（user_note/user_title），original_title/tag 仍可命中。

设计要点（与实现同步锁定）：

- **写入零同步**：个人元数据不写 documents（避免污染摘要输入
  ``summarize/pipeline._load_spans``、webui 阅读器、capture 级向量重建等
  无 origin 过滤的 documents 消费方），检索通道直读 user_notes /
  resource_user_state——表即索引，改名/改备注/加标签即时生效；
- **笔记默认检索面**：全部 ``kind='note', author='user', status='active'``
  行（R02 冻结「插入新行+旧行不动」没有 superseded 类；V12 的
  capture_note 本就是较早行，仍须可搜），同资源多条命中取最新匹配行；
- **title_override 是 last-write-wins 单值列**：被覆盖的旧命名不可检索
  （无历史可开）；来源原始标题恒走来源元数据通道（改名后仍可命中）；
- **origins 路由**（T08 假门重构）：source→标题/作者/日期、
  user_note→笔记/标签、user_title→个人命名；混合=并集。
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import httpx
import pytest

from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.search.keyword import search_keyword
from siftark.search.retrieval import search_scoped
from siftark.search.scope import SearchScope
from siftark.service import ClipService, LibraryConfig
from siftark.service.notes import attach_note
from siftark.service.organize import (
    add_tag,
    remove_tag,
    restore,
    set_read_status,
    set_title_override,
    soft_remove,
)

# V12 探针标记（与冻结 probes.py 同名同值）
F6 = "CAPTURE_NOTE_UNIQUE_F6"
P3 = "MANUAL_NOTE_UNIQUE_P3"
H2 = "CUSTOM_TITLE_UNIQUE_H2"
S5 = "TAG_UNIQUE_S5"
ORIGINAL_TITLE = "来源标题"

BASE = "https://93.184.216.34"
_PARA = "这是用于正文提取的正常文章段落。" * 45
_HTML = (
    "<html><head><title>来源标题</title></head><body><article>"
    f"<h1>HEADING_UNIQUE_X7</h1><p>{_PARA}</p>"
    "</article></body></html>"
)


def _handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text=_HTML, headers={"content-type": "text/html"})


@pytest.fixture
def v12(tmp_path: Path) -> tuple[ClipService, str]:
    """V12 探针态服务库（probes.py:79-98 配方逐字平移）：

    capture_url(note=F6) → set_title_override(H2) → add_tag(S5) →
    attach_note(P3, manual)。返回 ``(service, resource_id)``。
    """
    service = ClipService(
        LibraryConfig(tmp_path / "v12root"), transport=httpx.MockTransport(_handler)
    )
    result = service.capture_url(BASE + "/article", note=F6)
    rid = result.resource_id
    with service.catalog_connection() as conn:
        set_title_override(conn, rid, H2)
        add_tag(conn, rid, S5)
        conn.execute("BEGIN")
        attach_note(conn, rid, P3, source="manual")
        conn.commit()
    return service, rid


class TestV12ProbeRegression:
    """V12 冻结反例回归（服务层全链：capture → 个人整理 → search）。"""

    def test_three_metadata_types_searchable_with_origin(self, v12) -> None:
        """服务层 SearchHit 尚未透出 origin/channel（主控接线项，见交付报告）
        ——服务层断言命中数+snippet 前缀，origin/channel 经统一出口在服务
        自己写出的库上断言。"""
        service, rid = v12
        for marker, prefix in (
            (F6, "笔记："),
            (P3, "笔记："),
            (H2, "个人命名："),
        ):
            outcome = service.search(marker)
            assert outcome.total == 1, marker
            hit = outcome.hits[0]
            assert hit.resource_id == rid
            assert hit.doc_id is None  # 资源级命中不造 span
            assert hit.snippet.startswith(prefix)
        with service.catalog_connection() as conn:
            for marker, origin, channel in (
                (F6, "user_note", "user_note"),
                (P3, "user_note", "user_note"),
                (H2, "user_title", "user_title"),
            ):
                scoped = search_scoped(conn, marker)
                assert scoped.total == 1, marker
                assert scoped.hits[0].origin == origin
                assert scoped.hits[0].channel == channel

    def test_original_title_and_tag_still_hit(self, v12) -> None:
        service, _rid = v12
        outcome = service.search(ORIGINAL_TITLE)
        assert outcome.total == 1
        assert outcome.hits[0].snippet.startswith("来源标题")
        outcome = service.search(S5)
        assert outcome.total == 1
        assert outcome.hits[0].snippet.startswith("标签：")
        with service.catalog_connection() as conn:
            assert search_scoped(conn, ORIGINAL_TITLE).hits[0].origin == "source"
            assert search_scoped(conn, S5).hits[0].origin == "user_note"

    def test_snippets_labeled_by_kind(self, v12) -> None:
        service, _rid = v12
        assert service.search(P3).hits[0].snippet.startswith("笔记：")
        assert service.search(H2).hits[0].snippet.startswith("个人命名：")
        assert service.search(S5).hits[0].snippet.startswith("标签：")

    def test_note_writes_never_touch_capture_artifacts(self, v12) -> None:
        """铁律 4 半边：笔记/改名/标签不改变 capture 原件（表内 sha256 +
        盘上文件字节双重断言）。"""
        service, rid = v12
        with service.catalog_connection() as conn:
            rows = conn.execute(
                "SELECT a.artifact_id, a.kind, a.path, a.sha256, a.bytes"
                " FROM artifacts a JOIN captures c ON c.capture_id = a.capture_id"
                " WHERE c.resource_id = ? ORDER BY a.artifact_id",
                (rid,),
            ).fetchall()
            capture_dir = conn.execute(
                "SELECT dir FROM captures WHERE resource_id = ?", (rid,)
            ).fetchone()["dir"]
        assert rows, "capture 应产出原件 artifacts"
        assert capture_dir, "capture 应登记 dir"

        def _dir_facts() -> list[tuple[str, str]]:
            return sorted(
                (
                    str(p.relative_to(service.cfg.library_root)),
                    hashlib.sha256(p.read_bytes()).hexdigest(),
                )
                for p in (service.cfg.library_root / capture_dir).rglob("*")
                if p.is_file()
            )

        before = [
            (r["artifact_id"], r["kind"], r["sha256"], r["bytes"]) for r in rows
        ]
        files_before = _dir_facts()
        # 再做一轮个人整理写操作
        with service.catalog_connection() as conn:
            conn.execute("BEGIN")
            attach_note(conn, rid, "追加备注不影响原件", source="manual")
            conn.commit()
            set_title_override(conn, rid, "SECOND_TITLE_X1")
            add_tag(conn, rid, "SECOND_TAG_Z9")
        with service.catalog_connection() as conn:
            rows_after = conn.execute(
                "SELECT a.artifact_id, a.kind, a.sha256, a.bytes"
                " FROM artifacts a JOIN captures c ON c.capture_id = a.capture_id"
                " WHERE c.resource_id = ? ORDER BY a.artifact_id",
                (rid,),
            ).fetchall()
        after = [
            (r["artifact_id"], r["kind"], r["sha256"], r["bytes"]) for r in rows_after
        ]
        assert after == before
        files_after = _dir_facts()
        assert files_after == files_before


# ---------------------------------------------------------------------------
# 引擎级：origins 路由矩阵 + 修改同步（SQL 直造 tmp 库）
# ---------------------------------------------------------------------------


def _seed(
    conn: sqlite3.Connection,
    *,
    resource_id: str,
    capture_id: str | None = None,
    title: str | None = None,
    body: str | None = None,
    body_origin: str | None = None,
    captured_at: str = "2026-10-05T00:00:00Z",
) -> None:
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id,"
        " content_type, title) VALUES (?, 'web', ?, NULL, 'article', ?)",
        (resource_id, f"https://example.com/{resource_id}", title),
    )
    if capture_id is not None:
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url,"
            " captured_at, access_state, coverage_mode, dir)"
            " VALUES (?, ?, ?, ?, 'public', 'full_text', 'objects/fake')",
            (capture_id, resource_id, f"https://example.com/{resource_id}", captured_at),
        )
    if body is not None:
        doc_id = new_ulid()
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text)"
            " VALUES (?, ?, 0, NULL, NULL, ?)",
            (doc_id, capture_id, body),
        )
        if body_origin is not None:
            conn.execute(
                "UPDATE documents SET origin = ? WHERE doc_id = ?",
                (body_origin, doc_id),
            )


@pytest.fixture
def routed(tmp_path: Path) -> sqlite3.Connection:
    """五资源路由语料（每资源一类命中面，marker 互不重叠）：

    - r-note：用户笔记 marker；- r-title：个人命名 marker；- r-tag：标签；
    - r-src：来源正文（origin=NULL=source）marker；- r-asr：origin='asr'
      正文 marker；- r-meta：来源标题 marker（无正文）。
    """
    conn = init_db(tmp_path / "catalog.sqlite")
    _seed(conn, resource_id="rNote00000001", capture_id="cNote1", title="笔记资源", body="正文甲")
    _seed(conn, resource_id="rTitle0000001", capture_id="cTitle1", title="命名资源", body="正文乙")
    _seed(conn, resource_id="rTag00000001", capture_id="cTag1", title="标签资源", body="正文丙")
    _seed(
        conn,
        resource_id="rSrc00000001",
        capture_id="cSrc1",
        title="来源资源",
        body="BODY_SRC_MARKER_K4",
    )
    _seed(
        conn,
        resource_id="rAsr00000001",
        capture_id="cAsr1",
        title="转写资源",
        body="BODY_ASR_MARKER_M7",
        body_origin="asr",
    )
    _seed(conn, resource_id="rMeta0000001", capture_id="cMeta1", title="TITLE_META_MARKER_N8")
    attach_note(conn, "rNote00000001", "NOTE_MARKER_A1 收藏理由：给未来自己")
    set_title_override(conn, "rTitle0000001", "TITLE_OVERRIDE_MARKER_B2")
    add_tag(conn, "rTag00000001", "TAG_MARKER_C3")
    conn.commit()
    return conn


def _rids(conn: sqlite3.Connection, query: str, scope: SearchScope | None = None) -> set[str]:
    outcome = search_scoped(conn, query, scope)
    return {h.resource_id for h in outcome.hits}


class TestOriginsRouting:
    """T08 假门重构：origins 显式时按通道路由（不再整体停用资源级通道）。"""

    def test_default_none_runs_all_channels(self, routed) -> None:
        assert "rNote00000001" in _rids(routed, "NOTE_MARKER_A1")
        assert "rTitle0000001" in _rids(routed, "TITLE_OVERRIDE_MARKER_B2")
        assert "rTag00000001" in _rids(routed, "TAG_MARKER_C3")
        assert "rSrc00000001" in _rids(routed, "BODY_SRC_MARKER_K4")
        assert "rAsr00000001" in _rids(routed, "BODY_ASR_MARKER_M7")
        assert "rMeta0000001" in _rids(routed, "TITLE_META_MARKER_N8")

    def test_source_only_keeps_source_channels_only(self, routed) -> None:
        scope = SearchScope(origins=("source",))
        # source 归属：来源正文（NULL=source）+ 来源标题
        assert "rSrc00000001" in _rids(routed, "BODY_SRC_MARKER_K4", scope)
        assert "rMeta0000001" in _rids(routed, "TITLE_META_MARKER_N8", scope)
        # 个人元数据不命中
        assert _rids(routed, "NOTE_MARKER_A1", scope) == set()
        assert _rids(routed, "TITLE_OVERRIDE_MARKER_B2", scope) == set()
        assert _rids(routed, "TAG_MARKER_C3", scope) == set()
        # 非 source 来源正文按 origin 过滤（r-asr 不进 source 结果）
        assert _rids(routed, "BODY_ASR_MARKER_M7", scope) == set()

    def test_user_note_only_hits_notes_and_tags(self, routed) -> None:
        scope = SearchScope(origins=("user_note",))
        assert _rids(routed, "NOTE_MARKER_A1", scope) == {"rNote00000001"}
        assert _rids(routed, "TAG_MARKER_C3", scope) == {"rTag00000001"}
        assert _rids(routed, "TITLE_OVERRIDE_MARKER_B2", scope) == set()
        assert _rids(routed, "BODY_SRC_MARKER_K4", scope) == set()
        assert _rids(routed, "TITLE_META_MARKER_N8", scope) == set()

    def test_user_title_only_hits_override(self, routed) -> None:
        scope = SearchScope(origins=("user_title",))
        assert _rids(routed, "TITLE_OVERRIDE_MARKER_B2", scope) == {"rTitle0000001"}
        assert _rids(routed, "NOTE_MARKER_A1", scope) == set()

    def test_mixed_origins_union(self, routed) -> None:
        scope = SearchScope(origins=("source", "user_note", "user_title", "asr"))
        assert _rids(routed, "NOTE_MARKER_A1", scope) == {"rNote00000001"}
        assert _rids(routed, "TITLE_OVERRIDE_MARKER_B2", scope) == {"rTitle0000001"}
        assert _rids(routed, "TAG_MARKER_C3", scope) == {"rTag00000001"}
        assert _rids(routed, "BODY_SRC_MARKER_K4", scope) == {"rSrc00000001"}
        assert _rids(routed, "BODY_ASR_MARKER_M7", scope) == {"rAsr00000001"}
        assert _rids(routed, "TITLE_META_MARKER_N8", scope) == {"rMeta0000001"}

    def test_hit_origin_labels_per_channel(self, routed) -> None:
        outcome = search_scoped(routed, "NOTE_MARKER_A1")
        assert outcome.hits[0].origin == "user_note"
        outcome = search_scoped(routed, "TITLE_OVERRIDE_MARKER_B2")
        assert outcome.hits[0].origin == "user_title"
        outcome = search_scoped(routed, "BODY_ASR_MARKER_M7")
        assert outcome.hits[0].origin == "asr"
        outcome = search_scoped(routed, "BODY_SRC_MARKER_K4")
        assert outcome.hits[0].origin == "source"  # origin NULL 行按 source 归一


class TestRenameAndNoteSync:
    """修改同步：表即索引（写入零同步）——改名/改备注/加摘标签即时生效。"""

    def test_rename_replaces_old_override_hits(self, routed) -> None:
        set_title_override(routed, "rTitle0000001", "TITLE_RENAMED_D5")
        assert _rids(routed, "TITLE_RENAMED_D5") == {"rTitle0000001"}
        # 旧命名不再命中（title_override 单值列 last-write-wins，无历史可开）
        assert _rids(routed, "TITLE_OVERRIDE_MARKER_B2") == set()

    def test_clear_override_restores_source_title_only(self, routed) -> None:
        set_title_override(routed, "rTitle0000001", "TITLE_RENAMED_D5")
        set_title_override(routed, "rTitle0000001", "   ")  # 空白=清除
        assert _rids(routed, "TITLE_RENAMED_D5") == set()
        # 来源原始标题仍可命中（V12：original_title 语义）
        assert "rTitle0000001" in _rids(routed, "命名资源")

    def test_new_note_text_hits_immediately(self, routed) -> None:
        attach_note(routed, "rNote00000001", "SECOND_NOTE_E6 换个说法的收藏理由", source="manual")
        assert _rids(routed, "SECOND_NOTE_E6") == {"rNote00000001"}

    def test_old_note_rows_remain_searchable_append_only(self, routed) -> None:
        """R02 冻结语义锁定：手动改备注=追加行、旧行 active 不动——旧文本
        依旧默认可搜（V12 的 capture_note 正是较早行；库内无 superseded
        标记，「旧文本不再命中」与 V12 反例修复互斥，取反例修复为准）。"""
        attach_note(routed, "rNote00000001", "SECOND_NOTE_E6 换个说法", source="manual")
        assert _rids(routed, "NOTE_MARKER_A1") == {"rNote00000001"}
        assert _rids(routed, "SECOND_NOTE_E6") == {"rNote00000001"}

    def test_latest_matching_row_wins_per_resource(self, routed) -> None:
        """同资源多条笔记匹配同一查询：单命中取最新匹配行。"""
        attach_note(routed, "rNote00000001", "收藏理由MARKER第二版", source="manual")
        outcome = search_scoped(routed, "收藏理由")
        assert outcome.total == 1
        assert "第二版" in outcome.hits[0].snippet

    def test_remove_tag_kills_tag_hit(self, routed) -> None:
        assert _rids(routed, "TAG_MARKER_C3") == {"rTag00000001"}
        remove_tag(routed, "rTag00000001", "TAG_MARKER_C3")
        assert _rids(routed, "TAG_MARKER_C3") == set()

    def test_agent_and_nonactive_notes_never_searchable(self, routed) -> None:
        """agent 建议（pending）与已拒绝行不进检索（契约 §2.2
        agent_suggestion 默认不进检索）。"""
        conn = routed
        for author, status, marker in (
            ("agent", "pending", "AGENT_PENDING_MARKER_F8"),
            ("agent", "active", "AGENT_ACTIVE_MARKER_G9"),
            ("user", "rejected", "USER_REJECTED_MARKER_H1"),
        ):
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status)"
                " VALUES (?, 'rNote00000001', 'note', ?, ?, ?)",
                (new_ulid(), marker, author, status),
            )
        conn.commit()
        assert _rids(conn, "AGENT_PENDING_MARKER_F8") == set()
        assert _rids(conn, "AGENT_ACTIVE_MARKER_G9") == set()
        assert _rids(conn, "USER_REJECTED_MARKER_H1") == set()


class TestUserChannelScopeFiltering:
    """个人元数据通道走资源级 scope（软移除/范围维度同样生效）。"""

    def test_soft_removed_resource_invisible_until_explicit(self, routed) -> None:
        soft_remove(routed, "rNote00000001")
        assert _rids(routed, "NOTE_MARKER_A1") == set()
        assert _rids(routed, "NOTE_MARKER_A1", SearchScope(removed=True)) == {
            "rNote00000001"
        }
        restore(routed, "rNote00000001")
        assert _rids(routed, "NOTE_MARKER_A1") == {"rNote00000001"}

    def test_platform_and_read_status_apply_to_user_channels(self, routed) -> None:
        assert _rids(routed, "NOTE_MARKER_A1", SearchScope(platforms=("bilibili",))) == set()
        assert _rids(routed, "NOTE_MARKER_A1", SearchScope(platforms=("web",))) == {
            "rNote00000001"
        }
        set_read_status(routed, "rNote00000001", "read")
        assert _rids(routed, "NOTE_MARKER_A1", SearchScope(read_status="read")) == {
            "rNote00000001"
        }
        assert _rids(routed, "NOTE_MARKER_A1", SearchScope(read_status="unread")) == set()

    def test_capture_pin_scopes_note_channel(self, routed) -> None:
        outcome = search_scoped(
            routed, "NOTE_MARKER_A1", SearchScope(capture_id="cNote1")
        )
        assert {h.resource_id for h in outcome.hits} == {"rNote00000001"}
        outcome = search_scoped(
            routed, "NOTE_MARKER_A1", SearchScope(capture_id="cTitle1")
        )
        assert outcome.total == 0  # 钉在别的 capture 上不越界

    def test_history_flag_is_noop_for_notes(self, routed) -> None:
        """笔记无派生集合维度：history 开关不改变笔记命中面（语义锁定）。"""
        base = _rids(routed, "NOTE_MARKER_A1")
        widened = _rids(routed, "NOTE_MARKER_A1", SearchScope(history=True))
        assert base == widened == {"rNote00000001"}

    def test_body_hit_beats_user_metadata_family(self, routed) -> None:
        """正文已命中的资源不重复计元数据族命中（P1 标题路语义迁移）。"""
        attach_note(routed, "rSrc00000001", "备注里也有 BODY_SRC_MARKER_K4", source="manual")
        outcome = search_scoped(routed, "BODY_SRC_MARKER_K4")
        rsrc_hits = [h for h in outcome.hits if h.resource_id == "rSrc00000001"]
        assert len(rsrc_hits) == 1
        assert rsrc_hits[0].doc_id is not None  # 正文命中优先

    def test_per_resource_single_hit_priority_user_note_first(self, routed) -> None:
        """同资源笔记+标签+个人命名同时匹配：每资源一条，user_note 优先。"""
        attach_note(routed, "rTag00000001", "共享标记J2的笔记", source="manual")
        set_title_override(routed, "rTag00000001", "共享标记J2的命名")
        add_tag(routed, "rTag00000001", "共享标记J2的标签")
        outcome = search_scoped(routed, "共享标记J2")
        tag_resource_hits = [h for h in outcome.hits if h.resource_id == "rTag00000001"]
        assert len(tag_resource_hits) == 1
        assert tag_resource_hits[0].channel == "user_note"
        assert tag_resource_hits[0].snippet.startswith("笔记：")


class TestLegacyPathCompat:
    """legacy filters 路径（scope=None）与旧版本库兼容。"""

    def test_legacy_path_finds_user_metadata(self, routed) -> None:
        outcome = search_keyword(routed, "NOTE_MARKER_A1")
        assert outcome.total == 1 and outcome.hits[0].origin == "user_note"
        outcome = search_keyword(routed, "TITLE_OVERRIDE_MARKER_B2")
        assert outcome.total == 1 and outcome.hits[0].origin == "user_title"

    def test_v2_library_legacy_search_skips_user_channels(self, tmp_path: Path) -> None:
        """v2 老库（无 documents.origin/user_notes 协作列/resource_user_state）
        legacy 路径照常检索；个人通道按 schema 探测跳过（不炸、不静默丢
        来源通道）。"""
        from siftark.catalog.db import connect, migrate

        conn = connect(tmp_path / "v2.sqlite")
        try:
            migrate(conn, target=2)
            conn.execute(
                "INSERT INTO resources (resource_id, platform, native_id, part_id,"
                " content_type, title) VALUES ('rV2000000001', 'web', 'x', NULL,"
                " 'article', '老库标题')"
            )
            conn.execute(
                "INSERT INTO captures (capture_id, resource_id, submitted_url,"
                " captured_at, access_state, coverage_mode, dir)"
                " VALUES ('cV2000000001', 'rV2000000001', 'u', '2026-10-05T00:00:00Z',"
                " 'public', 'full_text', 'objects/fake')"
            )
            conn.execute(
                "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms,"
                " text) VALUES ('dV2000000001', 'cV2000000001', 0, NULL, NULL, '老库正文句')"
            )
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body)"
                " VALUES ('nV2000000001', 'rV2000000001', 'note', '老库备注')"
            )
            conn.commit()
            outcome = search_keyword(conn, "老库正文句")
            assert outcome.total == 1 and outcome.hits[0].origin == "source"
            outcome = search_keyword(conn, "老库标题")
            assert outcome.total == 1  # 来源元数据通道照常
            outcome = search_keyword(conn, "老库备注")
            assert outcome.total == 0  # 无协作列 → 个人通道跳过
        finally:
            conn.close()


class TestSaveSiteNoteDoubleLanding:
    """T09 独立审查信息级补测 + T16 低-4 修正：save_site 备注双落点
    （documents 行 + user_notes 行同文并存）的检索去重——正文命中抑制
    元数据族，同资源单命中不双计。T16 起 documents 副本 origin='user_note'
    （用户内容不再标为来源正文；origins={source} 不再命中该行）。"""

    def test_site_note_double_landing_single_hit(self, tmp_path: Path) -> None:
        marker = "SITEDOUBLE9 站点备注独有词"
        service = ClipService(LibraryConfig(tmp_path / "siteroot"))
        service.save_site("https://www.example.com/", note=marker)
        # 双落点实证：documents（origin='user_note'，经 FTS 触发器进索引）
        # 与 user_notes（capture 备注）各一行
        with service.catalog_connection() as conn:
            n_docs = conn.execute("SELECT COUNT(*) FROM documents WHERE text LIKE '%SITEDOUBLE9%'").fetchone()[0]  # noqa: E501
            n_notes = conn.execute("SELECT COUNT(*) FROM user_notes WHERE body LIKE '%SITEDOUBLE9%'").fetchone()[0]  # noqa: E501
        assert n_docs == 1, "site 备注应落 documents（正文可搜性延续）"
        assert n_notes == 1, "site 备注应同时落 user_notes（笔记通道）"
        # 检索面：同资源单命中（正文通道胜出，user_note 命中被抑制）
        outcome = service.search(marker)
        assert outcome.total == 1
        assert len(outcome.hits) == 1
        hit = outcome.hits[0]
        assert hit.doc_id is not None, "正文通道命中（documents 行造 span）"
        assert hit.origin == "user_note", "T16：documents 副本如实标 user_note"
