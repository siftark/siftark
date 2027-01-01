"""R06: local LLM request metadata and manual prices; no old-table rewrites."""

import sqlite3


def apply_v7(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE llm_requests (
        request_id TEXT PRIMARY KEY,
        started_at TEXT NOT NULL, finished_at TEXT,
        provider TEXT NOT NULL, model TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK(purpose IN ('chat','summary','qa')),
        state TEXT NOT NULL CHECK(state IN ('pending','success','partial','failed')),
        error_category TEXT, http_status INTEGER, duration_ms INTEGER,
        input_tokens INTEGER CHECK(input_tokens >= 0),
        output_tokens INTEGER CHECK(output_tokens >= 0),
        cache_read_tokens INTEGER CHECK(cache_read_tokens >= 0),
        cache_miss_tokens INTEGER CHECK(cache_miss_tokens >= 0),
        reasoning_tokens INTEGER CHECK(reasoning_tokens >= 0),
        run_id TEXT, job_id TEXT,
        CHECK(run_id IS NULL OR job_id IS NULL)
    )""")
    conn.execute("CREATE INDEX idx_llm_requests_time ON llm_requests(started_at)")
    conn.execute("CREATE INDEX idx_llm_requests_run ON llm_requests(run_id)")
    conn.execute("CREATE INDEX idx_llm_requests_job ON llm_requests(job_id)")
    conn.execute("""CREATE TABLE llm_prices (
        provider TEXT NOT NULL, model TEXT NOT NULL,
        currency TEXT NOT NULL CHECK(currency IN ('USD','CNY')),
        input_per_million TEXT, output_per_million TEXT, cache_per_million TEXT,
        updated_at TEXT NOT NULL, PRIMARY KEY(provider,model,currency)
    )""")
