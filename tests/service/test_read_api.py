"""R03-T14：有界只读 MCP 契约的服务层装配（read_api）。

全部离线：tmp_path 临时库（init_db）、程序化构造 120+ 资源清单 fixture
与 205 块长文 fixture（与 test_reader_nav 同形态）、零网络、零真实库根、
零凭证。

验收口径（简报「验收」节 = V17/V19 服务层半边）：

- 长文：list_resources 分页不漏不重（100+ 资源）；read_documents 翻完
  不漏不重；section 过滤；around 邻接首尾有界；
- get_resource_details：多 capture 资源 current 标注正确（失败重抓不
  挤掉可读旧版本）；notes 含 pending agent 建议 status；attachments 仅
  描述（不回内容）；
- 历史 doc_id：read_documents 经 around 进历史集合时块带 current=False
  + revision（reader_nav 已保证——本测试锁序列化不丢字段）；
- 恶意 HTML/恶意文件名：数据形态直出、附件文件名原样描述（无路径拼接）；
- 预算越界：ValueError 消息脱敏（参数值可回显）；cursor 坏值/范围变化
  → 脱敏固定文案错误。
"""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from siftark.catalog import init_db
from siftark.contracts import ContentBlock
from siftark.service import read_api
from siftark.service.indexing import write_blocks, write_document_spans
from siftark.service.orchestrator import SearchHit
from siftark.service.quality import upsert_quality
from siftark.service.read_api import (
    BadCursorError,
    ScopeMismatchError,
    get_resource_details,
    hit_kind,
    list_resources,
    read_documents,
    read_outline,
)

# ---------------------------------------------------------------------------
# 夹具与造数
# ---------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """假库根（select_capture 的 tier2 探测根；目录本身可以不存在）。"""
    return tmp_path / "libroot"


def seed_capture(
    c: sqlite3.Connection,
    *,
    resource_id: str = "res-1",
    capture_id: str = "cap-1",
    captured_at: str = "2026-10-06T00:00:00Z",
    coverage_mode: str = "full_text",
    coverage_complete: int = 1,
) -> None:
    """造一行 resources（幂等，同资源多 capture 复用）+ captures 行。"""
    c.execute("BEGIN")
    c.execute(
        "INSERT OR IGNORE INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, 'web', ?, NULL, 'article')",
        (resource_id, f"https://example.com/{resource_id}"),
    )
    c.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
        "access_state, adapter, coverage_mode, coverage_complete, dir) "
        "VALUES (?, ?, ?, ?, 'authenticated', 'web', ?, ?, ?)",
        (
            capture_id,
            resource_id,
            f"https://example.com/{resource_id}",
            captured_at,
            coverage_mode,
            coverage_complete,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    c.commit()


def add_resource(
    c: sqlite3.Connection,
    rid: str,
    *,
    platform: str = "web",
    content_type: str = "article",
    title: str | None = None,
    save_intent: str | None = None,
    capture_at: str | None = "2026-02-01T00:00:00Z",
    coverage_mode: str = "full_text",
    coverage_complete: int = 1,
) -> None:
    """造一行 resources（capture_at=None → 无 capture 资源）。"""
    c.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, "
        "title, save_intent) VALUES (?, ?, ?, NULL, ?, ?, ?)",
        (rid, platform, f"https://example.com/{rid}", content_type, title, save_intent),
    )
    if capture_at is not None:
        c.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at, "
            "access_state, adapter, coverage_mode, coverage_complete, dir) "
            "VALUES (?, ?, ?, ?, 'public', 'web', ?, ?, ?)",
            (
                f"cap-{rid}",
                rid,
                f"https://example.com/{rid}",
                capture_at,
                coverage_mode,
                coverage_complete,
                f"objects/{rid}/captures/cap-{rid}",
            ),
        )


def set_state(
    c: sqlite3.Connection,
    rid: str,
    *,
    read_status: str | None = None,
    removed: bool = False,
    title_override: str | None = None,
    pinned: bool = False,
) -> None:
    """造/覆盖 resource_user_state 行（五列全写；seed_library 可能已有稀疏行）。"""
    c.execute(
        "INSERT OR REPLACE INTO resource_user_state (resource_id, read_status, pinned, removed_at, "
        "title_override, updated_at) VALUES (?, COALESCE(?, 'unread'), ?, ?, ?, "
        "strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
        (rid, read_status, 1 if pinned else 0, "2026-10-01T00:00:00Z" if removed else None,
         title_override),
    )
    c.commit()


def seed_library(c: sqlite3.Connection, count: int = 120) -> dict[str, str]:
    """120+ 资源清单 fixture：captured_at 分钟级单调（updated_at 两小时梯度）、
    平台/类型/意图轮转、部分已读；返回 rid → updated_at 期望映射。"""
    updated: dict[str, str] = {}
    for i in range(count):
        rid = f"res-{i:03d}"
        capture_at = f"2026-02-01T{i // 60:02d}:{i % 60:02d}:00Z"
        add_resource(
            c,
            rid,
            platform=["web", "bilibili", "douyin"][i % 3],
            content_type="article" if i % 2 == 0 else "video",
            title=f"标题 {i:03d}",
            save_intent="page" if i % 4 == 0 else None,
            capture_at=capture_at,
            coverage_complete=0 if i % 6 == 0 else 1,
        )
        updated[rid] = capture_at
        if i % 5 == 0:
            c.execute(
                "INSERT INTO resource_user_state (resource_id, read_status) VALUES (?, 'read')",
                (rid,),
            )
    c.commit()
    return updated


