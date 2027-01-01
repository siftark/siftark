"""stdlib 单调 ULID 生成器（26 字符 Crockford Base32，时间有序）。

ULID 布局：48-bit 毫秒时间戳（10 字符）+ 80-bit 随机（16 字符）= 26 字符。
resource_id / job_id 都用它：时间有序便于按创建顺序浏览，且不引第三方依赖
（选型纪律：Python 3.12 stdlib + uv 锁定的最小依赖集）。

单调性保证：同一毫秒内随机部分 +1（进程内加锁串行化），因此任意两次
连续生成的 ULID 字典序严格递增——固定宽度编码下字典序 = 数值序。
随机部分溢出（概率 ~2^-80/毫秒）时等待下一毫秒重起随机。
"""

from __future__ import annotations

import secrets
import threading
import time

_CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_LEN = 26
_TIME_LEN = 10
_RANDOM_LEN = 16
_TIME_BITS = 48
_RANDOM_BITS = 80
_RANDOM_MAX = (1 << _RANDOM_BITS) - 1
_TIME_MAX = (1 << _TIME_BITS) - 1

_lock = threading.Lock()
_last_ms: int = -1
_last_random: int = 0


def _encode(value: int, length: int) -> str:
    """把非负整数编码成定长 Crockford Base32（高位补零）。"""
    chars: list[str] = []
    for _ in range(length):
        value, rem = divmod(value, 32)
        chars.append(_CROCKFORD_ALPHABET[rem])
    chars.reverse()
    return "".join(chars)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def new_ulid() -> str:
    """生成 26 字符单调 ULID（线程安全；同毫秒内字典序严格递增）。"""
    global _last_ms, _last_random
    with _lock:
        ms = _now_ms()
        if ms > _last_ms:
            random_int = secrets.randbits(_RANDOM_BITS)
        else:
            # 同毫秒：在上一随机部分上加一，保单调
            ms = _last_ms
            random_int = _last_random + 1
            if random_int > _RANDOM_MAX or ms > _TIME_MAX:
                # 80-bit 溢出：等到下一毫秒重起随机（正常运行几乎不可能触达）
                while (next_ms := _now_ms()) <= _last_ms:
                    time.sleep(0.0002)
                ms = next_ms
                random_int = secrets.randbits(_RANDOM_BITS)
        _last_ms = ms
        _last_random = random_int
        return _encode(ms, _TIME_LEN) + _encode(random_int, _RANDOM_LEN)
