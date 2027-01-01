"""Independent accounting expectations: dates, partial data, dedupe and money."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from siftark.agent import store
from siftark.catalog import init_db
from siftark.usage.report import rate, report, save_price

NOW = datetime(2026, 10, 9, 7, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def add(
    c,
    id,
    *,
    when="2026-10-09T00:00:00Z",
    inp=100,
    out=20,
    hit=80,
    provider="api.deepseek.com",
    model="deepseek-flash",
    purpose="chat",
    state="success",
    run=None,
    job=None,
):
    c.execute(
        "INSERT INTO llm_requests(request_id,started_at,provider,model,purpose,state,"
        "input_tokens,output_tokens,cache_read_tokens,cache_miss_tokens,run_id,job_id) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            id,
            when,
            provider,
            model,
            purpose,
            state,
            inp,
            out,
            hit,
            inp - hit if inp is not None and hit is not None else None,
            run,
            job,
        ),
    )
    c.commit()


def price(c, *, currency="USD", inp="1", out="2", cache="0.1"):
    save_price(
        c,
        provider="api.deepseek.com",
        model="deepseek-flash",
        currency=currency,
        input_per_million=inp,
        output_per_million=out,
        cache_per_million=cache,
    )


def legacy(c, calls=10, when="2026-10-08T00:00:00Z"):
    row, _ = store.enqueue(
        c,
        question="PRIVATE-QUESTION",
        scope={},
        scope_label="private",
        web_research=False,
        request_id="request",
        owner="fake",
    )
    c.execute(
        "UPDATE agent_runs SET model_calls=?,created_at=?,state='completed' WHERE run_id=?",
        (calls, when, row["run_id"]),
    )
    c.commit()
    return row["run_id"]


def test_legacy_119_calls_are_not_119_fake_successes_or_tokens(conn):
    legacy(conn, 110)
    conn.execute(
        "INSERT INTO jobs(job_id,kind,state,permissions,cost_calls,created_at) "
        "VALUES('summary','summarize','completed','{}',9,'2026-10-09T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO jobs(job_id,kind,state,permissions,cost_calls,created_at) "
        "VALUES('media','asr','completed','{}',999,'2026-10-09T00:00:00Z')"
    )
    conn.commit()
    before = conn.total_changes
    view = report(conn, now=NOW)
    assert view["summary"]["requests"] == view["summary"]["legacy_requests"] == 119
    assert view["summary"]["tokens"] is view["summary"]["cost"] is None
    assert view["summary"]["success_rate"] is view["summary"]["cache_rate"] is None
    assert view["log_rows"] == 2 and conn.total_changes == before
    assert "PRIVATE-QUESTION" not in str(view) and "private" not in str(view)


def test_linked_entries_subtract_before_filters_even_across_date_boundaries(conn):
    run = legacy(conn, 4, "2026-09-01T00:00:00Z")
    add(conn, "a", run=run)
    add(conn, "b", run=run, when="2026-09-02T00:00:00Z")
    conn.execute(
        "INSERT INTO jobs(job_id,kind,state,permissions,cost_calls,created_at) "
        "VALUES('j','summarize','completed','{}',3,'2026-10-08T00:00:00Z')"
    )
    conn.commit()
    add(conn, "c", job="j", purpose="summary")
    view = report(conn, days=90, now=NOW)
    assert view["summary"]["requests"] == 7  # 4 + 3, never 10
    assert view["summary"]["legacy_requests"] == 4
    short = report(conn, days=7, now=NOW)
    assert short["summary"]["requests"] == 4  # a + c + two legacy summary calls
    modern = report(conn, days=90, provider="api.deepseek.com", now=NOW)
    assert modern["summary"]["requests"] == 3 and modern["summary"]["legacy_requests"] == 0
    old = report(conn, days=90, provider="unknown", now=NOW)
    assert old["summary"]["requests"] == 4


def test_local_day_boundaries_not_utc_day(conn, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    add(conn, "last-before", when="2026-10-08T15:59:59Z")
    add(conn, "first-after", when="2026-10-08T16:00:00+00:00")
    add(conn, "outside", when="2026-10-02T15:59:59Z")
    add(conn, "tomorrow", when="2026-10-09T16:00:00Z")
    view = report(conn, days=7, now=NOW)
    assert [r["requests"] for r in view["trend"]][-2:] == [1, 1]
    assert view["summary"]["requests"] == 2
    utc = report(conn, days=7, now=NOW, timezone="UTC")
    assert utc["summary"]["requests"] == 3
    assert utc["trend"][-2]["requests"] == 2


def test_dst_day_boundaries(conn):
    now = datetime(2026, 11, 1, 16, tzinfo=UTC)
    add(conn, "start", when="2026-11-01T04:00:00Z")
    add(conn, "last", when="2026-11-02T04:59:59Z")
    add(conn, "next", when="2026-11-02T05:00:00Z")
    view = report(conn, days=7, now=now, timezone="America/New_York")
    assert view["trend"][-1]["requests"] == 2


def test_real_zero_missing_partial_and_success_denominator(conn):
    add(conn, "zero", inp=0, out=0, hit=0)
    add(conn, "missing", inp=None, out=None, hit=None, state="failed")
    add(conn, "pending", inp=None, out=None, hit=None, state="pending")
    add(conn, "partial", inp=120, out=30, hit=100, state="partial")
    legacy(conn, 2)
    view = report(conn, now=NOW)["summary"]
    assert view["requests"] == 6 and view["tokens"] == 150 and view["token_requests"] == 2
    assert view["cost"] == "0" and view["cost_requests"] == 1
    assert view["success_rate"] == 2 / 3  # partial 2xx is an interface success
    assert view["cache_rate"] == 100 / 120


def test_cost_decimal_cache_discount_reasoning_and_currencies(conn):
    add(conn, "a")
    conn.execute("UPDATE llm_requests SET reasoning_tokens=10")
    conn.commit()
    price(conn)
    price(conn, currency="CNY", inp="7", out="14", cache="0.7")
    usd = report(conn, now=NOW)["summary"]
    assert Decimal(usd["cost"]) == Decimal("0.000068")  # 20*1 + 80*.1 + 20*2
    assert usd["tokens"] == 120  # reasoning is part of output, not another 10
    cny = report(conn, now=NOW, currency="CNY")["summary"]
    assert Decimal(cny["cost"]) == Decimal("0.000476")
    price(conn, inp="2")
    assert Decimal(report(conn, now=NOW)["summary"]["cost"]) == Decimal("0.000088")
    assert conn.execute("SELECT input_tokens FROM llm_requests").fetchone()[0] == 100


def test_unknown_cache_cannot_claim_discount_but_explicit_flat_price_works(conn):
    add(conn, "a", hit=None)
    price(conn)
    assert report(conn, now=NOW)["summary"]["cost"] is None
    price(conn, cache=None)
    assert Decimal(report(conn, now=NOW)["summary"]["cost"]) == Decimal("0.00014")
    price(conn, inp=None)
    assert report(conn, now=NOW)["summary"]["cost"] is None


def test_only_needed_rates_required_and_explicit_free_rate_valid(conn):
    add(conn, "a", inp=100, out=0, hit=100)
    price(conn, inp=None, out=None, cache="0")
    assert Decimal(report(conn, now=NOW)["summary"]["cost"]) == 0


def test_grouping_pagination_and_unrecorded_distinction(conn):
    for i in range(53):
        add(
            conn,
            str(i),
            model="flash-a" if i < 30 else "flash-b",
            purpose="summary" if i % 2 else "chat",
        )
    view = report(conn, now=NOW, page=2)
    assert len(view["logs"]) == 25 and view["pages"] == 3 and view["log_rows"] == 53
    assert [r["requests"] for r in view["models"]] == [30, 23]
    assert report(conn, now=NOW, page=99)["page"] == 3
    assert report(conn, now=NOW, model="flash-a", purpose="summary")["summary"]["requests"] == 15
    empty = report(conn, now=NOW, model="nonexistent")
    assert empty["summary"]["requests"] == 0 and empty["summary"]["tokens"] is None


@pytest.mark.parametrize(
    "value", ["-1", "NaN", "Infinity", "1e999", "1000001", True, 1, "0.0000000000001", "bad"]
)
def test_invalid_price_does_not_write(conn, value):
    with pytest.raises(ValueError):
        price(conn, inp=value)
    assert not conn.execute("SELECT * FROM llm_prices").fetchall()


def test_exact_decimal_price_validation():
    assert rate("0") == "0" and rate("0.0028") == "0.0028"
    assert rate("") is None and rate(None) is None


@pytest.mark.parametrize(
    "filters",
    [
        {"days": 0},
        {"days": 9999},
        {"currency": "EUR"},
        {"timezone": "../private"},
        {"purpose": "asr"},
        {"page": 0},
        {"model": "x" * 257},
    ],
)
def test_invalid_filters_rejected(conn, filters):
    with pytest.raises(ValueError):
        report(conn, now=NOW, **filters)
