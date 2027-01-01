"""R03-T03 hash 路由身份：路由 fragment 参与去重、普通锚点归并、编码与
重复斜杠归一、路由判定依据可追溯、旧合并键别名建议、token 脱敏、幂等。

三个冻结 case 只读引用 ``tests/fixtures/r03/hash-routes.json``（冻结件
不改；case 1 的 ``frozen_bug_result.same_identity=true`` 是修复前基线，
本文件断言修复后行为）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.identity import IdentityError, ShortLinkUnresolved, parse
from siftark.identity.routes import (
    classify_fragment,
    legacy_merged_identity,
    normalize_route_fragment,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "r03" / "hash-routes.json"


def _case(name: str) -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {c["name"]: c for c in data["cases"]}[name]


# --------------------------------------------------------------- 冻结反例三 case


def test_frozen_case_hash_route_pages_distinct():
    case = _case("hash_route_pages_distinct")
    alpha, beta = (parse(u) for u in case["urls"])
    # 修复前基线 frozen_bug_result.same_identity=true（R03 分析 8e5c9e9）
    assert alpha.identity.dedup_key() != beta.identity.dedup_key()
    # 重复提交各自幂等
    assert parse(case["urls"][0]).identity.dedup_key() == alpha.identity.dedup_key()
    assert parse(case["urls"][1]).identity.dedup_key() == beta.identity.dedup_key()


def test_frozen_case_plain_anchor_same_identity():
    case = _case("plain_anchor_same_identity")
    a, b = (parse(u) for u in case["urls"])
    assert a.identity.dedup_key() == b.identity.dedup_key()
    # 与无锚点裸页同身份（不膨胀收藏）
    assert a.identity.dedup_key() == parse("https://anchor.example.test/docs").identity.dedup_key()


def test_frozen_case_explicit_site_entry():
    case = _case("explicit_site_entry")
    a, b = (parse(u) for u in case["urls"])
    assert a.identity.dedup_key() == b.identity.dedup_key()
    assert a.identity.native_id == "https://example.test/"


# ------------------------------------------------------- 路由 fragment 身份细节


def test_route_fragment_in_native_id_canonical_form():
    r = parse("https://hash.example.test/#/articles/alpha")
    assert r.identity.native_id == "https://hash.example.test/#/articles/alpha"
    assert r.identity.part_id is None


def test_route_fragment_duplicate_slashes_and_trailing_merge():
    a = parse("https://hash.example.test/#/articles/alpha")
    for variant in (
        "https://hash.example.test/#/articles//alpha/",
        "https://hash.example.test/#//articles/alpha",
    ):
        assert parse(variant).identity.dedup_key() == a.identity.dedup_key(), variant


def test_route_fragment_unicode_and_percent_case_merge():
    a = parse("https://hash.example.test/#/标签/热")
    b = parse("https://hash.example.test/#/%E6%A0%87%E7%AD%BE/%E7%83%AD")
    c = parse("https://hash.example.test/#/%e6%a0%87%e7%ad%be/%e7%83%ad")
    assert a.identity.dedup_key() == b.identity.dedup_key() == c.identity.dedup_key()
    # 规范形态统一为百分号大写编码
    assert b.identity.native_id == "https://hash.example.test/#/%E6%A0%87%E7%AD%BE/%E7%83%AD"


def test_route_fragment_query_tracking_stripped_same_route_merged():
    a = parse("https://hash.example.test/#/search?q=clip")
    b = parse("https://hash.example.test/#/search?q=clip&utm_source=x")
    assert a.identity.dedup_key() == b.identity.dedup_key()
    # 查询值不同 = 不同路由参数页（same-page 参数语义沿用主查询口径：保留）
    c = parse("https://hash.example.test/#/search?q=other")
    assert c.identity.dedup_key() != a.identity.dedup_key()


def test_hashbang_fragment_is_route():
    a = parse("https://hash.example.test/#!/articles/alpha")
    assert a.route_basis == "route_fragment"
    # 保守：! 作为普通段保留在规范形态里（规范 fragment 恒为前导斜杠段
    # 序列；不猜测 #!/ 与 #/ 是否同一路由，二者不归并）
    assert a.identity.native_id == "https://hash.example.test/#/!/articles/alpha"
    assert parse(a.identity.native_id).identity.native_id == a.identity.native_id


# ------------------------------------------------------------ 路径编码/斜杠归一


def test_path_unicode_and_percent_case_merge():
    a = parse("https://example.test/wiki/文章")
    b = parse("https://example.test/wiki/%E6%96%87%E7%AB%A0")
    c = parse("https://example.test/wiki/%e6%96%87%e7%ab%a0")
    assert a.identity.dedup_key() == b.identity.dedup_key() == c.identity.dedup_key()
    assert b.identity.native_id == "https://example.test/wiki/%E6%96%87%E7%AB%A0"


def test_path_percent_2f_not_confused_with_separator():
    # %2F 是段内字面斜杠：大小写归一，但不与路径分隔符混同
    a = parse("https://example.test/a%2fb")
    b = parse("https://example.test/a%2Fb")
    c = parse("https://example.test/a/b")
    assert a.identity.dedup_key() == b.identity.dedup_key()
    assert a.identity.dedup_key() != c.identity.dedup_key()


def test_path_duplicate_slashes_merge():
    a = parse("https://example.test//a///b/")
    b = parse("https://example.test/a/b")
    assert a.identity.dedup_key() == b.identity.dedup_key()
    assert a.identity.native_id == "https://example.test/a/b"


def test_sub_delim_characters_kept_verbatim_in_path():
    # pchar 子集（括号/冒号等）保持字面，不被补码改写
    r = parse("https://en.wikipedia.org/wiki/Foo_(bar):x,y")
    assert r.identity.native_id == "https://en.wikipedia.org/wiki/Foo_(bar):x,y"


# --------------------------------------------------------------- 路由判定依据


@pytest.mark.parametrize(
    ("url", "basis"),
    [
        ("https://example.test/docs", "none"),
        ("https://example.test/docs#chapter-1", "anchor"),
        ("https://example.test/#/articles/alpha", "route_fragment"),
    ],
)
def test_route_basis_recorded(url, basis):
    assert parse(url).route_basis == basis


def test_platform_url_fragment_basis_recorded_but_identity_unchanged():
    # 平台身份由平台路径/查询决定；fragment 只记录判定依据，不进身份
    anchor = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ#t=90")
    route = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ#/share")
    bare = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert anchor.route_basis == "anchor"
    assert route.route_basis == "route_fragment"
    assert bare.route_basis == "none"
    assert (
        anchor.identity.dedup_key() == route.identity.dedup_key() == bare.identity.dedup_key()
    )


# ------------------------------------------------------- 旧数据兼容（不拆分）


def test_needs_review_flag_only_for_route_fragment():
    assert parse("https://example.test/#/articles/alpha").needs_review is True
    assert parse("https://example.test/docs#chapter-1").needs_review is False
    assert parse("https://example.test/docs").needs_review is False


def test_needs_review_false_for_platform_route_fragment():
    # 审查 Minor #1 回归：平台身份不依赖 fragment，needs_review 置位即
    # 假阳性——route_basis 仍如实记录，但待复核位只对 web 成立。
    plat = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ#/share")
    assert plat.route_basis == "route_fragment"
    assert plat.needs_review is False


def test_legacy_merged_identity_for_route():
    r = parse("https://hash.example.test/#/articles/alpha")
    legacy = legacy_merged_identity(r.identity)
    assert legacy is not None
    # 旧规则合并键 = 修复前的 native_id（fragment 一律剥离）
    assert legacy.native_id == "https://hash.example.test/"
    bare = parse("https://hash.example.test/")
    assert legacy.dedup_key() == bare.identity.dedup_key()


def test_legacy_merged_identity_none_outside_route():
    assert legacy_merged_identity(parse("https://example.test/docs").identity) is None
    assert legacy_merged_identity(parse("https://example.test/docs#c").identity) is None
    # 平台身份（native_id 非 URL）不参与别名建议
    plat = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert legacy_merged_identity(plat.identity) is None


# ------------------------------------------------------------------- 幂等


def test_route_identity_reparse_stable():
    r = parse("https://hash.example.test/#/articles/alpha?utm_source=x")
    again = parse(r.identity.native_id)
    assert again.identity.native_id == r.identity.native_id
    assert again.identity.dedup_key() == r.identity.dedup_key()
    assert again.route_basis == "route_fragment"


def test_repeated_submit_same_key():
    url = "https://hash.example.test/#/articles/beta"
    keys = {parse(url).identity.dedup_key() for _ in range(3)}
    assert len(keys) == 1


# ------------------------------------------------------------- 短链最终 URL


def test_short_link_to_hash_route_distinct_and_resolved_recorded():
    def expander(url: str) -> str:
        return {
            "https://bit.ly/alpha": "https://hash.example.test/#/articles/alpha",
            "https://bit.ly/beta": "https://hash.example.test/#/articles/beta",
        }[url]

    a = parse("https://bit.ly/alpha", expander=expander)
    b = parse("https://bit.ly/beta", expander=expander)
    assert a.resolved_page_url == "https://hash.example.test/#/articles/alpha"
    assert a.identity.dedup_key() != b.identity.dedup_key()
    assert a.route_basis == "route_fragment"
    # 展开结果与直连同路由幂等命中
    direct = parse("https://hash.example.test/#/articles/alpha")
    assert a.identity.dedup_key() == direct.identity.dedup_key()


# ------------------------------------------------------- 安全：token 不回显


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?access_token=S3CRET&sig=abc",
        "https://youtu.be/?access_token=S3CRET",
    ],
)
def test_identity_error_messages_redact_tokens(url):
    with pytest.raises(IdentityError) as excinfo:
        parse(url)
    assert "S3CRET" not in str(excinfo.value)


def test_short_link_unresolved_message_redacts_query():
    with pytest.raises(ShortLinkUnresolved) as excinfo:
        parse("https://bit.ly/x?access_token=S3CRET&uin=42")
    assert "S3CRET" not in str(excinfo.value)
    assert "uin" not in str(excinfo.value)
    # 属性保留完整原短链（后续展开器需要），消息才是对外文案面
    assert excinfo.value.url == "https://bit.ly/x?access_token=S3CRET&uin=42"


# ----------------------------------------------------------- 分类器单元


@pytest.mark.parametrize(
    ("fragment", "expected"),
    [
        ("", "none"),
        ("chapter-1", "anchor"),
        ("t=90", "anchor"),
        ("/articles/alpha", "route_fragment"),
        ("articles/alpha", "route_fragment"),
        ("!/articles/alpha", "route_fragment"),
        ("/", "route_fragment"),
    ],
)
def test_classify_fragment(fragment, expected):
    assert classify_fragment(fragment) == expected


def test_normalize_route_fragment_shape():
    assert normalize_route_fragment("/articles/alpha") == "/articles/alpha"
    assert normalize_route_fragment("//articles/alpha/") == "/articles/alpha"
    assert normalize_route_fragment("/search?q=1&utm_source=x") == "/search?q=1"
    assert normalize_route_fragment("/x?") == "/x"
