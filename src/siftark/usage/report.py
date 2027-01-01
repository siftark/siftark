"""Read-only accounting views. Legacy counters are weighted, not invented calls."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from siftark.usage.ledger import UNKNOWN, model_identity, provider_identity, stamp

PURPOSES = {"chat": "收藏对话", "summary": "收藏总结", "qa": "资料问答", "translation": "中文翻译",
            "acquisition": "内容获取与检查"}


def rate(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError("单价须为非负数字，每百万 Token 不超过 1000000。")
    try:
        number = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ValueError("单价格式不正确。") from exc
    if not number.is_finite() or not 0 <= number <= 1_000_000 or number.as_tuple().exponent < -12:
        raise ValueError("单价须为非负数字，最多 12 位小数。")
    return format(number, "f")


def save_price(
    conn: sqlite3.Connection,
    *,
    provider: str,
    model: str,
    currency: str,
    input_per_million: str | None,
    output_per_million: str | None,
    cache_per_million: str | None,
) -> None:
    if (
        provider == UNKNOWN
        or provider_identity("https://" + provider) != provider
        or model == UNKNOWN
        or model_identity(model) != model
        or currency not in {"USD", "CNY"}
    ):
        raise ValueError("请选择有效供应商、模型和币种。")
    values = [rate(v) for v in (input_per_million, output_per_million, cache_per_million)]
    conn.execute(
        "INSERT INTO llm_prices VALUES(?,?,?,?,?,?,?) ON CONFLICT(provider,model,currency) "
        "DO UPDATE SET input_per_million=excluded.input_per_million,"
        "output_per_million=excluded.output_per_million,cache_per_million=excluded.cache_per_million,"
        "updated_at=excluded.updated_at",
        (provider, model, currency, *values, stamp()),
    )
    conn.commit()


def _cost(row: dict, price: dict | None) -> Decimal | None:
    inp, out = row["input_tokens"], row["output_tokens"]
    if inp is None or out is None:
        return None
    if inp == out == 0:
        return Decimal(0)
    if price is None:
        return None
    normal, output, cache = (
        Decimal(price[key]) if price[key] is not None else None
        for key in ("input_per_million", "output_per_million", "cache_per_million")
    )
    # Blank cache price explicitly means a flat input rate in the price editor.
    cache = normal if cache is None else cache
    hit = row["cache_read_tokens"]
    if inp and hit is None:
        if normal is None or normal != cache:
            return None
        input_cost = inp * normal
    else:
        hit = hit or 0
        miss = inp - hit
        if (miss and normal is None) or (hit and cache is None):
            return None
        input_cost = miss * (normal or 0) + hit * (cache or 0)
    if out and output is None:
        return None
    return (input_cost + out * (output or 0)) / 1_000_000


def _aggregate(rows: list[dict]) -> dict:
    requests = sum(r["requests"] for r in rows)
    known = [r for r in rows if r["input_tokens"] is not None and r["output_tokens"] is not None]
    costs = [r["cost"] for r in rows if r["cost"] is not None]
    cached = [
        r for r in rows if r["input_tokens"] is not None and r["cache_read_tokens"] is not None
    ]
    cache_input = sum(r["input_tokens"] for r in cached)
    terminal = [r for r in rows if not r["legacy"] and r["state"] != "pending"]
    success = sum(r["state"] in {"success", "partial"} for r in terminal)
    result = {
        "requests": requests,
        "legacy_requests": sum(r["requests"] for r in rows if r["legacy"]),
        "token_requests": len(known),
        "tokens": sum(r["input_tokens"] + r["output_tokens"] for r in known) if known else None,
        "cost_requests": len(costs),
        "cost": format(sum(costs), "f") if costs else None,
        "cache_requests": len(cached),
        "cache_rate": sum(r["cache_read_tokens"] for r in cached) / cache_input
        if cache_input
        else None,
        "success_rate": success / len(terminal) if terminal else None,
        "terminal_requests": len(terminal),
    }
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_miss_tokens",
        "reasoning_tokens",
    ):
        values = [r[key] for r in rows if r[key] is not None]
        result[key] = sum(values) if values else None
    durations = [r["duration_ms"] for r in terminal if r["duration_ms"] is not None]
    result["avg_duration_ms"] = sum(durations) / len(durations) if durations else None
    return result


def _legacy(conn: sqlite3.Connection) -> list[dict]:
    # Subtract the whole run/job ledger BEFORE applying date/provider filters.
    # An old counter cannot be split into fake individual dates or outcomes.
    runs = conn.execute("""SELECT a.run_id AS id,a.created_at,
        max(0,a.model_calls-coalesce(u.n,0)) AS n FROM agent_runs a
        LEFT JOIN (SELECT run_id,count(*) n FROM llm_requests WHERE run_id IS NOT NULL
                   GROUP BY run_id) u ON u.run_id=a.run_id WHERE a.model_calls>0""")
    jobs = conn.execute("""SELECT a.job_id AS id,a.created_at,a.kind,
        max(0,a.cost_calls-coalesce(u.n,0)) AS n FROM jobs a
        LEFT JOIN (SELECT job_id,count(*) n FROM llm_requests WHERE job_id IS NOT NULL
                   GROUP BY job_id) u ON u.job_id=a.job_id
        WHERE a.kind IN ('summarize','translate') AND a.cost_calls>0""")
    rows = []
    for purpose, records in (("chat", runs), ("summary", jobs)):
        for row in records:
            if row["n"]:
                rows.append(
                    {
                        "request_id": "legacy-" + row["id"],
                        "started_at": row["created_at"],
                        "provider": UNKNOWN,
                        "model": UNKNOWN,
                        "purpose": "translation" if purpose == "summary"
                        and row["kind"] == "translate" else purpose,
                        "state": "legacy",
                        "requests": row["n"],
                        "legacy": True,
                        "input_tokens": None,
                        "output_tokens": None,
                        "cache_read_tokens": None,
                        "cache_miss_tokens": None,
                        "reasoning_tokens": None,
                        "duration_ms": None,
                        "http_status": None,
                        "error_category": None,
                    }
                )
    return rows


def report(
    conn: sqlite3.Connection,
    *,
    days: int = 30,
    provider: str = "",
    model: str = "",
    purpose: str = "",
    currency: str = "USD",
    timezone: str = "Asia/Shanghai",
    page: int = 1,
    now: datetime | None = None,
) -> dict:
    if (
        days not in {7, 30, 90, 365}
        or currency not in {"USD", "CNY"}
        or purpose not in {"", *PURPOSES}
    ):
        raise ValueError("统计筛选条件不正确。")
    if len(provider) > 260 or len(model) > 256 or len(timezone) > 80 or not 1 <= page <= 1_000_000:
        raise ValueError("统计筛选条件不正确。")
    try:
        zone = ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("时区不正确。") from exc
    now = now or datetime.now(UTC)
    today = now.astimezone(zone).date()
    first = today - timedelta(days=days - 1)
    start = datetime.combine(first, time.min, zone).astimezone(UTC)
    end = datetime.combine(today + timedelta(days=1), time.min, zone).astimezone(UTC)
    prices = [
        dict(r) for r in conn.execute("SELECT * FROM llm_prices ORDER BY provider,model,currency")
    ]
    price_map = {(p["provider"], p["model"]): p for p in prices if p["currency"] == currency}
    modern = [
        dict(r) | {"legacy": False, "requests": 1}
        for r in conn.execute(
            "SELECT request_id,started_at,provider,model,"
            "CASE WHEN job_id IN (SELECT job_id FROM jobs WHERE kind='translate') "
            "THEN 'translation' WHEN job_id IN (SELECT job_id FROM jobs WHERE kind='capture') "
            "THEN 'acquisition' ELSE purpose END AS purpose,state,error_category,http_status,"
            "duration_ms,input_tokens,output_tokens,cache_read_tokens,cache_miss_tokens,"
            "reasoning_tokens "
            "FROM llm_requests WHERE julianday(started_at)>=julianday(?) "
            "AND julianday(started_at)<julianday(?)",
            (start.isoformat(), end.isoformat()),
        )
    ]
    legacy_rows = _legacy(conn)
    rows = []
    for row in modern + legacy_rows:
        try:
            when = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
            if when.tzinfo is None:
                continue
        except ValueError:
            continue
        if not start <= when < end:
            continue
        if (
            (provider and row["provider"] != provider)
            or (model and row["model"] != model)
            or (purpose and row["purpose"] != purpose)
        ):
            continue
        row["date"] = when.astimezone(zone).date().isoformat()
        row["time"] = when.astimezone(zone).isoformat(timespec="seconds")
        row["cost"] = _cost(row, price_map.get((row["provider"], row["model"])))
        rows.append(row)
    rows.sort(key=lambda r: (r["time"], r["request_id"]), reverse=True)
    daily = {}
    for row in rows:
        daily.setdefault(row["date"], []).append(row)
    trend = [
        {
            "date": (first + timedelta(days=n)).isoformat(),
            **_aggregate(daily.get((first + timedelta(days=n)).isoformat(), [])),
        }
        for n in range(days)
    ]
    groups = {}
    providers = {}
    for row in rows:
        groups.setdefault((row["provider"], row["model"]), []).append(row)
        providers.setdefault(row["provider"], []).append(row)
    model_rows = [{"provider": p, "model": m, **_aggregate(rs)} for (p, m), rs in groups.items()]
    provider_rows = [{"provider": p, **_aggregate(rs)} for p, rs in providers.items()]
    for group in (model_rows, provider_rows):
        group.sort(key=lambda r: (-r["requests"], r["provider"]))
    pages = max(1, math.ceil(len(rows) / 25))
    page = min(page, pages)
    logs = [
        {k: (format(v, "f") if isinstance(v, Decimal) else v) for k, v in r.items()}
        for r in rows[(page - 1) * 25 : page * 25]
    ]
    pairs = {
        (r["provider"], r["model"])
        for r in conn.execute("SELECT DISTINCT provider,model FROM llm_requests")
    } | {(p["provider"], p["model"]) for p in prices}
    if legacy_rows:
        pairs.add((UNKNOWN, UNKNOWN))
    return {
        "summary": _aggregate(rows),
        "trend": trend,
        "models": model_rows,
        "providers": provider_rows,
        "logs": logs,
        "page": page,
        "pages": pages,
        "log_rows": len(rows),
        "prices": prices,
        "pairs": [{"provider": p, "model": m} for p, m in sorted(pairs)],
        "days": days,
        "currency": currency,
        "timezone": timezone,
        "updated_at": now.astimezone(zone).isoformat(timespec="seconds"),
    }
