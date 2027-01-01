"""收藏整理服务测试（R02-T13）：列表查询、个人状态、标签、检索排除、持久。

契约：docs/superpowers/specs/2026-10-06-collection-library-contracts.md
§1.1（resource_user_state 稀疏行 / updated_at 显式赋值）、§2.3（标签复用
user_notes kind=tag）。全部离线临时库；SQL 造数（documents/artifacts 直接
插行，不跑抓取管道）。
"""

from __future__ import annotations

import re
import sqlite3

import pytest

from siftark.catalog import connect as catalog_connect
from siftark.catalog import init_db
from siftark.jobs import new_ulid
from siftark.service.notes import attach_note, list_notes
from siftark.service.organize import (
    ResourceFilters,
    UnknownResource,
    _transaction,
    add_tag,
    all_tags,
    excluded_resource_ids,
    get_user_state,
    list_resources,
    list_tags,
    remove_tag,
    restore,
    set_pinned,
    set_read_status,
    set_title_override,
    soft_remove,
)

#: strftime('%Y-%m-%dT%H:%M:%fZ','now') 的毫秒精度 UTC 形态
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _db(tmp_path) -> sqlite3.Connection:
    conn = init_db(tmp_path / "catalog.sqlite")
    conn.execute("BEGIN")
    return conn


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
    coverage_mode: str = "full_text",
    missing: str = "[]",
    spans: tuple[str, ...] = (),
    summary: bool = False,
) -> None:
    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, captured_at,"
        " access_state, coverage_mode, missing, dir)"
        " VALUES (?, ?, ?, ?, 'public', ?, ?, 'objects/x')",
        (cid, rid, f"https://example.com/{cid}", captured_at, coverage_mode, missing),
    )
    for ord_, text in enumerate(spans):
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, text)"
            " VALUES (?, ?, ?, ?)",
            (new_ulid(), cid, ord_, text),
        )
    if summary:
        conn.execute(
            "INSERT INTO artifacts (artifact_id, capture_id, kind, mime, bytes, path)"
            " VALUES (?, ?, 'summary', 'application/json', 16, 'captures/s.json')",
            (new_ulid(), cid),
        )


def _ids(conn: sqlite3.Connection, **kwargs) -> list[str]:
    """list_resources 的 resource_id 序列（kwargs 透传，方便断言顺序）。"""
    filters = kwargs.pop("filters", None)
    return [c.resource_id for c in list_resources(conn, filters=filters, **kwargs).items]


# ---------------------------------------------------------------------------
# 列表基础：一资源一行、稀疏默认值、当前版本 capture 口径
# ---------------------------------------------------------------------------


