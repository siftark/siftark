"""Record actual HTTP attempts using fresh, backup-coordinated connections.

Observability is best effort and never retries a model request. Only explicitly
whitelisted usage numbers enter SQLite; prompts, replies, headers and error
bodies have no storage path here. A crash leaves an honest pending entry.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

from siftark.jobs import new_ulid

log = logging.getLogger(__name__)
UNKNOWN = "unknown"
MAX_TOKENS = 10**12
CATEGORIES = frozenset(
    {
        "timeout",
        "upstream_error",
        "key_invalid",
        "model_unavailable",
        "decode_error",
        "client_error",
        "output_truncated",
    }
)


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def model_identity(value: object) -> str:
    if (
        isinstance(value, str)
        and len(value) <= 256
        and "://" not in value
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+/:-]*", value)
    ):
        return value
    return UNKNOWN


def provider_identity(endpoint: str) -> str:
    """Keep host/port only, never URL credentials, path, query or fragment."""
    try:
        parts = urlsplit(endpoint)
        host = (parts.hostname or "").lower().encode("idna").decode("ascii")
        if not host or not re.fullmatch(r"[a-z0-9.:-]+", host):
            return UNKNOWN
        port = parts.port
        host = f"[{host}]" if ":" in host else host
        return host + (f":{port}" if port and port not in (80, 443) else "")
    except (ValueError, UnicodeError):
        return UNKNOWN


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_TOKENS else None


def usage_fields(doc: object) -> dict[str, int | None]:
    fields = dict.fromkeys(
        (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_miss_tokens",
            "reasoning_tokens",
        )
    )
    if not isinstance(doc, dict) or not isinstance(doc.get("usage"), dict):
        return fields
    usage = doc["usage"]
    inp = _count(usage.get("prompt_tokens"))
    out = _count(usage.get("completion_tokens"))
    details = usage.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    hit = _count(usage.get("prompt_cache_hit_tokens", details.get("cached_tokens")))
    miss = _count(usage.get("prompt_cache_miss_tokens"))
    # No guessing when cache breakdown contradicts the reported input total.
    if (
        inp is None
        or (hit is not None and hit > inp)
        or (miss is not None and miss > inp)
        or hit is not None
        and miss is not None
        and hit + miss != inp
    ):
        hit = miss = None
    elif hit is not None:
        miss = inp - hit
    elif miss is not None:
        hit = inp - miss
    output_details = usage.get("completion_tokens_details")
    output_details = output_details if isinstance(output_details, dict) else {}
    reasoning = _count(output_details.get("reasoning_tokens"))
    if out is None or (reasoning is not None and reasoning > out):
        reasoning = None
    return fields | {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": hit,
        "cache_miss_tokens": miss,
        "reasoning_tokens": reasoning,
    }


class UsageRecorder:
    def __init__(
        self,
        connections: Callable,
        *,
        purpose: str,
        run_id: str | None = None,
        job_id: str | None = None,
    ):
        if purpose not in {
            "chat", "summary", "qa", "translation", "acquisition"
        } or (run_id and job_id):
            raise ValueError("invalid usage context")
        self.connections = connections
        self.purpose = purpose
        self.run_id = run_id
        self.job_id = job_id

    def begin(self, endpoint: str, model: str | None) -> Attempt | None:
        request_id = new_ulid()
        started = stamp()
        try:
            with self.connections() as conn:
                conn.execute(
                    "INSERT INTO llm_requests(request_id,started_at,provider,model,purpose,"
                    "state,run_id,job_id) VALUES(?,?,?,?,?,'pending',?,?)",
                    (
                        request_id,
                        started,
                        provider_identity(endpoint),
                        model_identity(model),
                        "summary" if self.purpose == "translation" else
                        "qa" if self.purpose == "acquisition" else self.purpose,
                        self.run_id,
                        self.job_id,
                    ),
                )
                conn.commit()
        except Exception:
            # No exception/body repr: SQLite errors can contain supplied data.
            log.warning("LLM usage metadata could not be saved")
            return None
        return Attempt(self, request_id)


class Attempt:
    def __init__(self, recorder: UsageRecorder, request_id: str):
        self.recorder = recorder
        self.request_id = request_id
        self.started = time.monotonic()
        self.done = False

    def finish(
        self,
        *,
        state: str,
        status: int | None = None,
        category: str | None = None,
        doc: object = None,
    ) -> None:
        if self.done:
            return
        self.done = True
        fields = usage_fields(doc)
        if state not in {"success", "partial", "failed"}:
            state = "failed"
        category = category if category in CATEGORIES else None
        status = status if type(status) is int and 100 <= status <= 599 else None
        elapsed = max(0, int((time.monotonic() - self.started) * 1000))
        try:
            with self.recorder.connections() as conn:
                conn.execute(
                    "UPDATE llm_requests SET finished_at=?,state=?,http_status=?,"
                    "error_category=?,duration_ms=?,input_tokens=?,output_tokens=?,"
                    "cache_read_tokens=?,cache_miss_tokens=?,reasoning_tokens=? "
                    "WHERE request_id=? AND state='pending'",
                    (stamp(), state, status, category, elapsed, *fields.values(), self.request_id),
                )
                conn.commit()
        except Exception:
            log.warning("LLM usage result could not be saved")
