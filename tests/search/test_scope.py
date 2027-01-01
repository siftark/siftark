"""SearchScope / scope_where / scope_hash 单元测试（R03-T08，契约 §3.1）。

锁定：

- 字段与默认值（排除软移除、仅当前集合 = 安全默认）；
- 归一（strip / 空串 → None / 序列去空去重）与封闭集校验（read_status、
  origins）；
- scope_where 片段：固定字面量、docs/resources 两片段占位符与 params
  对位（逐维度）、origins 的 NULL=source 语义与元数据常量假门；
- scope_hash：同范围同哈希、变维度即变、list/tuple 入参等价；
- scope_from_legacy：旧 filters dict 的兼容映射与未知键报错。
"""

from __future__ import annotations

import pytest

from siftark.search.scope import (
    READ_STATUS_VALUES,
    SearchScope,
    scope_from_legacy,
    scope_hash,
    scope_where,
)

# ---------------------------------------------------------------------------
# SearchScope：默认值 / 归一 / 校验
# ---------------------------------------------------------------------------


def test_defaults_are_safe_scope() -> None:
    """默认 = 排除软移除 + 仅当前集合（契约 §3.1 安全默认）。"""
    scope = SearchScope()
    assert scope.removed is False
    assert scope.history is False
    assert scope.capture_id is None
    assert scope.topic_id is None
    assert scope.tags == ()
    assert scope.read_status is None
    assert scope.platforms == ()
    assert scope.content_types == ()
    assert scope.origins is None
    assert scope.is_open() is False


def test_open_scope_detection() -> None:
    """removed+history 全开且无过滤维度 → is_open（片段为空）。"""
    assert SearchScope(removed=True, history=True).is_open() is True
    docs, res, params = scope_where(SearchScope(removed=True, history=True))
    assert docs == "" and res == "" and params == []
    # 任一维度收窄即不再是开放范围
    assert SearchScope(removed=True, history=True, platforms=("web",)).is_open() is False


def test_string_normalization() -> None:
    """strip / 空串归 None；序列去空、保序去重。"""
    scope = SearchScope(
        capture_id="  cap1  ",
        topic_id="   ",
        tags=("甲", "", "甲", " 乙 ", "乙"),
        platforms=["web", "web", "bilibili"],
    )
    assert scope.capture_id == "cap1"
    assert scope.topic_id is None
    assert scope.tags == ("甲", "乙")
    assert scope.platforms == ("web", "bilibili")


def test_read_status_closed_set() -> None:
    """read_status 封闭集外值 ValueError（不静默收编）。"""
    assert {"unread", "read"} == READ_STATUS_VALUES
    with pytest.raises(ValueError, match="read_status"):
        SearchScope(read_status="skimmed")


def test_origins_closed_set() -> None:
    """origins 封闭集外值 ValueError（契约 §2.2 ContentOrigin）。"""
    with pytest.raises(ValueError, match="不在封闭集"):
        SearchScope(origins=("source", "vibe"))
    scope = SearchScope(origins=["asr", "ocr", "asr"])
    assert scope.origins == ("asr", "ocr")


def test_sequence_type_check() -> None:
    """序列里的非字符串元素 ValueError。"""
    with pytest.raises(ValueError, match="只接受字符串"):
        SearchScope(tags=("甲", 1))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# scope_where：片段内容与占位符对位
# ---------------------------------------------------------------------------


def _placeholders(fragment: str) -> int:
    return fragment.count("?")


def test_placeholder_parity_docs_resources_params() -> None:
    """两片段占位符个数恒等于 len(params)（同一 params 绑定任一片段）。"""
    scopes = [
        SearchScope(),
        SearchScope(removed=True, history=True),
        SearchScope(capture_id="capX", topic_id="topY", read_status="read"),
        SearchScope(tags=("甲", "乙"), platforms=("web", "bilibili")),
        SearchScope(content_types=("article", "video")),
        SearchScope(origins=("source",)),
        SearchScope(origins=("asr", "ocr", "user_note")),
        SearchScope(
            capture_id="c", topic_id="t", tags=("甲",), read_status="unread",
            platforms=("web",), content_types=("article",), origins=("source", "asr"),
        ),
    ]
    for scope in scopes:
        docs, res, params = scope_where(scope)
        assert _placeholders(docs) == len(params), f"docs 片段占位不符: {scope}"
        assert _placeholders(res) == len(params), f"resources 片段占位不符: {scope}"


def test_default_scope_fragment_contents() -> None:
    """默认范围：docs 含软移除排除 + 当前派生集合 + selected capture；
    resources 片段只含软移除排除（资源级无历史维度）。"""
    docs, res, params = scope_where(SearchScope())
    assert "resource_user_state" in docs and "removed_at IS NOT NULL" in docs
    assert "derivation_id IS NULL" in docs and "is_current=1" in docs
    assert "TRIM(d2.text) <> ''" in docs  # selected capture 判据与引擎一致
    assert "resource_user_state" in res and "removed_at IS NOT NULL" in res
    assert "derivation" not in res
    assert params == []


def test_history_true_waives_current_conditions() -> None:
    """history=True：当前集合与 selected capture 条件整体不加。"""
    docs, res, params = scope_where(SearchScope(history=True))
    assert docs.startswith(" AND NOT EXISTS")  # 仅剩软移除排除
    assert "derivation_id" not in docs
    assert "d2.capture_id" not in docs
    assert res == docs
    assert params == []