class TestListBasics:
    def test_multiple_captures_single_card(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_capture(conn, "c1", "r1", captured_at="2026-01-02T00:00:00.000Z")
            _seed_capture(conn, "c2", "r1", captured_at="2026-02-02T00:00:00.000Z")
            conn.commit()
            result = list_resources(conn)
            assert len(result.items) == 1
            card = result.items[0]
            assert card.resource_id == "r1"
            assert card.capture_count == 2
            assert result.total == 1
        finally:
            conn.close()

    def test_empty_library(self, tmp_path):
        conn = _db(tmp_path)
        try:
            conn.commit()
            result = list_resources(conn)
            assert result.items == ()
            assert result.total == 0
            assert result.pages == 1  # 空库也有第 1 页（空列表态）
        finally:
            conn.close()

    def test_sparse_defaults_without_user_row(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1", title="原始标题")
            _seed_capture(conn, "c1", "r1")
            conn.commit()
            card = list_resources(conn).items[0]
            assert card.read_status == "unread"
            assert card.pinned is False
            assert card.removed_at is None
            assert card.title_override is None
            assert card.effective_title == "原始标题"
            assert card.note_count == 0 and card.tag_count == 0 and card.tags == ()
            # 无任何整理动作 → 稀疏表零行（不回填）
            assert conn.execute("SELECT COUNT(*) FROM resource_user_state").fetchone()[0] == 0
        finally:
            conn.close()

    def test_current_version_capture_prefers_span_over_newer_metadata(self, tmp_path):
        """refetch 失败（新 capture 无 span）→ 卡面仍取有正文的旧 capture。"""
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_capture(
                conn,
                "c1",
                "r1",
                captured_at="2026-01-02T00:00:00.000Z",
                spans=("正文第一段",),
                summary=True,
            )
            _seed_capture(
                conn,
                "c2",
                "r1",
                captured_at="2026-03-02T00:00:00.000Z",
                coverage_mode="metadata_only",
                missing='["body"]',
            )
            conn.commit()
            card = list_resources(conn).items[0]
            assert card.latest_capture_id == "c1"  # select_capture tier-1 近似
            assert card.coverage_mode == "full_text"
            assert card.missing == ()
            assert card.has_summary is True
            assert card.latest_captured_at == "2026-01-02T00:00:00.000Z"
        finally:
            conn.close()

    def test_summary_scoped_to_current_capture(self, tmp_path):
        """摘要存在性绑定当前版本 capture——旧 capture 的摘要不冒充当前摘要。"""
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_capture(
                conn,
                "c1",
                "r1",
                captured_at="2026-01-02T00:00:00.000Z",
                summary=True,
            )
            _seed_capture(
                conn,
                "c2",
                "r1",
                captured_at="2026-03-02T00:00:00.000Z",
                spans=("新正文",),
            )
            conn.commit()
            card = list_resources(conn).items[0]
            assert card.latest_capture_id == "c2"
            assert card.has_summary is False  # c2 无 summary artifact
        finally:
            conn.close()

    def test_no_capture_resource(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1", title="只有资源行")
            conn.commit()
            card = list_resources(conn).items[0]
            assert card.latest_capture_id is None
            assert card.latest_captured_at is None
            assert card.coverage_mode is None
            assert card.missing == ()
            assert card.capture_count == 0
            assert card.has_summary is False
        finally:
            conn.close()

    def test_missing_json_parsed_and_bad_json_defensive(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_capture(conn, "c1", "r1", missing='["body","author"]')
            _seed_resource(conn, "r2")
            _seed_capture(conn, "c2", "r2", missing="not-json")
            conn.commit()
            cards = {c.resource_id: c for c in list_resources(conn).items}
            assert cards["r1"].missing == ("body", "author")
            assert cards["r2"].missing == ()  # 脏数据不炸页（铁律 6 同精神）
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 筛选
# ---------------------------------------------------------------------------


class TestFilters:
    @pytest.fixture
    def seeded(self, tmp_path):
        conn = _db(tmp_path)
        _seed_resource(conn, "a1", platform="web", content_type="article", title="甲")
        _seed_resource(
            conn, "v1", platform="bilibili", content_type="video", title="乙"
        )
        _seed_resource(conn, "a2", platform="web", content_type="file", title="丙")
        _seed_capture(conn, "c1", "a1")
        _seed_capture(conn, "c2", "v1")
        conn.commit()
        return conn

    def test_content_type(self, seeded):
        try:
            assert _ids(seeded, filters=ResourceFilters(content_type="article")) == ["a1"]
            assert set(_ids(seeded, filters=ResourceFilters(content_type="video"))) == {"v1"}
        finally:
            seeded.close()

    def test_platform(self, seeded):
        try:
            assert set(_ids(seeded, filters=ResourceFilters(platform="web"))) == {"a1", "a2"}
            assert _ids(seeded, filters=ResourceFilters(platform="bilibili")) == ["v1"]
        finally:
            seeded.close()

    def test_combined_filters(self, seeded):
        try:
            got = _ids(
                seeded,
                filters=ResourceFilters(platform="web", content_type="article"),
            )
            assert got == ["a1"]
        finally:
            seeded.close()

    def test_filters_blank_strings_normalized_to_noop(self, seeded):
        try:
            got = _ids(seeded, filters=ResourceFilters(content_type="  ", platform=""))
            assert set(got) == {"a1", "v1", "a2"}
        finally:
            seeded.close()

    def test_invalid_read_status_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="read_status"):
            ResourceFilters(read_status="watched")

    def test_tag_filter_exact_match(self, seeded):
        try:
            add_tag(seeded, "a1", "教程")
            add_tag(seeded, "v1", "教程进阶")
            assert _ids(seeded, filters=ResourceFilters(tag="教程")) == ["a1"]
            # 标签过滤不受空白影响
            assert _ids(seeded, filters=ResourceFilters(tag=" 教程 ")) == ["a1"]
        finally:
            seeded.close()

    def test_read_status_filter(self, seeded):
        try:
            set_read_status(seeded, "v1", "read")
            assert _ids(seeded, filters=ResourceFilters(read_status="read")) == ["v1"]
            assert set(_ids(seeded, filters=ResourceFilters(read_status="unread"))) == {
                "a1",
                "a2",
            }
        finally:
            seeded.close()

    def test_removed_excluded_by_default(self, seeded):
        try:
            soft_remove(seeded, "a1")
            assert set(_ids(seeded)) == {"v1", "a2"}
            assert list_resources(seeded).total == 2
        finally:
            seeded.close()

    def test_include_removed_shows_all(self, seeded):
        try:
            soft_remove(seeded, "a1")
            got = _ids(seeded, filters=ResourceFilters(include_removed=True))
            assert set(got) == {"a1", "v1", "a2"}
        finally:
            seeded.close()

    def test_removed_only_shows_removed(self, seeded):
        try:
            soft_remove(seeded, "a1")
            got = _ids(seeded, filters=ResourceFilters(removed_only=True))
            assert got == ["a1"]
            assert list_resources(
                seeded, filters=ResourceFilters(removed_only=True)
            ).total == 1
        finally:
            seeded.close()


# ---------------------------------------------------------------------------
# 排序与分页
# ---------------------------------------------------------------------------


class TestSorting:
    @pytest.fixture
    def seeded(self, tmp_path):
        conn = _db(tmp_path)
        # 收藏时间：r3 > r2 > r1
        _seed_resource(conn, "r1", title="苹果", created_at="2026-01-01T00:00:00.000Z")
        _seed_resource(conn, "r2", title="香蕉", created_at="2026-02-01T00:00:00.000Z")
        _seed_resource(conn, "r3", title=None, created_at="2026-03-01T00:00:00.000Z")
        # capture 时间：r1 最新（2026-05）
        _seed_capture(conn, "c1", "r1", captured_at="2026-05-01T00:00:00.000Z")
        _seed_capture(conn, "c2", "r2", captured_at="2026-04-01T00:00:00.000Z")
        _seed_capture(conn, "c3", "r3", captured_at="2026-03-01T00:00:00.000Z")
        conn.commit()
        return conn

    def test_created_desc_default_and_asc(self, seeded):
        try:
            assert _ids(seeded) == ["r3", "r2", "r1"]
            assert _ids(seeded, sort="created", order="asc") == ["r1", "r2", "r3"]
        finally:
            seeded.close()

    def test_captured_desc_uses_current_capture_time(self, seeded):
        try:
            assert _ids(seeded, sort="captured", order="desc") == ["r1", "r2", "r3"]
            assert _ids(seeded, sort="captured", order="asc") == ["r3", "r2", "r1"]
        finally:
            seeded.close()

    def test_captured_sort_refetch_lifts_resource(self, seeded):
        try:
            # r2 refetch（新 capture 更晚）→ captured 排序下 r2 浮到最前
            _seed_capture(seeded, "c2b", "r2", captured_at="2026-06-01T00:00:00.000Z")
            seeded.commit()
            assert _ids(seeded, sort="captured", order="desc") == ["r2", "r1", "r3"]
        finally:
            seeded.close()

    def test_captured_asc_null_last(self, seeded):
        try:
            _seed_resource(seeded, "r4", title="无抓取", created_at="2026-04-01T00:00:00.000Z")
            seeded.commit()
            got = _ids(seeded, sort="captured", order="asc")
            assert got[-1] == "r4"  # 无 capture 资源沉底，不霸占升序首页
        finally:
            seeded.close()

    def test_title_asc_and_desc(self, seeded):
        try:
            # 苹果(U+82F9) < 香蕉(U+9999)；无标题资源两种方向都沉底
            assert _ids(seeded, sort="title", order="asc") == ["r1", "r2", "r3"]
            assert _ids(seeded, sort="title", order="desc") == ["r2", "r1", "r3"]
        finally:
            seeded.close()

    def test_title_sort_uses_override(self, seeded):
        try:
            set_title_override(seeded, "r1", "0101排最前")
            assert _ids(seeded, sort="title", order="asc")[0] == "r1"
            # 来源标题不被覆盖
            original = seeded.execute(
                "SELECT title FROM resources WHERE resource_id='r1'"
            ).fetchone()[0]
            assert original == "苹果"
        finally:
            seeded.close()

    def test_pinned_floats_first_under_any_sort(self, seeded):
        try:
            set_pinned(seeded, "r1", True)
            assert _ids(seeded)[0] == "r1"  # created desc：r1 本在最末，置顶浮首
            assert _ids(seeded, sort="title", order="asc")[0] == "r1"
            assert _ids(seeded, sort="captured", order="asc")[0] == "r1"
            set_pinned(seeded, "r1", False)
            assert _ids(seeded)[-1] == "r1"  # 取消置顶回到原位
        finally:
            seeded.close()


class TestPagination:
    @pytest.fixture
    def seeded(self, tmp_path):
        conn = _db(tmp_path)
        for i in range(1, 8):  # 7 个资源
            _seed_resource(conn, f"r{i}", created_at=f"2026-01-0{i}T00:00:00.000Z")
        conn.commit()
        return conn

    def test_page_size_and_pages(self, seeded):
        try:
            first = list_resources(seeded, page=1, page_size=3)
            assert [c.resource_id for c in first.items] == ["r7", "r6", "r5"]
            assert first.total == 7 and first.pages == 3
            third = list_resources(seeded, page=3, page_size=3)
            assert [c.resource_id for c in third.items] == ["r1"]
            assert third.page == 3 and third.page_size == 3
        finally:
            seeded.close()

    def test_page_beyond_range_empty_but_counted(self, seeded):
        try:
            result = list_resources(seeded, page=9, page_size=3)
            assert result.items == ()
            assert result.total == 7 and result.pages == 3 and result.page == 9
        finally:
            seeded.close()

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"sort": "weird"}, "sort"),
            ({"order": "sideways"}, "order"),
            ({"page": 0}, "page"),
            ({"page": -1}, "page"),
            ({"page_size": 0}, "page_size"),
            ({"page_size": 501}, "page_size"),
        ],
    )
    def test_invalid_params_rejected(self, seeded, kwargs, match):
        try:
            with pytest.raises(ValueError, match=match):
                list_resources(seeded, **kwargs)
        finally:
            seeded.close()


