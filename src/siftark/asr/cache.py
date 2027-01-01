"""ASR 结果缓存（P2-A2）：内容寻址键 + 原子 JSON 落盘。

核验报告 §7.2 的缓存教训（Q02）落地：**缓存键必须包含音频哈希、转写
模型/版本、参数与分段规则——只用视频 ID 可能混淆分 P、编辑后的版本和
语言**。:func:`cache_key` 的成分里没有、也不允许有视频 ID：同一段音频
无论来自哪条视频/哪个分 P，只要音频内容、模型、语言、参数、分段规则
一致就命中；反之任一成分变化必然未命中（旧转写绝不复用）。

落盘纪律（铁律 4 的缓存版）：每次结果写独立键文件，tmp + ``os.replace``
原子替换，不覆盖其他键；``schema_version`` 不匹配按未命中处理（读旧
格式缓存的风险大于重新转写）。缓存损坏/缺失一律返回 None，绝不 raise
（缓存问题不应炸掉转写主流程）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from siftark.asr.provider import TranscriptResult, TranscriptSegment

__all__ = ["CACHE_SCHEMA_VERSION", "AsrCache", "CacheEntry", "cache_key"]

#: 缓存文件格式版本；结构变更时递增，旧版本文件按未命中处理
CACHE_SCHEMA_VERSION = 1

#: 合法缓存键（cache_key 的输出形态）：64 位小写 hex；校验兼防路径注入
_KEY_RE = re.compile(r"\A[0-9a-f]{64}\Z")

#: 键成分分隔符（unit separator）：各成分（hex/模型 ID/语言码）中不出现
_KEY_SEP = "\x1f"


def cache_key(
    audio_sha256: str,
    model_id: str,
    language: str,
    params_digest: str,
    rules_version: int,
) -> str:
    """缓存键 = sha256(音频哈希 ‖ 模型 ID ‖ 语言 ‖ 参数摘要 ‖ 分段规则版本)。

    **不掺视频 ID**（§7.2：分 P / 编辑后版本 / 语言混淆的根源）。任一成分
    变化 → 键变化 → 必然未命中。
    """
    material = _KEY_SEP.join(
        [audio_sha256, model_id, language, params_digest, str(rules_version)]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CacheEntry:
    """一次缓存读取的完整记录（结果 + 写入时的合并元数据）。"""

    result: TranscriptResult
    merge_meta: dict[str, object]


def _result_to_dict(result: TranscriptResult) -> dict[str, object]:
    return {
        "segments": [
            {"start_ms": s.start_ms, "end_ms": s.end_ms, "text": s.text} for s in result.segments
        ],
        "raw_text": result.raw_text,
        "time_alignment": result.time_alignment,
        "coverage_status": result.coverage_status,
        "model_revision": result.model_revision,
        "error_category": result.error_category,
    }


def _opt_ms(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("timestamp must be int ms or None")
    return value


def _req_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected str")
    return value


def _result_from_dict(doc: object) -> TranscriptResult:
    if not isinstance(doc, dict):
        raise TypeError("result payload must be an object")
    raw_segments = doc["segments"]
    if not isinstance(raw_segments, list):
        raise TypeError("segments must be a list")
    segments = tuple(
        TranscriptSegment(
            start_ms=_opt_ms(item["start_ms"]),
            end_ms=_opt_ms(item["end_ms"]),
            text=_req_str(item["text"]),
        )
        for item in raw_segments
    )
    return TranscriptResult(
        segments=segments,
        raw_text=doc["raw_text"] if isinstance(doc["raw_text"], str) else None,
        time_alignment=_req_str(doc["time_alignment"]),
        coverage_status=_req_str(doc["coverage_status"]),
        model_revision=doc["model_revision"] if isinstance(doc["model_revision"], str) else None,
        error_category=doc["error_category"] if isinstance(doc["error_category"], str) else None,
    )


class AsrCache:
    """ASR 长音频转写缓存：``<root>/cache/asr/<key>.json``（root = 库根，
    由调用方传入；缓存只是库数据的一个子目录，不独立选址）。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.dir = self.root / "cache" / "asr"

    def _path(self, key: str) -> Path:
        if not isinstance(key, str) or not _KEY_RE.match(key):
            raise ValueError("cache key must be a 64-char lowercase hex string")
        return self.dir / f"{key}.json"

    def get(self, key: str) -> TranscriptResult | None:
        """读缓存结果；未命中/损坏/版本不符 → None（绝不 raise）。"""
        entry = self.load(key)
        return None if entry is None else entry.result

    def load(self, key: str) -> CacheEntry | None:
        """读缓存完整记录（结果 + merge_meta；缓存命中路径重建 LongformOutcome
        用的 segments_n / failed_segments / missing_spans 都在 meta 里）。"""
        path = self._path(key)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return None
        if not isinstance(doc, dict) or doc.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None
        try:
            result = _result_from_dict(doc["result"])
        except (KeyError, TypeError):
            return None
        meta = doc.get("merge_meta")
        return CacheEntry(result=result, merge_meta=dict(meta) if isinstance(meta, dict) else {})

    def put(self, key: str, result: TranscriptResult, *, merge_meta: Mapping[str, object]) -> None:
        """原子写缓存（tmp + ``os.replace``；父目录缺失则建，失败清理临时文件
        不留残骸）。同键覆盖即整体替换，不产生半成品。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        payload = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "key": key,
            "result": _result_to_dict(result),
            "merge_meta": dict(merge_meta),
        }
        tmp = path.with_name(f".{path.name}.tmp")
        try:
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(tmp, path)
        finally:
            # replace 成功后 tmp 已不存在；写失败时清掉半成品
            tmp.unlink(missing_ok=True)
