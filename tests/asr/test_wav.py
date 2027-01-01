"""WAV 生成器：stdlib wave 生成恰好 512 字节的合法静音 WAV（不依赖 ffmpeg）。"""

from __future__ import annotations

import io
import wave

import pytest

from siftark.asr import PROBE_WAV_BYTES, make_silence_wav


def test_exactly_512_bytes() -> None:
    assert len(make_silence_wav()) == PROBE_WAV_BYTES == 512


def test_is_valid_silent_wav() -> None:
    data = make_silence_wav()
    with wave.open(io.BytesIO(data), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 8000
        frames = reader.getnframes()
        assert frames > 0
        # 全静音：每样本 0x0000（little-endian 16-bit）
        assert reader.readframes(frames) == b"\x00\x00" * frames


def test_other_sizes_still_exact() -> None:
    for target in (1024, 4096):
        data = make_silence_wav(target)
        assert len(data) == target
        with wave.open(io.BytesIO(data), "rb") as reader:
            assert reader.getnframes() > 0


def test_too_small_target_rejected() -> None:
    with pytest.raises(ValueError, match="too small"):
        make_silence_wav(16)