def expected_order(updated: dict[str, str]) -> list[str]:
    """契约 §3.2 排序的期望序：updated_at 降序 + resource_id 平局锚。"""
    pairs = sorted((ts, rid) for rid, ts in updated.items())
    pairs.sort(key=lambda p: p[0], reverse=True)  # 稳定排序保平局 rid 升序
    return [rid for _, rid in pairs]


def mk(text: str, ord_: int, *, kind: str = "paragraph", **kwargs) -> ContentBlock:
    kwargs.setdefault("anchor", f"b-{ord_:06d}")
    return ContentBlock(text=text, kind=kind, ord=ord_, **kwargs)


def long_article_blocks() -> list[ContentBlock]:
    """205 块长文（与 test_reader_nav 同形态：3 章 + 嵌套子节 + 结构块）。"""
    blocks: list[ContentBlock] = []

    def add(text: str, kind: str = "paragraph", section: tuple[str, ...] = (), **kw) -> None:
        blocks.append(mk(text, len(blocks), kind=kind, section=section, **kw))

    for i in range(11):
        add(f"INTRO_PLAIN_P{i} 引言段落")
    add("第一章 起源", kind="heading", section=("第一章 起源",))
    for i in range(70):
        add(f"CH1_PARA_{i} 第一章正文", section=("第一章 起源",))
    add("第二章 演进", kind="heading", section=("第二章 演进",))
    for i in range(35):
        add(f"CH2_PARA_{i} 第二章正文", section=("第二章 演进",))
    add("2.1 关键转折", kind="heading", section=("第二章 演进", "2.1 关键转折"))
    for i in range(35):
        add(f"CH2_SUB_PARA_{i} 子节正文", section=("第二章 演进", "2.1 关键转折"))
    add("第三章 实践", kind="heading", section=("第三章 实践",))
    for i in range(46):
        add(f"CH3_PARA_{i} 第三章正文", section=("第三章 实践",))
    add(
        "TABLE_ROW_R1 指标 | 数值",
        kind="table_row",
        section=("第三章 实践",),
        meta={"headers": ["指标", "数值"]},
    )
    add(
        "CODE_SNIPPET_Z9 print('hello')",
        kind="code_block",
        section=("第三章 实践",),
        meta={"language": "python"},
    )
    add("LIST_ITEM_L1 列表一", kind="list_item", section=("第三章 实践",))
    add("LIST_ITEM_L2 列表二", kind="list_item", section=("第三章 实践",))
    return blocks


def doc_by_text(c: sqlite3.Connection, capture_id: str, needle: str) -> str:
    rows = c.execute(
        "SELECT doc_id, text FROM documents WHERE capture_id=? AND text LIKE ?",
        (capture_id, f"%{needle}%"),
    ).fetchall()
    matches = [r["doc_id"] for r in rows if needle in r["text"]]
    assert len(matches) == 1, f"fixture 独有词 {needle!r} 命中 {len(matches)} 行"
    return matches[0]


# ---------------------------------------------------------------------------
# list_resources
# ---------------------------------------------------------------------------