def test_capture_pin_waives_selected_capture_only() -> None:
    """capture_id 显式：跳过 selected capture（该 capture 允许读），当前
    派生集合条件保留；docs 直限 d.capture_id、resources 经 captures 反查。"""
    scope = SearchScope(capture_id="capOLD")
    docs, res, params = scope_where(scope)
    assert "d.capture_id = ?" in docs
    assert "d2.capture_id" not in docs  # selected capture 判据不适用
    assert "derivation_id IS NULL" in docs  # 派生 current 仍生效
    assert "FROM captures sv_cap WHERE sv_cap.capture_id = ?" in res
    assert params == ["capOLD"]


def test_topic_tags_read_status_fragments() -> None:
    scope = SearchScope(topic_id="top1", tags=("甲", "乙"), read_status="read")
    docs, res, params = scope_where(scope)
    assert "topic_members sv_tm" in docs and "topic_members sv_tm" in res
    assert docs.count("user_notes sv_nt") == 2 and res.count("user_notes sv_nt") == 2
    assert "COALESCE((SELECT sv_rs.read_status" in docs
    assert "COALESCE((SELECT sv_rs.read_status" in res
    assert params == ["top1", "甲", "乙", "read"]  # 维度顺序冻结


def test_platforms_content_types_fragments() -> None:
    scope = SearchScope(platforms=("web", "bilibili"), content_types=("video",))
    docs, res, params = scope_where(scope)
    assert "r.platform IN (?,?)" in docs and "r.platform IN (?,?)" in res
    assert "r.content_type IN (?)" in docs and "r.content_type IN (?)" in res
    assert params == ["web", "bilibili", "video"]


def test_origins_fragments_null_is_source() -> None:
    """origins 含 source：NULL 行按 source 对待（OR d.origin IS NULL）；
    不含 source：纯 IN；resources 片段 = 封闭集成员校验占位（R03-T09
    假门重构：恒真、同占位数——通道路由在引擎层按成员关系分支）。"""
    with_source = SearchScope(origins=("source", "asr"))
    docs, res, params = scope_where(with_source)
    assert "(d.origin IN (?,?) OR d.origin IS NULL)" in docs
    assert params == ["source", "asr"]
    assert "d.origin" not in res  # 资源级不引用 documents
    assert res.count("?") == 2  # 占位与 docs 对齐（成员校验比较）
    assert "__clip_scope_no_metadata__" not in res  # T08 哨兵假门已废止
    # 成员校验对封闭集内值恒真（构造期 ContentOrigin.value_of 已校验）
    import sqlite3

    probe = sqlite3.connect(":memory:")
    member_sql = (
        "SELECT (? IN ('source','ai_subtitle','manual_subtitle','asr','ocr',"
        "'user_note','user_title','agent_suggestion')) AS ok"
    )
    for value in params:
        assert probe.execute(member_sql, (value,)).fetchone()[0] == 1
    probe.close()

    without_source = SearchScope(origins=("asr",))
    docs2, res2, params2 = scope_where(without_source)
    assert docs2.strip() == "AND d.capture_id" or "d.origin IN (?)" in docs2
    assert "IS NULL" not in docs2.split("d.origin IN")[1]
    assert params2 == ["asr"]
    assert res2.count("?") == 1


def test_fragments_are_static_literals() -> None:
    """片段文本不含用户输入（标签值/平台值只出现在 params）。"""
    scope = SearchScope(tags=("独一无二标签值X",), platforms=("特殊平台Y",))
    docs, res, params = scope_where(scope)
    assert "独一无二标签值X" not in docs + res
    assert "特殊平台Y" not in docs + res
    assert params == ["独一无二标签值X", "特殊平台Y"]


# ---------------------------------------------------------------------------
# scope_hash
# ---------------------------------------------------------------------------


def test_scope_hash_stable_and_sensitive() -> None:
    base = SearchScope(tags=("甲",))
    assert scope_hash(base) == scope_hash(SearchScope(tags=["甲"]))  # list≡tuple
    assert len(scope_hash(base)) == 16
    assert scope_hash(base) != scope_hash(SearchScope(tags=("乙",)))
    assert scope_hash(base) != scope_hash(SearchScope(tags=("甲",), history=True))
    assert scope_hash(base) != scope_hash(SearchScope(tags=("甲",), removed=True))
    assert scope_hash(base) != scope_hash(SearchScope())  # 空标签 ≠ 有标签


# ---------------------------------------------------------------------------
# scope_from_legacy（orchestrator/MCP 接线兼容映射）
# ---------------------------------------------------------------------------


def test_scope_from_legacy_mapping() -> None:
    scope = scope_from_legacy(
        {"platform": "bilibili", "content_type": "video"},
        include_history=True,
        exclude_removed=False,
    )
    assert scope.platforms == ("bilibili",)
    assert scope.content_types == ("video",)
    assert scope.history is True
    assert scope.removed is True
    default = scope_from_legacy(None)
    assert default == SearchScope(removed=False, history=False)


def test_scope_from_legacy_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError, match="不支持的 filter 键: tag"):
        scope_from_legacy({"tag": "甲"})
