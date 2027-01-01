"""Regression tests for AI-BUG-12, AI-BUG-23, and PROD-BUG-03."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from siftark.catalog import init_db
from siftark.usage.report import default_timezone, rate, report

NOW = datetime(2026, 10, 9, 7, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "catalog.sqlite")
    yield c
    c.close()


def test_rate_normalizes_negative_zero_and_trailing_zeros():
    assert rate("-0") == "0"
    assert rate("-0.000") == "0"
    assert rate("1.0000000000000") == "1"
    with pytest.raises(ValueError):
        rate("0.0000000000001")


def test_malformed_price_row_does_not_crash_report(conn):
    conn.execute(
        "INSERT INTO llm_requests(request_id,started_at,provider,model,purpose,state,"
        "input_tokens,output_tokens,cache_read_tokens,cache_miss_tokens) "
        "VALUES('r1','2026-10-09T00:00:00Z','api.deepseek.com','deepseek-flash','chat','success',"
        "100,20,0,100)"
    )
    conn.execute(
        "INSERT INTO llm_prices VALUES('api.deepseek.com','deepseek-flash','USD',"
        "'not-a-num','2','0.1','2026-10-09T00:00:00Z')"
    )
    conn.commit()
    view = report(conn, now=NOW)
    assert view["summary"]["requests"] == 1
    assert view["summary"]["cost"] is None


def test_default_timezone_is_valid_iana():
    tz = default_timezone()
    assert ZoneInfo(tz) is not None