class TestListResources:
    def test_pagination_no_gap_no_dup_120(self, conn):
        """120 资源翻三页（50+50+20）：不漏不重、顺序=updated_at 降序+
        resource_id 平局锚（契约 §3.2），total 恒 120。"""
        updated = seed_library(conn)
        expected = expected_order(updated)
        collected: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = list_resources(conn, cursor=cursor)
            assert page.total == 120
            assert page.consistency is None
            collected.extend(item.resource_id for item in page.items)
            pages += 1
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        assert pages == 3
        assert collected == expected  # 不漏不重 + 序冻结
        assert len(set(collected)) == 120

    def test_item_fields_and_title_override(self, conn):
        updated = seed_library(conn)
        set_state(conn, "res-100", title_override="我的个人命名")
        first = list_resources(conn, cursor=None, limit=1).items
        assert first[0].resource_id == "res-119"  # 最新 updated_at
        assert first[0].title == "标题 119"
        # title_override 优先于来源标题（有效标题语义）
        item = next(
            it for it in list_resources(conn, limit=100).items if it.resource_id == "res-100"
        )
        assert item.title == "我的个人命名"
        assert item.platform == "bilibili" and item.content_type == "article"
        assert item.save_intent == "page"  # res-100: 100%4==0
        assert item.updated_at == updated["res-100"]

    def test_quality_digest_forms(self, conn):
        add_resource(conn, "res-a", capture_at="2026-03-01T00:00:00Z", coverage_complete=1)
        add_resource(
            conn,
            "res-b",
            capture_at="2026-03-02T00:00:00Z",
            coverage_mode="metadata_only",
            coverage_complete=0,
        )
        add_resource(conn, "res-nocap", capture_at=None)  # 无 capture（任务未完成）
        page = list_resources(conn, limit=10)
        digest = {item.resource_id: item.quality_digest for item in page.items}
        assert digest["res-b"] == "metadata_only·不完整"
        assert digest["res-a"] == "full_text·完整"
        assert digest["res-nocap"] == "无 capture"
        # updated_at 回退：无 capture 资源用 resources.created_at（now，最新）排最前
        assert page.items[0].resource_id == "res-nocap"

    def test_updated_at_prefers_latest_capture_and_tiebreak_by_id(self, conn):
        """updated_at=最新 capture 的 captured_at（早 created_at 晚 capture 在前）；
        同 updated_at 平局按 resource_id 升序锚定。"""
        add_resource(conn, "res-old-create", capture_at="2026-05-02T00:00:00Z")
        add_resource(conn, "res-tieA", capture_at="2026-05-03T00:00:00Z")
        add_resource(conn, "res-tieB", capture_at="2026-05-03T00:00:00Z")
        page = list_resources(conn, limit=10)
        assert [i.resource_id for i in page.items] == ["res-tieA", "res-tieB", "res-old-create"]

    def test_limit_validation(self, conn):
        for bad in (0, 101, -1, 3.5, True, "20", None):
            with pytest.raises(ValueError, match="limit"):
                list_resources(conn, limit=bad)
        assert list_resources(conn, limit=100).total == 0  # 上限合法（空库）

    def test_filters_platform_content_type(self, conn):
        seed_library(conn)
        by_str = list_resources(conn, filters={"platform": "web"})
        by_seq = list_resources(conn, filters={"platform": ("web",)})
        by_multi = list_resources(conn, filters={"platform": "web,bilibili"})
        assert by_str.total == by_seq.total == 40
        assert by_multi.total == 80
        assert all(i.platform == "web" for i in by_str.items)
        video = list_resources(conn, filters={"content_type": "video"})
        assert video.total == 60 and all(i.content_type == "video" for i in video.items)

    def test_filters_save_intent_and_read_status(self, conn):
        seed_library(conn)
        # R03-T18：意图过滤按**有效值**（NULL 行按 content_type 推断——
        # 本 fixture 全是 article/video，全部有效意图=page）
        pages = list_resources(conn, filters={"save_intent": "page"})
        assert pages.total == 120 and all(i.save_intent == "page" for i in pages.items)
        # site/file 类型行不受 page 过滤命中（有效意图各归其类）
        add_resource(conn, "res-site", platform="web", content_type="site",
                     title="站点", save_intent=None, capture_at="2026-02-01T03:00:00Z")
        add_resource(conn, "res-file", platform="web", content_type="file",
                     title="文件", save_intent=None, capture_at="2026-02-01T03:01:00Z")
        conn.commit()
        still = list_resources(conn, filters={"save_intent": "page"})
        assert still.total == 120
        sites = list_resources(conn, filters={"save_intent": "site_entry"})
        assert [i.resource_id for i in sites.items] == ["res-site"]
        files = list_resources(conn, filters={"save_intent": "file_register"})
        assert [i.resource_id for i in files.items] == ["res-file"]
        read = list_resources(conn, filters={"read_status": "read"})
        assert read.total == 24  # i%5==0
        both = list_resources(conn, filters={"save_intent": "page", "read_status": "read"})
        # 有效意图全 page 后：page∩read = read 中非 site/file 行（site/file
        # 行无 user_state，不在 read 集）→ 与 read 同集
        assert both.total == read.total

    def test_filters_closed_set_and_unknown_keys(self, conn):
        with pytest.raises(ValueError, match="封闭集"):
            list_resources(conn, filters={"save_intent": "not_an_intent"})
        with pytest.raises(ValueError, match="read_status"):
            list_resources(conn, filters={"read_status": "maybe"})
        with pytest.raises(ValueError, match="不支持的 filter 键"):
            list_resources(conn, filters={"origins": "source"})
        with pytest.raises(ValueError, match="不能为空"):
            list_resources(conn, filters={"platform": "  "})
        with pytest.raises(ValueError, match="true/false"):
            list_resources(conn, filters={"removed": "yes"})

    def test_removed_default_excluded_true_includes(self, conn):
        seed_library(conn)
        set_state(conn, "res-050", removed=True)  # 原 read 行被覆盖为 unread+removed
        default = list_resources(conn, filters={"read_status": "unread"}, limit=100)
        assert "res-050" not in {i.resource_id for i in default.items}
        included = list_resources(
            conn, filters={"removed": "true", "read_status": "unread"}, limit=100
        )
        assert "res-050" in {i.resource_id for i in included.items}
        assert included.total == default.total + 1  # 恰好多出被移除的那条

    def test_cursor_scope_change_rejected(self, conn):
        seed_library(conn)
        page1 = list_resources(conn, limit=50)
        assert page1.next_cursor is not None
        with pytest.raises(ScopeMismatchError):
            list_resources(conn, cursor=page1.next_cursor, filters={"platform": "web"})

    def test_cursor_bad_values(self, conn):
        seed_library(conn)
        for bad in ("!!!not-base64!!!", "e30=", ""):
            with pytest.raises(BadCursorError):
                list_resources(conn, cursor=bad)
        page1 = list_resources(conn, limit=50)
        wrong_version = dict(read_api._decode_cursor(page1.next_cursor))
        wrong_version["v"] = 99
        with pytest.raises(BadCursorError):
            list_resources(conn, cursor=read_api._encode_cursor(wrong_version))

    def test_cursor_out_of_bounds_is_explicit_error(self, conn):
        """锚未漂移却翻出界 → BadCursorError（明确报错，非「无资料」）。"""
        updated = seed_library(conn)
        rows = expected_order(updated)
        last_rid = rows[-1]
        # 从真实 next_cursor 提取同 scope 的 hash（白盒：仅改 offset/sort_key
        # 造「锚在末位、offset=total」的合法形态越界 cursor）
        page_all = list_resources(conn, limit=100)
        payload = read_api._decode_cursor(page_all.next_cursor)
        cursor = read_api._encode_cursor(
            {
                "v": payload["v"],
                "scope_hash": payload["scope_hash"],
                "sort_key": f"{updated[last_rid]}|{last_rid}",
                "offset": 120,
            }
        )
        with pytest.raises(BadCursorError):
            list_resources(conn, cursor=cursor)

    def test_cursor_consistency_shifted_on_data_change(self, conn):
        """续页时数据变化：以 offset 续读不报错，consistency='shifted' 如实提示。"""
        seed_library(conn)
        page1 = list_resources(conn, limit=50)
        add_resource(conn, "res-new-late", capture_at="2026-06-01T00:00:00Z")  # 插入更新资源
        conn.commit()
        page2 = list_resources(conn, cursor=page1.next_cursor, limit=50)
        assert page2.consistency == "shifted"
        assert len(page2.items) == 50

    def test_cursor_shrunk_below_offset_shifted_not_crash(self, conn):
        """收缩回归（审查 P1-1）：首页 cursor(offset=50) 后软移除 80 条
        （默认 filters 排除软移除，total 120→40 < offset）→ 续页绝不能
        IndexError 逃逸：consistency='shifted'、空页、total 如实（契约
        §3.2「续页时数据变化不报错」——现有 shifted 测试只测插入放大，
        本测试锁收缩方向）。"""
        seed_library(conn)  # 120 条
        page1 = list_resources(conn, limit=50)
        assert page1.next_cursor is not None
        assert page1.total == 120
        conn.executemany(
            "INSERT OR REPLACE INTO resource_user_state (resource_id, read_status, pinned,"
            " removed_at, title_override, updated_at) VALUES (?, 'unread', 0,"
            " '2026-10-02T00:00:00Z', NULL, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            [(f"res-{i:03d}",) for i in range(20, 100)],  # 软移除 80 条 → total 40
        )
        conn.commit()
        page2 = list_resources(conn, cursor=page1.next_cursor, limit=50)
        assert page2.consistency == "shifted"  # 不报错，如实提示漂移
        assert page2.total == 40
        assert page2.items == ()  # 幸存 40 条全在 offset 之前 → 续页为空
        assert page2.next_cursor is None

    def test_cursor_shrunk_to_zero_shifted_not_crash(self, conn):
        """收缩到零回归（P1-1 的 total==0 边界）：锚位行彻底消失 →
        shifted + 空页，不是 IndexError 也不是 BadCursorError。"""
        seed_library(conn, count=60)
        page1 = list_resources(conn, limit=50)
        assert page1.next_cursor is not None
        conn.executemany(
            "INSERT OR REPLACE INTO resource_user_state (resource_id, read_status, pinned,"
            " removed_at, title_override, updated_at) VALUES (?, 'unread', 0,"
            " '2026-10-02T00:00:00Z', NULL, strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
            [(f"res-{i:03d}",) for i in range(60)],  # 全部软移除 → total 0
        )
        conn.commit()
        page2 = list_resources(conn, cursor=page1.next_cursor, limit=50)
        assert page2.consistency == "shifted"
        assert page2.total == 0 and page2.items == ()
        assert page2.next_cursor is None

    def test_empty_library(self, conn):
        page = list_resources(conn)
        assert page.items == () and page.total == 0 and page.next_cursor is None


