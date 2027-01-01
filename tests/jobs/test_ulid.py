"""stdlib 单调 ULID 单测（26 字符 Crockford Base32）。"""

from __future__ import annotations

from siftark.jobs.ulid import new_ulid

#: Crockford Base32 字母表（去掉易混淆的 I L O U）
CROCKFORD = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


class TestUlid:
    def test_length_is_26(self):
        for _ in range(50):
            assert len(new_ulid()) == 26

    def test_alphabet_is_crockford_base32(self):
        for _ in range(200):
            assert set(new_ulid()) <= CROCKFORD

    def test_monotonic_lexicographic(self):
        ids = [new_ulid() for _ in range(300)]
        for earlier, later in zip(ids, ids[1:], strict=False):
            assert earlier < later

    def test_timestamp_part_moves_forward(self):
        # 前 10 字符编码毫秒时间戳：不同毫秒生成的 ULID 前缀非降
        a, b = new_ulid(), new_ulid()
        assert a[:10] <= b[:10]
