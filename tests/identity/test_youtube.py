"""YouTube 解析：v 身份、youtu.be、shorts、list/index 进 extra、纯 list。"""

from __future__ import annotations

import pytest

from siftark.identity import IdentityError, parse


def test_watch_v():
    r = parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert r.identity.platform == "youtube"
    assert r.identity.native_id == "dQw4w9WgXcQ"
    assert r.identity.part_id is None
    assert dict(r.identity.extra) == {}


def test_youtu_be_with_playback_param():
    r = parse("https://youtu.be/dQw4w9WgXcQ?t=30")
    assert r.identity.native_id == "dQw4w9WgXcQ"
    # t 是播放位置参数，不构成身份，不进 extra
    assert dict(r.identity.extra) == {}


def test_shorts():
    r = parse("https://www.youtube.com/shorts/AbCdEfGhIjK")
    assert r.identity.native_id == "AbCdEfGhIjK"


def test_list_and_index_into_extra():
    r = parse(
        "https://www.youtube.com/watch?v=abc12345678&list=PLxyz123456&t=42&utm_source=share"
    )
    assert r.identity.native_id == "abc12345678"
    assert dict(r.identity.extra) == {"list": "PLxyz123456"}  # 有 list 无 index
    r2 = parse("https://www.youtube.com/watch?v=abc12345678&list=PLxyz123456&index=42")
    assert r2.identity.native_id == "abc12345678"
    assert dict(r2.identity.extra) == {"list": "PLxyz123456", "index": "42"}


def test_pure_playlist_list_as_native_id():
    r = parse("https://www.youtube.com/playlist?list=PLxyz123456")
    assert r.identity.native_id == "PLxyz123456"
    assert r.identity.part_id is None
    assert dict(r.identity.extra) == {}


def test_mobile_and_music_hosts():
    assert parse("https://m.youtube.com/watch?v=abc12345678").identity.native_id == "abc12345678"
    music = parse("https://music.youtube.com/watch?v=abc12345678")
    assert music.identity.native_id == "abc12345678"


def test_no_identity_raises():
    with pytest.raises(IdentityError, match="youtube"):
        parse("https://www.youtube.com/")
    with pytest.raises(IdentityError, match="youtube"):
        parse("https://www.youtube.com/@somechannel")
    with pytest.raises(IdentityError, match="youtube"):
        parse("https://www.youtube.com/watch?list=")  # 空列表参数不算身份