# ---------------------------------------------------------------------------
# get_resource_details
# ---------------------------------------------------------------------------


def seed_two_captures(c: sqlite3.Connection) -> None:
    """可读两代 capture：cap-old（tier1，有 spans，2026-09）与 cap-new
    （tier1，有 spans，2026-10，最新）→ selected=cap-new。"""
    seed_capture(c, resource_id="res-1", capture_id="cap-old", captured_at="2026-09-01T00:00:00Z")
    seed_capture(c, resource_id="res-1", capture_id="cap-new", captured_at="2026-10-01T00:00:00Z")
    write_document_spans(c, "cap-old", ["OLD_A 旧版第一段", "OLD_B 旧版第二段"])
    write_document_spans(c, "cap-new", ["NEW_A 新版第一段", "NEW_B 新版第二段"])
    c.commit()


class TestGetResourceDetails:
    def test_profile_full_fields(self, conn, root):
        seed_two_captures(conn)
        set_state(conn, "res-1", read_status="read", pinned=True, title_override="我的名字")
        conn.execute(
            "UPDATE resources SET title='来源原题', author='作者甲', save_intent='report'"
            " WHERE resource_id='res-1'"
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        profile = details.resource
        assert profile.resource_id == "res-1"
        assert profile.title == "我的名字"  # 有效标题=覆盖优先
        assert profile.source_title == "来源原题"  # V12：改名后原题仍可见
        assert profile.author == "作者甲" and profile.save_intent == "report"
        assert profile.read_status == "read" and profile.pinned is True
        assert profile.removed_at is None and profile.title_override == "我的名字"
        assert profile.platform == "web" and profile.content_type == "article"

    def test_captures_selected_marks_latest_readable(self, conn, root):
        seed_two_captures(conn)
        details = get_resource_details(conn, "res-1", library_root=root)
        assert [(c_.capture_id, c_.current) for c_ in details.captures] == [
            ("cap-new", True),  # 新→旧序；selected=最新可读
            ("cap-old", False),
        ]
        assert details.captures[0].coverage_mode == "full_text"
        assert details.captures[0].access_state == "authenticated"

    def test_failed_recapture_does_not_displace_readable_old(self, conn, root):
        """失败重抓（tier3 元数据 only，无 spans 无盘上 artifact）不挤掉可读旧版
        ——R02 选择器语义（契约「资源与版本」行）。"""
        seed_capture(
            conn, resource_id="res-1", capture_id="cap-old", captured_at="2026-09-01T00:00:00Z"
        )
        write_document_spans(conn, "cap-old", ["OLD_A 旧版第一段"])
        seed_capture(
            conn,
            resource_id="res-1",
            capture_id="cap-failed",
            captured_at="2026-10-01T00:00:00Z",
            coverage_mode="metadata_only",
            coverage_complete=0,
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        selected = [c_ for c_ in details.captures if c_.current]
        assert [c_.capture_id for c_ in selected] == ["cap-old"]

    def test_notes_include_pending_agent_suggestion(self, conn, root):
        seed_two_captures(conn)
        conn.executemany(
            "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status,"
            " capture_id, doc_id, created_at) VALUES (?, 'res-1', ?, ?, ?, ?, ?, ?, ?)",
            [
                ("n-user", "note", "用户自己的备注", "user", "active", None, None,
                 "2026-10-01T08:00:00Z"),
                ("n-tag", "tag", "标签词", "user", "active", None, None, "2026-10-01T09:00:00Z"),
                (
                    "n-agent",
                    "note",
                    "Agent 建议的备注（待确认）",
                    "agent",
                    "pending",
                    "cap-new",
                    None,
                    "2026-10-02T10:00:00Z",
                ),
            ],
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        notes = details.notes
        assert [n.note_id for n in notes] == ["n-agent", "n-tag", "n-user"]  # 新→旧
        agent = notes[0]
        assert agent.author == "agent" and agent.status == "pending"  # 如实标注
        assert agent.capture_id == "cap-new" and agent.doc_id is None
        user = notes[2]
        assert user.author == "user" and user.status == "active"

    def test_attachments_description_only_no_content(self, conn, root):
        seed_two_captures(conn)
        conn.executemany(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("art-1", "cap-new", "audio", "captures/cap-new/audio.m4a",
                 "audio/mp4", 10240, "a" * 64),
                ("art-2", "cap-old", "source_html", "captures/cap-old/source.html",
                 "text/html", 2048, "b" * 64),
                ("art-3", "cap-old", "mystery_kind", "captures/cap-old/x.bin", None, None, None),
            ],
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        arts = details.attachments
        assert [a.artifact_id for a in arts] == ["art-1", "art-2", "art-3"]  # capture 新→旧
        audio = arts[0]
        assert audio.description == "音频轨"
        assert audio.mime == "audio/mp4" and audio.bytes == 10240 and audio.sha256 == "a" * 64
        assert audio.capture_id == "cap-new"
        # 未知 kind → 描述回显 kind 本身；登记字段如实（NULL 直出）
        assert arts[2].description == "mystery_kind"
        assert arts[2].bytes is None and arts[2].sha256 is None and arts[2].mime is None
        # 仅描述：附件载荷没有任何内容字段（内容体不在 dataclass 面）
        assert not hasattr(arts[0], "content")

    def test_quality_none_when_unevaluated_and_present_after_upsert(self, conn, root):
        seed_two_captures(conn)
        details = get_resource_details(conn, "res-1", library_root=root)
        assert details.quality is None  # 无 capture_quality 行=未评估（契约 §1.3）
        upsert_quality(
            conn,
            "cap-new",
            fetch="ok",
            extract="partial",
            index_status="ok",
            summary_status="pending",
        )
        conn.commit()
        quality = get_resource_details(conn, "res-1", library_root=root).quality
        assert quality is not None
        assert quality.extract == "partial" and quality.summary_status == "pending"

    def test_unknown_resource_lookuperror_with_prefix(self, conn, root):
        missing = "01H8UNKNOWNRES00000000000"
        with pytest.raises(LookupError, match=f"resource 不存在: {missing[:8]}…"):
            get_resource_details(conn, missing, library_root=root)

    def test_library_root_required_when_captures_exist(self, conn):
        seed_two_captures(conn)
        with pytest.raises(ValueError, match="library_root"):
            get_resource_details(conn, "res-1")

    def test_resource_without_captures_needs_no_root(self, conn):
        add_resource(conn, "res-pending", capture_at=None)
        details = get_resource_details(conn, "res-pending")
        assert details.captures == ()
        assert details.quality is None
        assert details.resource.read_status == "unread"  # 稀疏行默认


# ---------------------------------------------------------------------------
# read_outline
# ---------------------------------------------------------------------------


class TestReadOutline:
    def test_default_capture_via_selector(self, conn, root):
        """capture_id 缺省走 R02 选择器：元数据-only 的新 capture 不挤掉
        可读旧版（selected=cap-old 的目录）。"""
        seed_capture(
            conn, resource_id="res-1", capture_id="cap-old", captured_at="2026-09-01T00:00:00Z"
        )
        seed_capture(
            conn,
            resource_id="res-1",
            capture_id="cap-meta",
            captured_at="2026-10-01T00:00:00Z",
            coverage_mode="metadata_only",
        )
        write_blocks(
            conn,
            "cap-old",
            [
                mk("第一章", 0, kind="heading", section=("第一章",)),
                mk("OLD_P1 正文一", 1, section=("第一章",)),
                mk("OLD_P2 正文二", 2, section=("第一章",)),
            ],
        )
        conn.commit()
        result = read_outline(conn, "res-1", library_root=root)
        assert result.capture_id == "cap-old"
        assert result.flat_blocks_count == 3
        (section,) = result.sections
        assert section.title == "第一章" and section.block_count == 3

    def test_explicit_capture(self, conn):
        seed_capture(conn, resource_id="res-1", capture_id="cap-new")
        write_blocks(conn, "cap-new", long_article_blocks())
        conn.commit()
        result = read_outline(conn, "res-1", "cap-new")  # 显式 capture 不需要 root
        assert result.flat_blocks_count == 205
        assert [s.title for s in result.sections] == ["第一章 起源", "第二章 演进", "第三章 实践"]

    def test_outline_dataclasses_carry_no_block_text(self):
        """目录不回正文：Outline/OutlineSection 无 text/body 类字段。"""
        outline_fields = {f.name for f in dataclasses.fields(read_api.reader_nav.Outline)}
        section_fields = {f.name for f in dataclasses.fields(read_api.reader_nav.OutlineSection)}
        assert not outline_fields & {"text", "body", "blocks"}
        assert not section_fields & {"text", "body"}

    def test_unknown_resource(self, conn, root):
        with pytest.raises(LookupError, match="resource 不存在"):
            read_outline(conn, "res-404", library_root=root)

    def test_capture_of_other_resource_rejected(self, conn, root):
        seed_capture(conn, resource_id="res-1", capture_id="cap-1")
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        with pytest.raises(LookupError, match="不属于资源"):
            read_outline(conn, "res-1", "cap-2")

    def test_library_root_required_for_default_selection(self, conn):
        seed_capture(conn)
        with pytest.raises(ValueError, match="library_root"):
            read_outline(conn, "res-1")


# ---------------------------------------------------------------------------
# read_documents
# ---------------------------------------------------------------------------


class TestReadDocumentsPaging:
    @pytest.fixture
    def long_doc(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        return long_article_blocks()

    def test_full_pagination_via_cursor_no_gap_no_dup(self, conn, long_doc):
        """205 块经 next_cursor 翻完 5 页（50×4+5）：不漏不重、拼接与写入
        序列逐字一致（V19：无隐性 50 上限）。"""
        collected: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            page = read_documents(conn, "res-1", "cap-1", cursor=cursor, limit=50)
            assert page.total == 205
            assert page.has_more is (pages < 4)
            assert page.capture_id == "cap-1" and page.resource_id == "res-1"
            collected.extend(b.text for b in page.blocks)
            pages += 1
            if page.next_cursor is None:
                assert page.has_more is False
                break
            cursor = page.next_cursor
        assert pages == 5
        assert collected == [b.text for b in long_doc]

    def test_section_filter(self, conn, long_doc):
        page = read_documents(conn, "res-1", "cap-1", section=("第二章 演进",), limit=50)
        assert page.total == 72  # 前缀匹配含子节 2.1
        sub = read_documents(conn, "res-1", "cap-1", section='["第二章 演进", "2.1 关键转折"]')
        assert sub.total == 36

    def test_cursor_scope_mismatch_on_section_or_capture_change(self, conn, long_doc):
        page1 = read_documents(conn, "res-1", "cap-1", limit=50)
        assert page1.next_cursor is not None
        with pytest.raises(ScopeMismatchError):
            read_documents(conn, "res-1", "cap-1", cursor=page1.next_cursor, section="第二章 演进")
        # 同资源的另一 capture（合法存在但 scope 变化）→ ScopeMismatchError
        seed_capture(
            conn, resource_id="res-1", capture_id="cap-1b", captured_at="2026-10-07T00:00:00Z"
        )
        with pytest.raises(ScopeMismatchError):
            read_documents(conn, "res-1", "cap-1b", cursor=page1.next_cursor)
        # 不属于该资源的 capture → LookupError（资源归属先于 scope 校验）
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        with pytest.raises(LookupError, match="不属于资源"):
            read_documents(conn, "res-1", "cap-2", cursor=page1.next_cursor)

    def test_cursor_roundtrip_between_default_and_explicit_capture(self, conn, root, long_doc):
        """scope 绑定**解析后的** capture：缺省选择与显式同 id 可互相续页。"""
        page1 = read_documents(conn, "res-1", library_root=root, limit=50)
        page2 = read_documents(conn, "res-1", "cap-1", cursor=page1.next_cursor, limit=50)
        assert [b.text for b in page2.blocks] == [b.text for b in long_doc][50:100]

    def test_bad_cursor(self, conn, long_doc):
        with pytest.raises(BadCursorError):
            read_documents(conn, "res-1", "cap-1", cursor="%%%broken%%%")

    def test_default_selection_needs_root(self, conn, long_doc):
        with pytest.raises(ValueError, match="library_root"):
            read_documents(conn, "res-1")

    def test_blocks_carry_provenance(self, conn, long_doc):
        page = read_documents(conn, "res-1", "cap-1", limit=1)
        block = page.blocks[0]
        assert block.submitted_url == "https://example.com/res-1"
        assert block.captured_at == "2026-10-06T00:00:00Z"
        assert block.current is True and block.revision is not None
        assert block.capture_id == "cap-1" and block.resource_id == "res-1"

    def test_unknown_resource_and_capture(self, conn, long_doc):
        with pytest.raises(LookupError, match="resource 不存在"):
            read_documents(conn, "res-404", "cap-1")
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        with pytest.raises(LookupError, match="不属于资源"):
            read_documents(conn, "res-1", "cap-2")


class TestReadDocumentsAround:
    @pytest.fixture
    def long_doc(self, conn):
        seed_capture(conn)
        write_blocks(conn, "cap-1", long_article_blocks())
        conn.commit()
        return long_article_blocks()

    def test_around_current_anchor_window_and_continuation(self, conn, long_doc):
        anchor = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        page = read_documents(
            conn, "res-1", "cap-1", around_doc_id=anchor, before=3, after=3
        )
        assert page.current is True and page.version_note is None
        assert page.total == 205 and page.has_more is True
        texts = [b.text for b in page.blocks]
        assert len(texts) == 7 and texts[3] == "CH2_PARA_10 第二章正文"
        assert page.anchor_doc_id == anchor
        assert page.blocks[3].doc_id == anchor
        assert page.next_cursor is not None
        follow = read_documents(conn, "res-1", "cap-1", cursor=page.next_cursor)
        assert follow.blocks[0].text == "CH2_PARA_14 第二章正文"

    def test_around_head_bounded_no_negative(self, conn, long_doc):
        head = read_documents(conn, "res-1", "cap-1", limit=1).blocks[0].doc_id
        page = read_documents(conn, "res-1", "cap-1", around_doc_id=head, before=10, after=1)
        assert [b.text for b in page.blocks] == [b.text for b in long_doc[:2]]

    def test_around_historical_anchor_reads_old_set(self, conn):
        """历史 doc_id 经 around 进历史集合：块带 current=False+revision+
        历史注记（契约 §4.4——T11 引擎保证，本层序列化不丢字段）。"""
        seed_capture(conn)
        blocks = long_article_blocks()
        stats1 = write_blocks(conn, "cap-1", blocks)
        conn.commit()
        old_anchor = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        rebuilt = [
            mk(f"{b.text}【新版】", b.ord, kind=b.kind, section=b.section, meta=b.meta)
            if b.text.split()[0] in {"CH2_PARA_9", "CH2_PARA_10", "CH2_PARA_11"}
            else b
            for b in blocks
        ]
        write_blocks(conn, "cap-1", rebuilt)
        conn.commit()

        page = read_documents(
            conn, "res-1", "cap-1", around_doc_id=old_anchor, before=1, after=1
        )
        assert page.current is False
        assert page.revision == stats1.revision
        assert "历史版本" in (page.version_note or "")
        assert page.total is None and page.has_more is None and page.next_cursor is None
        texts = [b.text for b in page.blocks]
        assert texts == [
            "CH2_PARA_9 第二章正文",
            "CH2_PARA_10 第二章正文",
            "CH2_PARA_11 第二章正文",
        ]
        assert all(b.current is False for b in page.blocks)
        assert all(b.revision == stats1.revision for b in page.blocks)  # 不丢字段
        assert all("【新版】" not in t for t in texts)  # 不混入当前集合

    def test_around_cross_capture_rejected(self, conn, long_doc):
        seed_capture(conn, resource_id="res-2", capture_id="cap-2")
        write_blocks(conn, "cap-2", [mk("OTHER_BLOCK 他资源块", 0)])
        conn.commit()
        other = doc_by_text(conn, "cap-2", "OTHER_BLOCK")
        with pytest.raises(LookupError, match="其他 capture"):
            read_documents(conn, "res-1", "cap-1", around_doc_id=other, before=1, after=1)

    def test_around_nonexistent_doc(self, conn, long_doc):
        missing = "01J8GHOSTAROUND0000000000000"
        with pytest.raises(LookupError, match=f"doc_id 不存在: {missing[:8]}…"):
            read_documents(conn, "res-1", "cap-1", around_doc_id=missing, before=1, after=0)

    def test_around_doc_id_without_window_is_anchored_paging(self, conn, long_doc):
        """around_doc_id 无 before/after = 以该块为起点的锚定翻页（含起点）。"""
        anchor = doc_by_text(conn, "cap-1", "CH2_PARA_10")
        page = read_documents(conn, "res-1", "cap-1", around_doc_id=anchor, limit=10)
        assert page.blocks[0].doc_id == anchor
        assert page.total == 205

    def test_validation_budgets_and_combinations(self, conn, long_doc):
        anchor = doc_by_text(conn, "cap-1", "CH1_PARA_0")
        for bad_limit in (0, 51, -1, True):
            with pytest.raises(ValueError, match="limit"):
                read_documents(conn, "res-1", "cap-1", limit=bad_limit)
        for bad_before, bad_after in ((11, 0), (0, 11), (-1, 0)):
            with pytest.raises(ValueError, match=r"before|after"):
                read_documents(
                    conn, "res-1", "cap-1",
                    around_doc_id=anchor, before=bad_before, after=bad_after,
                )
        with pytest.raises(ValueError, match="around_doc_id"):
            read_documents(conn, "res-1", "cap-1", before=1)
        page1 = read_documents(conn, "res-1", "cap-1", limit=50)
        with pytest.raises(ValueError, match="不能同时提供"):
            read_documents(
                conn, "res-1", "cap-1",
                cursor=page1.next_cursor, around_doc_id=anchor, before=1, after=1,
            )
        with pytest.raises(ValueError, match="不能同时提供"):
            read_documents(conn, "res-1", "cap-1", cursor=page1.next_cursor, around_doc_id=anchor)
        with pytest.raises(ValueError, match="section"):
            read_documents(
                conn, "res-1", "cap-1",
                around_doc_id=anchor, before=1, after=1, section="第一章 起源",
            )
        # 上限合法：around ±10（窗口 ≤21 块，邻接预算独立于分页——契约 §8）
        window = read_documents(
            conn, "res-1", "cap-1", around_doc_id=doc_by_text(conn, "cap-1", "CH2_PARA_10"),
            before=10, after=10,
        )
        assert len(window.blocks) == 21


# ---------------------------------------------------------------------------
# hit_kind（search_library hit 的 kind 补齐，契约 §4.1）
# ---------------------------------------------------------------------------


class TestHitKind:
    def test_doc_hit_returns_block_kind(self, conn):
        seed_capture(conn)
        write_blocks(
            conn,
            "cap-1",
            [
                mk("TABLE_X 表头 | 值", 0, kind="table_row", meta={"headers": ["表头", "值"]}),
                mk("PLAIN_Y 普通段", 1),
                mk("SEG_Z 时间码", 2, kind="timeline_event", origin="asr",
                   start_ms=100, end_ms=900),
            ],
        )
        conn.commit()
        hit = SimpleNamespace(doc_id=doc_by_text(conn, "cap-1", "TABLE_X"))
        assert hit_kind(conn, hit) == "table_row"
        timeline = SimpleNamespace(doc_id=doc_by_text(conn, "cap-1", "SEG_Z"))
        assert hit_kind(conn, timeline) == "timeline_event"

    def test_doc_hit_with_search_hit_object(self, conn):
        """orchestrator.SearchHit（MCP 序列化的实际载体）同口径。"""
        seed_capture(conn)
        write_blocks(
            conn, "cap-1",
            [mk("CODE_X import os", 0, kind="code_block", meta={"language": "python"})],
        )
        conn.commit()
        hit = SearchHit(
            resource_id="res-1",
            title=None,
            doc_id=doc_by_text(conn, "cap-1", "CODE_X"),
            capture_id="cap-1",
            snippet="CODE_X import os",
            score=0.5,
            coverage=None,
        )
        assert hit_kind(conn, hit) == "code_block"

    def test_legacy_null_kind_reads_paragraph(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["LEGACY 旧路径段落"])
        conn.commit()
        legacy_doc = conn.execute(
            "SELECT doc_id FROM documents WHERE text LIKE 'LEGACY%'"
        ).fetchone()["doc_id"]
        assert hit_kind(conn, SimpleNamespace(doc_id=legacy_doc)) == "paragraph"

    def test_metadata_family_hit_returns_metadata(self, conn):
        """doc_id=None 的资源级命中（标题/作者/日期/笔记/标签/个人命名——
        origin='source' 等元数据族）统一 'metadata'。"""
        assert hit_kind(conn, SimpleNamespace(doc_id=None)) == "metadata"
        hit = SearchHit(
            resource_id="res-1", title="t", doc_id=None, capture_id=None,
            snippet="标题：t", score=0.6, coverage=None, origin="source",
        )
        assert hit_kind(conn, hit) == "metadata"

    def test_deleted_doc_raises_lookuperror(self, conn):
        seed_capture(conn)
        write_document_spans(conn, "cap-1", ["TEMP 会被删的段"])
        conn.commit()
        doc = doc_by_text(conn, "cap-1", "TEMP")
        conn.execute("DELETE FROM documents WHERE doc_id=?", (doc,))
        conn.commit()
        with pytest.raises(LookupError, match="已不存在"):
            hit_kind(conn, SimpleNamespace(doc_id=doc))

    def test_dict_form_hit_rejected_not_silent_metadata(self, conn):
        """形态契约（审查低-2）：dict 形态 hit 即便携带 doc_id 也不得静默归
        'metadata'（错分比报错更糟）——Mapping 一律 ValueError 显式拒绝。"""
        with pytest.raises(ValueError, match="属性形态"):
            hit_kind(conn, {"doc_id": "01J8ANYTHING00000000000000", "resource_id": "res-1"})
        with pytest.raises(ValueError, match="属性形态"):
            hit_kind(conn, {})


# ---------------------------------------------------------------------------
# 恶意内容：数据形态直出（零转义零拼接零路径解析）
# ---------------------------------------------------------------------------


class TestMaliciousDataStaysData:
    EVIL_TITLE = '<script>alert("xss")</script>标题'
    EVIL_PATH = "../../etc/passwd<script>alert(1)</script>"
    EVIL_NOTE = "</textarea><script>fetch('/steal?c='+document.cookie)</script>"

    def test_evil_title_in_listing_verbatim(self, conn):
        add_resource(conn, "res-evil", title=self.EVIL_TITLE, capture_at="2026-07-01T00:00:00Z")
        item = list_resources(conn, limit=1).items[0]
        assert item.title == self.EVIL_TITLE  # 逐字直出：未转义、未剥标签
        payload = dataclasses.asdict(item)
        assert payload["title"] == self.EVIL_TITLE

    def test_evil_artifact_path_described_as_is(self, conn, root):
        """附件文件名原样描述：path 不 resolve、不拼接、不探测存在性
        （无路径穿越执行面——描述面直出）。"""
        seed_capture(conn)
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, path, mime, bytes, sha256)"
            " VALUES ('art-evil', 'cap-1', 'audio', ?, 'audio/mp4', 1, ?)",
            (self.EVIL_PATH, "c" * 64),
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        (art,) = details.attachments
        assert art.path == self.EVIL_PATH
        assert art.description == "音频轨"
        assert not root.exists()  # 全程未触碰文件系统（root 目录都没建）

    def test_evil_note_body_verbatim(self, conn, root):
        seed_capture(conn)
        conn.execute(
            "INSERT INTO user_notes (note_id, resource_id, kind, body) VALUES"
            " ('n-evil', 'res-1', 'note', ?)",
            (self.EVIL_NOTE,),
        )
        conn.commit()
        details = get_resource_details(conn, "res-1", library_root=root)
        (note,) = details.notes
        assert note.body == self.EVIL_NOTE
        assert note.author == "user" and note.status == "active"  # DDL 默认归一

    def test_all_return_types_are_plain_dataclasses(self, conn, root):
        """序列化纪律：全部返回 dataclass 直出（asdict 可往返，无 HTML 构造面）。"""
        seed_capture(conn)
        write_blocks(conn, "cap-1", [mk("PLAIN 段落", 0)])
        conn.commit()
        listing = list_resources(conn)
        details = get_resource_details(conn, "res-1", library_root=root)
        outline = read_outline(conn, "res-1", "cap-1")
        docs = read_documents(conn, "res-1", "cap-1")
        around = read_documents(
            conn, "res-1", "cap-1",
            around_doc_id=docs.blocks[0].doc_id, before=0, after=0,
        )
        for payload in (
            dataclasses.asdict(listing),
            dataclasses.asdict(details),
            dataclasses.asdict(outline),
            dataclasses.asdict(docs),
            dataclasses.asdict(around),
        ):
            assert isinstance(payload, dict)
