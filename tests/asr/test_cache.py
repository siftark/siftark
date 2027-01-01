"""cache：内容寻址键成分（不含视频 ID）、put/get 往返、原子写、坏缓存不炸。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from siftark.asr.cache import CACHE_SCHEMA_VERSION, AsrCache, cache_key
from siftark.asr.provider import TranscriptResult, TranscriptSegment

_RESULT = TranscriptResult(
    segments=(TranscriptSegment(0, 1500, "你好。"), TranscriptSegment(None, None, "无时间戳。")),
    raw_text="你好。\n无时间戳。",
    time_alignment="segment",
    coverage_status="partial",
    model_revision="qwen3-asr",
    error_category="upstream_error",
)

_BASE = {
    "audio_sha256": "a" * 64,
    "model_id": "qwen3-asr",
    "language": "zh",
    "params_digest": "b" * 64,
    "rules_version": 1,
}


def _key(**overrides) -> str:
    return cache_key(**{**_BASE, **overrides})


# ------------------------------------------------------------------ 键成分


def test_cache_key_deterministic_and_hex() -> None:
    key = _key()
    assert key == _key()
    assert len(key) == 64
    int(key, 16)  # 合法 hex


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("audio_sha256", "c" * 64),  # 换音频（分 P / 编辑后版本）→ 不命中
        ("model_id", "whisper-v3"),  # 换模型 → 不命中
        ("language", "en"),  # 换语言 → 不命中
        ("params_digest", "d" * 64),  # 换参数 → 不命中
        ("rules_version", 2),  # 分段规则版本变更 → 不命中
    ],
)
def test_cache_key_changes_with_every_component(field: str, value: object) -> None:
    assert _key(**{field: value}) != _key()


def test_cache_key_signature_has_no_video_id() -> None:
    """§7.2 教训：键成分只有音频哈希/模型/语言/参数/规则版本——签名层面
    就没有视频 ID 可掺。"""
    import inspect

    params = inspect.signature(cache_key).parameters
    assert set(params) == {
        "audio_sha256",
        "model_id",
        "language",
        "params_digest",
        "rules_version",
    }


# ------------------------------------------------------------------ 往返


def test_put_get_roundtrip(tmp_path: Path) -> None:
    cache = AsrCache(tmp_path)
    key = _key()
    cache.put(key, _RESULT, merge_meta={"segments_n": 3, "failed_segments": [1]})
    # 文件落 <root>/cache/asr/<key>.json
    path = tmp_path / "cache" / "asr" / f"{key}.json"
    assert path.is_file()
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["schema_version"] == CACHE_SCHEMA_VERSION
    assert doc["merge_meta"]["segments_n"] == 3

    got = cache.get(key)
    assert got == _RESULT  # dataclass 全字段往返相等（含 None 时间戳）


def test_load_returns_merge_meta(tmp_path: Path) -> None:
    cache = AsrCache(tmp_path)
    key = _key()
    cache.put(key, _RESULT, merge_meta={"missing_spans": [[898.0, 1798.0]], "segments_n": 3})
    entry = cache.load(key)
    assert entry is not None
    assert entry.result == _RESULT
    assert entry.merge_meta["missing_spans"] == [[898.0, 1798.0]]


def test_get_missing_key_returns_none(tmp_path: Path) -> None:
    assert AsrCache(tmp_path).get(_key()) is None
    assert AsrCache(tmp_path).load(_key()) is None


def test_get_rejects_non_hex_key(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        AsrCache(tmp_path).get("../escape")
    with pytest.raises(ValueError):
        AsrCache(tmp_path).put("../escape", _RESULT, merge_meta={})


# ------------------------------------------------------------------ 坏缓存


def _write_raw(tmp_path: Path, key: str, doc: object) -> None:
    target = tmp_path / "cache" / "asr" / f"{key}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")


def test_get_schema_version_mismatch_is_miss(tmp_path: Path) -> None:
    key = _key()
    _write_raw(
        tmp_path,
        key,
        {"schema_version": 999, "result": {"segments": []}},
    )
    assert AsrCache(tmp_path).get(key) is None


def test_get_corrupt_payload_is_miss_not_raise(tmp_path: Path) -> None:
    key = _key()
    _write_raw(tmp_path, key, "{ not json")
    assert AsrCache(tmp_path).get(key) is None
    _write_raw(tmp_path, key, {"schema_version": CACHE_SCHEMA_VERSION, "result": "不是对象"})
    assert AsrCache(tmp_path).get(key) is None
    _write_raw(
        tmp_path,
        key,
        {"schema_version": CACHE_SCHEMA_VERSION, "result": {"segments": [{"text": 1}]}},
    )
    assert AsrCache(tmp_path).get(key) is None


# ------------------------------------------------------------------ 原子写


def test_put_is_atomic_no_tmp_leftovers_and_overwrites(tmp_path: Path) -> None:
    cache = AsrCache(tmp_path)
    key = _key()
    cache.put(key, _RESULT, merge_meta={})
    cache_dir = tmp_path / "cache" / "asr"
    assert sorted(p.name for p in cache_dir.iterdir()) == [f"{key}.json"]  # 无 tmp 残骸
    other = TranscriptResult((), "替换后的结果。", "none", "complete", None, None)
    cache.put(key, other, merge_meta={"n": 2})  # 同键覆盖 = 整体替换
    assert cache.get(key) == other
    assert sorted(p.name for p in cache_dir.iterdir()) == [f"{key}.json"]