# ---------------------------------------------------------------------------
# 个人状态服务（稀疏行 UPSERT + updated_at 显式赋值）
# ---------------------------------------------------------------------------


class TestUserState:
    def test_defaults_without_row(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            state = get_user_state(conn, "r1")
            assert state.read_status == "unread"
            assert state.pinned is False
            assert state.removed_at is None
            assert state.title_override is None
            assert state.updated_at is None  # 无稀疏行
        finally:
            conn.close()

    def test_set_read_status_creates_sparse_row_then_updates(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            first = set_read_status(conn, "r1", "read")
            assert first.read_status == "read"
            assert first.updated_at is not None and _TS_RE.match(first.updated_at)
            rows = conn.execute(
                "SELECT read_status, pinned, removed_at, title_override"
                " FROM resource_user_state"
            ).fetchall()
            assert len(rows) == 1  # 首次整理动作才 INSERT（稀疏纪律）
            assert rows[0]["read_status"] == "read"
            assert rows[0]["pinned"] == 0  # 未动列保持默认
            assert rows[0]["removed_at"] is None
            assert rows[0]["title_override"] is None
            back = set_read_status(conn, "r1", "unread")
            assert back.read_status == "unread"
            assert conn.execute("SELECT COUNT(*) FROM resource_user_state").fetchone()[0] == 1
        finally:
            conn.close()

    def test_set_read_status_invalid_value(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            with pytest.raises(ValueError, match="read_status"):
                set_read_status(conn, "r1", "skimmed")
            assert conn.execute(
                "SELECT COUNT(*) FROM resource_user_state"
            ).fetchone()[0] == 0  # 校验失败零写入
        finally:
            conn.close()

    def test_set_pinned_roundtrip(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            assert set_pinned(conn, "r1", True).pinned is True
            assert set_pinned(conn, "r1", False).pinned is False
        finally:
            conn.close()

    def test_title_override_never_touches_source_title(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1", title="来源原始标题")
            conn.commit()
            state = set_title_override(conn, "r1", "我的整理名")
            assert state.title_override == "我的整理名"
            source = conn.execute(
                "SELECT title FROM resources WHERE resource_id='r1'"
            ).fetchone()[0]
            assert source == "来源原始标题"  # 原件永不改写（铁律 4）
            card = list_resources(conn).items[0]
            assert card.title == "来源原始标题"
            assert card.effective_title == "我的整理名"
        finally:
            conn.close()

    @pytest.mark.parametrize("blank", [None, "", "   \t "])
    def test_title_override_clear_falls_back(self, tmp_path, blank):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1", title="来源标题")
            conn.commit()
            set_title_override(conn, "r1", "临时名")
            state = set_title_override(conn, "r1", blank)  # type: ignore[arg-type]
            assert state.title_override is None
            assert list_resources(conn).items[0].effective_title == "来源标题"
        finally:
            conn.close()

    def test_updated_at_refreshes_on_write(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            set_pinned(conn, "r1", True)
            conn.execute(
                "UPDATE resource_user_state SET updated_at='2020-01-01T00:00:00.000Z'"
                " WHERE resource_id='r1'"
            )
            conn.commit()
            state = set_pinned(conn, "r1", True)  # 幂等同值重写
            assert state.updated_at != "2020-01-01T00:00:00.000Z"  # 显式刷新
            assert _TS_RE.match(state.updated_at)
        finally:
            conn.close()

    def test_soft_remove_restore_cycle(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_resource(conn, "r2")
            conn.commit()
            removed = soft_remove(conn, "r1")
            assert removed.removed_at is not None and _TS_RE.match(removed.removed_at)
            assert _ids(conn) == ["r2"]  # 默认不可见
            assert excluded_resource_ids(conn) == ("r1",)
            restored = restore(conn, "r1")
            assert restored.removed_at is None
            assert set(_ids(conn)) == {"r1", "r2"}
            assert excluded_resource_ids(conn) == ()
            # 原件仍在（软移除不删数据）
            assert conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0] == 2
        finally:
            conn.close()

    def test_soft_remove_idempotent_keeps_original_timestamp(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            soft_remove(conn, "r1")
            conn.execute(
                "UPDATE resource_user_state SET removed_at='2021-05-05T00:00:00.000Z'"
                " WHERE resource_id='r1'"
            )
            conn.commit()
            again = soft_remove(conn, "r1")  # 已移除再移除 = no-op
            assert again.removed_at == "2021-05-05T00:00:00.000Z"
        finally:
            conn.close()

    def test_restore_on_untouched_resource_is_noop_without_row(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            state = restore(conn, "r1")
            assert state.removed_at is None
            assert conn.execute(
                "SELECT COUNT(*) FROM resource_user_state"
            ).fetchone()[0] == 0  # 不为无事可做的恢复建稀疏行
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "mutate",
        [
            lambda conn: set_read_status(conn, "ghost", "read"),
            lambda conn: set_pinned(conn, "ghost", True),
            lambda conn: set_title_override(conn, "ghost", "x"),
            lambda conn: soft_remove(conn, "ghost"),
            lambda conn: restore(conn, "ghost"),
            lambda conn: add_tag(conn, "ghost", "标签"),
            lambda conn: remove_tag(conn, "ghost", "标签"),
        ],
        ids=["read", "pin", "title", "remove", "restore", "add_tag", "remove_tag"],
    )
    def test_unknown_resource_rejected(self, tmp_path, mutate):
        conn = _db(tmp_path)
        try:
            conn.commit()
            with pytest.raises(UnknownResource):
                mutate(conn)
            assert conn.execute(
                "SELECT COUNT(*) FROM resource_user_state"
            ).fetchone()[0] == 0
        finally:
            conn.close()

    def test_write_joins_caller_open_transaction(self, tmp_path):
        """与 notes.py 互操作：attach_note 不提交（隐式事务开着）→ 本模块
        写方法并入该事务，由调用方一次 COMMIT。"""
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            assert conn.execute("BEGIN") is not None  # 调用方显式开事务
            set_pinned(conn, "r1", True)
            assert conn.in_transaction  # 未被吞提交
            conn.commit()
            assert get_user_state(conn, "r1").pinned is True
        finally:
            conn.close()

    def test_self_managed_transaction_rolls_back_on_error(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()

            def boom() -> None:
                with _transaction(conn):
                    conn.execute(
                        "INSERT INTO resource_user_state (resource_id, read_status)"
                        " VALUES ('r1', 'read')"
                    )
                    raise RuntimeError("炸")

            with pytest.raises(RuntimeError, match="炸"):
                boom()
            assert not conn.in_transaction  # 已 ROLLBACK
            assert conn.execute(
                "SELECT COUNT(*) FROM resource_user_state"
            ).fetchone()[0] == 0  # 无半写状态
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 标签（user_notes kind='tag'；同资源同标签唯一）
# ---------------------------------------------------------------------------


class TestTags:
    def test_add_tag_unique_per_resource(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            first = add_tag(conn, "r1", "教程")
            second = add_tag(conn, "r1", "教程")
            assert first is not None and first.created is True
            assert second is not None and second.created is False
            assert second.note_id == first.note_id  # 幂等返回既有行
            assert conn.execute(
                "SELECT COUNT(*) FROM user_notes WHERE kind='tag'"
            ).fetchone()[0] == 1
            # 同标签可打给其他资源
            _seed_resource(conn, "r2")
            conn.commit()
            other = add_tag(conn, "r2", "教程")
            assert other is not None and other.created is True
        finally:
            conn.close()

    def test_add_tag_blank_returns_none(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            assert add_tag(conn, "r1", "") is None
            assert add_tag(conn, "r1", "   ") is None
            assert add_tag(conn, "r1", None) is None
            assert conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 0
        finally:
            conn.close()

    def test_tag_stripped_and_special_chars_kept(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            result = add_tag(conn, "r1", "  C++/深度学习 ")
            assert result is not None
            assert result.tag == "C++/深度学习"
            assert list_tags(conn, "r1") == ("C++/深度学习",)
            # strip 后与已存在标签去重
            dup = add_tag(conn, "r1", "C++/深度学习")
            assert dup is not None and dup.created is False
        finally:
            conn.close()

    def test_tags_and_notes_do_not_pollute_each_other(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            attach_note(conn, "r1", "这是备注", source="manual")
            add_tag(conn, "r1", "标签一")
            add_tag(conn, "r1", "标签二")
            card = list_resources(conn).items[0]
            assert card.note_count == 1  # kind 分列计数
            assert card.tag_count == 2
            assert card.tags == ("标签一", "标签二")  # 卡面标签字典序稳定
            assert [n["body"] for n in list_notes(conn, "r1")] == ["这是备注"]
            kinds = {
                r[0] for r in conn.execute("SELECT kind FROM user_notes WHERE resource_id='r1'")
            }
            assert kinds == {"note", "tag"}
        finally:
            conn.close()

    def test_remove_tag_only_touches_that_tag(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            add_tag(conn, "r1", "保留")
            add_tag(conn, "r1", "移除我")
            attach_note(conn, "r1", "正文备注不动", source="manual")
            assert remove_tag(conn, "r1", "移除我") == 1
            assert list_tags(conn, "r1") == ("保留",)
            assert [n["body"] for n in list_notes(conn, "r1")] == ["正文备注不动"]
            assert remove_tag(conn, "r1", "移除我") == 0  # 再删 = 0
            assert remove_tag(conn, "r1", "  ") == 0  # 空白 = 0
        finally:
            conn.close()

    def test_list_tags_insertion_order(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            add_tag(conn, "r1", "第三")  # ULID 单调：插入序稳定
            add_tag(conn, "r1", "第一")
            add_tag(conn, "r1", "第二")
            assert list_tags(conn, "r1") == ("第三", "第一", "第二")
        finally:
            conn.close()

    def test_all_tags_counts(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_resource(conn, "r2")
            _seed_resource(conn, "r3")
            conn.commit()
            add_tag(conn, "r1", "常用")
            add_tag(conn, "r2", "常用")
            add_tag(conn, "r3", "冷门")
            attach_note(conn, "r1", "备注不算标签", source="manual")
            counts = all_tags(conn)
            assert [(t.tag, t.count) for t in counts] == [("常用", 2), ("冷门", 1)]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 检索排除
# ---------------------------------------------------------------------------


class TestSearchExclusion:
    def test_excluded_tracks_remove_and_restore(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            _seed_resource(conn, "r2")
            conn.commit()
            assert excluded_resource_ids(conn) == ()
            soft_remove(conn, "r1")
            soft_remove(conn, "r2")
            restore(conn, "r1")
            assert excluded_resource_ids(conn) == ("r2",)  # 资源序稳定
        finally:
            conn.close()

    def test_removed_tag_rows_do_not_affect_exclusion(self, tmp_path):
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1")
            conn.commit()
            add_tag(conn, "r1", "x")
            assert excluded_resource_ids(conn) == ()  # 只看 removed_at
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 重启持久 + 状态与展示一致性
# ---------------------------------------------------------------------------


class TestPersistenceAndConsistency:
    def test_state_survives_connection_restart(self, tmp_path):
        path = tmp_path / "catalog.sqlite"
        conn = init_db(path)
        try:
            _seed_resource(conn, "r1", title="原始")
            conn.commit()
            set_read_status(conn, "r1", "read")
            set_pinned(conn, "r1", True)
            set_title_override(conn, "r1", "改名")
            add_tag(conn, "r1", "持久标签")
            soft_remove(conn, "r1")
        finally:
            conn.close()
        # 「重启」：新连接读同一库文件
        conn2 = catalog_connect(path)
        try:
            state = get_user_state(conn2, "r1")
            assert (state.read_status, state.pinned, state.removed_at) == (
                "read",
                True,
                state.removed_at,  # 非空即可
            )
            assert state.removed_at is not None
            assert state.title_override == "改名"
            assert list_tags(conn2, "r1") == ("持久标签",)
            assert _ids(conn2) == []  # 移除态默认不可见
            assert excluded_resource_ids(conn2) == ("r1",)
        finally:
            conn2.close()

    def test_card_reflects_all_personal_state(self, tmp_path):
        """验收：编辑（状态/标题/标签/置顶/移除/恢复）后列表卡面一致。"""
        conn = _db(tmp_path)
        try:
            _seed_resource(conn, "r1", content_type="video", title="来源标题")
            _seed_capture(conn, "c1", "r1")
            conn.commit()
            set_read_status(conn, "r1", "read")  # 视频语境=看过，UI 层文案
            set_pinned(conn, "r1", True)
            set_title_override(conn, "r1", "我的名字")
            add_tag(conn, "r1", "待整理")
            card = list_resources(conn).items[0]
            assert card.read_status == "read"
            assert card.pinned is True
            assert card.effective_title == "我的名字"
            assert card.tags == ("待整理",)
            # 状态筛选与卡面一致
            assert _ids(conn, filters=ResourceFilters(read_status="read")) == ["r1"]
            assert _ids(conn, filters=ResourceFilters(tag="待整理")) == ["r1"]
            # 移除后默认列表消失、恢复后回来（同一张卡）
            soft_remove(conn, "r1")
            assert _ids(conn) == []
            restore(conn, "r1")
            card2 = list_resources(conn).items[0]
            assert card2.resource_id == "r1"
            assert card2.read_status == "read"  # 其他整理状态不受移除/恢复影响
            assert card2.pinned is True
        finally:
            conn.close()
