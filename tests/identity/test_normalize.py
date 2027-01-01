"""normalize：utm/追踪剥离（保守）、hash 去除、保序 vs 排序两种口径。"""

from __future__ import annotations

from siftark.identity.normalize import (
    canonical_url_for_display,
    is_tracking_param,
    remove_fragment,
    strip_tracking_params,
)


def test_is_tracking_param_utm_prefix():
    assert is_tracking_param("utm_source")
    assert is_tracking_param("UTM_CAMPAIGN")  # 大小写不敏感
    assert is_tracking_param("utm_term")


def test_is_tracking_param_conservative_list():
    for name in ("share_source", "share_medium", "from", "spmid", "from_spmid",
                 "spm_id_from", "vd_source", "seid"):
        assert is_tracking_param(name), name


def test_is_tracking_param_identity_params_never_hit():
    # 保守原则：身份相关与不确定参数一律不算追踪
    for name in ("p", "bvid", "sn", "__biz", "mid", "idx", "v", "list", "index",
                 "id", "q", "key", "page", "modal_id", "ep", "season_id"):
        assert not is_tracking_param(name), name


def test_strip_tracking_params_keeps_order_by_default():
    url = "https://example.com/p?b=2&a=1&utm_source=x&p=3"
    assert strip_tracking_params(url) == "https://example.com/p?b=2&a=1&p=3"


def test_strip_tracking_params_removes_fragment():
    url = "https://example.com/p?a=1&utm_term=k#section-3"
    assert strip_tracking_params(url) == "https://example.com/p?a=1"


def test_strip_tracking_params_empty_value_kept():
    url = "https://example.com/p?a=&utm_source=x"
    assert strip_tracking_params(url) == "https://example.com/p?a="


def test_strip_tracking_params_all_stripped_leaves_no_mark():
    url = "https://example.com/p?utm_source=x&utm_medium=y"
    assert strip_tracking_params(url) == "https://example.com/p"


def test_strip_tracking_params_sorted_mode_for_display():
    url = "https://example.com/p?z=9&a=1&m=3&utm_source=x"
    assert strip_tracking_params(url, keep_order=False) == "https://example.com/p?a=1&m=3&z=9"


def test_canonical_url_for_display_order_independent():
    a = canonical_url_for_display("https://example.com/p?b=2&a=1&utm_source=x#frag")
    b = canonical_url_for_display("https://example.com/p?a=1&b=2")
    assert a == b == "https://example.com/p?a=1&b=2"


def test_remove_fragment_verbatim_rest():
    assert remove_fragment("https://example.com/p?q=1#x/y") == "https://example.com/p?q=1"
    assert remove_fragment("https://example.com/p") == "https://example.com/p"
