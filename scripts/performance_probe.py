"""Read-only localhost latency/RSS and protected-library snapshots.

Stores timing, IDs and digests, never source bodies or credentials. Run against
the same port/queries before and after optimization; RSS is not private memory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import statistics
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from urllib.request import urlopen
from zoneinfo import ZoneInfo

TABLES = (
    "resources", "captures", "documents", "artifacts", "jobs", "user_notes", "topics",
    "topic_members", "agent_sessions", "agent_runs", "agent_messages", "llm_requests", "llm_prices",
)


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def library_snapshot(root: Path) -> dict:
    conn = sqlite3.connect((root / "catalog.sqlite").as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN")
    tables = {}
    for table in TABLES:
        rows = [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
        serialized = [
            json.dumps(row, ensure_ascii=False, default=lambda b: b.hex()) for row in rows
        ]
        digest = hashlib.sha256("\n".join(sorted(serialized)).encode()).hexdigest()
        tables[table] = {"rows": len(rows), "sha256": digest}
    assets = {}
    for row in conn.execute(
        "SELECT a.artifact_id,c.resource_id,a.path FROM artifacts a "
        "JOIN captures c ON c.capture_id=a.capture_id"
    ):
        raw = Path(row["path"])
        candidates = (
            [raw] if raw.is_absolute() else
            [root / raw, root / "objects" / row["resource_id"] / raw]
        )
        path = next((p.resolve() for p in candidates if p.is_file()), None)
        if path is None or not path.is_relative_to(root):
            raise ValueError("registered_asset_unavailable_or_external")
        assets[row["artifact_id"]] = {"bytes": path.stat().st_size, "sha256": file_digest(path)}
    result = {
        "schema": conn.execute("PRAGMA user_version").fetchone()[0],
        "tables": tables, "assets": assets,
        "fk_violations": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
        "policy_sha256": file_digest(root / "policy" / "policy.json"),
    }
    conn.close()
    return result


def process_snapshot(pid: int) -> list[dict]:
    text = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,rss=,%cpu=,time=,comm="], text=True,
    )
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6:
            rows.append({"pid": int(parts[0]), "ppid": int(parts[1]), "rss_kib": int(parts[2]),
                         "cpu_percent": float(parts[3]), "cpu_time": parts[4],
                         "executable": parts[5]})
    ids = {pid}
    while True:
        children = {r["pid"] for r in rows if r["ppid"] in ids}
        if children <= ids:
            break
        ids.update(children)
    return [r for r in rows if r["pid"] in ids]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8757)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    result = {"time": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
              "port": args.port, "process_before": process_snapshot(args.pid)}
    if args.root:
        result["library_before"] = library_snapshot(args.root.resolve())
    observations = []
    samples = []
    stopped = threading.Event()

    def sample():
        while not stopped.wait(0.25):
            samples.append({"elapsed_s": round(time.perf_counter() - sampling_start, 3),
                            "processes": process_snapshot(args.pid)})

    sampling_start = time.perf_counter()
    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    for path in ["/", "/resources", "/settings/usage", "/api/activity",
                 "/api/search?q=" + quote("设计"),
                 "/api/search?q=" + quote("怎样设计出更好用的界面")]:
        timings, fingerprint = [], None
        for _ in range(3):
            start = time.perf_counter()
            with urlopen(f"http://127.0.0.1:{args.port}" + path, timeout=150) as response:
                data = response.read()
                status = response.status
            timings.append(round((time.perf_counter() - start) * 1000, 3))
            if path.startswith("/api/search"):
                body = json.loads(data)
                fingerprint = {"mode": body.get("mode"), "total": body.get("total"),
                               "doc_ids": [h.get("doc_id") for h in body.get("hits", [])]}
        observations.append({"path": path, "status": status, "response_bytes": len(data),
                             "durations_ms": timings, "median_ms": statistics.median(timings),
                             "result": fingerprint})
    stopped.set()
    sampler.join(timeout=3)
    result["http"] = observations
    result["process_samples"] = samples
    result["process_after"] = process_snapshot(args.pid)
    if args.root:
        result["library_after"] = library_snapshot(args.root.resolve())
        result["protected_unchanged"] = result["library_before"] == result["library_after"]
    with args.out.open("x") as output:
        output.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"out": str(args.out), "rss_kib": result["process_after"],
                      "latencies_ms": [o["median_ms"] for o in observations],
                      "protected_unchanged": result.get("protected_unchanged")},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
