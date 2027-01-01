"""本地决策引擎的客户端与脱敏日志（R12）。

只被 policy.local_decision_model.enabled=True 的执行路径调用——
缺省=False，不触发任何 HTTP 或本地模型启动。日志附脱敏原则：
- state（被判断的原文）**只存 sha256 前缀**
- 问题侧（criteria / instructions 这种已知小集合）完整记录
- 应答只记录概率分布与最终标签，不重复记 state 文本
- 写日志失败 fail-silent：决策流程不被日志中断（与 jobs/ 既有纪律一致）
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from siftark.policy.chat import is_loopback_http_url
from siftark.policy.local_decision_model import LocalDecisionModelOptions

_LOG = logging.getLogger(__name__)

DECISION_LOG_DIR_NAME = "decisions"  # library/jobs/decisions/<date>.jsonl
_MAX_DECISION_RESPONSE_BYTES = 64 * 1024


class DecisionClientError(Exception):
    """决策模型不可达或应答非法时上抛，调用侧统一按"模型缺席"处理。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed on any HTTP redirect so loopback-only requests never hop elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        raise DecisionClientError(f"local decision model redirect forbidden ({code})")


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def _state_sha256(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()[:16]


class DecisionLogger:
    """Append-only JSONL 决策审计日志。state 不落地。"""

    def __init__(self, library_root: Path) -> None:
        self._dir = Path(library_root) / "jobs" / DECISION_LOG_DIR_NAME

    def _path_for_now(self) -> Path:
        today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        return self._dir / f"{today}.jsonl"

    def append(
        self,
        *,
        scenario: str,
        state: str,
        question_id: str,
        question_type: str,
        label: Any,
        probability: float | None,
        confidence: float | None,
        latency_ms: float,
        model_release: str,
        automatable: bool,
        note: str | None = None,
    ) -> None:
        rec = {
            "ts": datetime.now(tz=UTC).isoformat(timespec="milliseconds"),
            "scenario": scenario,
            "state_sha16": _state_sha256(state),
            "state_chars": len(state),
            "question_id": question_id,
            "question_type": question_type,
            "label": label,
            "probability": probability,
            "confidence": confidence,
            "automatable": automatable,
            "latency_ms": round(latency_ms, 1),
            "model_release": model_release,
        }
        if note:
            rec["note"] = note
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            with self._path_for_now().open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            _LOG.warning("decision log append failed (best-effort): %s", type(exc).__name__)


class LocalDecisionClient:
    """向 127.0.0.1 上的 jev-style 服务发问；一切失败 → DecisionClientError。

    本客户端**不缓存**——summarize 路径同 capture 的同一批决策由本次调用
    账本覆盖，跨 capture 重复调用被视为新决策。
    """

    def __init__(
        self,
        options: LocalDecisionModelOptions,
        *,
        library_root: Path,
        scenario: str,
    ) -> None:
        if not options.enabled:
            raise DecisionClientError("local_decision_model is disabled in policy")
        self._options = options
        self._logger = DecisionLogger(library_root)
        self._scenario = scenario
        self._timeout_s = options.timeout_ms / 1000.0

    @property
    def model_release(self) -> str:
        return self._options.model_release

    def noul(
        self, *, state: str, question_id: str, instructions: str
    ) -> tuple[float, float, float, bool]:
        """返回 (P(true), confidence, latency_ms, automatable)。

        ``automatable`` 为 True 且 p_true < 0.25 时，调用方可以**自动跳过**；
        这是 R12 与 spike 实测达标线的等宽判定（0 误放行 + 47.8% 负例过滤）。

        对 noul 模型而言：conf = |2·P(true) − 1|（jev-style 文档口径），
        自动化 ≥ conf ≥ 0.7 ≈ |p−0.5| ≥ 0.35 ⇒ p ≤ 0.15 或 ≥ 0.85。再加
        p<0.25 限制就只剩"p 极低且模型自评自信"这一最干净子集。
        """
        base_url = self._options.base_url.strip().rstrip("/")
        if not is_loopback_http_url(base_url):
            raise DecisionClientError("local decision model base_url must be loopback")
        body = {
            "state": state,
            "questions": {question_id: {"type": "noul", "instructions": instructions}},
        }
        req = urllib.request.Request(
            f"{base_url}/v1/systemone",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"content-type": "application/json"},
            method="POST",
        )
        t0 = time.monotonic()
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self._timeout_s) as resp:
                if resp.status != 200:
                    raise DecisionClientError(f"local decision model http {resp.status}")
                raw = resp.read(_MAX_DECISION_RESPONSE_BYTES + 1)
                if len(raw) > _MAX_DECISION_RESPONSE_BYTES:
                    raise DecisionClientError("local decision model response too large")
                payload = json.loads(raw.decode("utf-8"))
        except DecisionClientError:
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            raise DecisionClientError(
                f"local decision model unreachable: {type(exc).__name__}"
            ) from exc
        latency_ms = (time.monotonic() - t0) * 1000.0
        try:
            answer = payload["answers"][question_id]
            if answer.get("type") != "noul":
                raise DecisionClientError(f"unexpected answer type: {answer.get('type')!r}")
            raw_prob = answer["noul"]
            if isinstance(raw_prob, bool):
                raise ValueError("bool probability")
            p_true = float(raw_prob)
        except (KeyError, TypeError, ValueError) as exc:
            raise DecisionClientError(f"malformed decision response: {type(exc).__name__}") from exc
        if not math.isfinite(p_true) or not (0.0 <= p_true <= 1.0):
            raise DecisionClientError("decision probability out of [0, 1] bounds")
        confidence = abs(p_true - 0.5) * 2.0
        # R12 spike 实测判定：只把“最干净子集”标记为自动可跳过
        automatable = confidence >= self._options.confidence_threshold and p_true < 0.25
        self._logger.append(
            scenario=self._scenario,
            state=state,
            question_id=question_id,
            question_type="noul",
            label=None,
            probability=p_true,
            confidence=confidence,
            latency_ms=latency_ms,
            model_release=self._options.model_release,
            automatable=automatable,
        )
        return p_true, confidence, latency_ms, automatable


__all__ = [
    "DECISION_LOG_DIR_NAME",
    "DecisionClientError",
    "DecisionLogger",
    "LocalDecisionClient",
]
