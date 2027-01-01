"""Mac/Linux native stdio latency on a deterministic offline catalog, without a model."""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from libgen import build_scale_library, scale_token

from siftark.desktop.sample import SAMPLE_MARKER


def measure(size: int, runtime: str, repeats: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="native-scale-") as tmp:
        root = Path(tmp)
        stats = build_scale_library(root, size)
        (root / SAMPLE_MARKER).write_text("offline-example-v1\n", encoding="utf-8")
        observed: dict = {"fixture": stats.as_dict(), "roundtrips": {}}
        command = [
            runtime,
            "-I",
            "-B",
            "-u",
            "-m",
            "siftark.desktop.bridge",
            "--sample",
            "--root",
            str(root),
        ]
        started = time.perf_counter()
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            assert proc.stdin and proc.stdout
            counter = 0

            def call(op: str, **args) -> dict:
                nonlocal counter
                counter += 1
                request = {"id": counter, "op": op, "args": args}
                proc.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
                proc.stdin.flush()
                reply = json.loads(proc.stdout.readline())
                assert reply["id"] == counter and "data" in reply, reply.get("error")
                return reply["data"]

            def timed(label: str, op: str, **args) -> dict:
                samples = []
                for _ in range(repeats):
                    start = time.perf_counter()
                    value = call(op, **args)
                    samples.append(round((time.perf_counter() - start) * 1000, 3))
                observed["roundtrips"][label] = {
                    "p50_ms": statistics.median(samples),
                    "max_ms": max(samples),
                    "samples_ms": samples,
                }
                return value

            try:
                nav = call("navigation")
                assert nav["total"] == size - stats.removed
                observed["launch_to_navigation_ms"] = round(
                    (time.perf_counter() - started) * 1000, 3
                )
                daily = call("today")
                observed["launch_to_first_page_ms"] = round(
                    (time.perf_counter() - started) * 1000, 3
                )
                observed["first_page"] = "today"
                assert daily["readable"] <= nav["total"] and daily["picks"]
                args = {"section": "all", "topic": None, "page": 1}
                first = call("shelf", **args)
                assert first["total"] == nav["total"]
                assert len(first["items"]) == min(40, nav["total"])
                timed("navigation", "navigation")
                timed("shelf", "shelf", **args)
                picks = timed("today", "today")
                assert 0 < len(picks["picks"]) <= 4 and picks["readable"] <= nav["total"]
                assert daily == picks
                if daily["eligible"] > 1:
                    swap = timed("swap", "today", offset=1)
                    assert swap["picks"][0] == picks["picks"][1]
                timed("short", "today", minutes=5)
                notes = timed("notebook", "notebook")
                assert notes["total"] == nav["notebook_count"]
                args = {"topic": None, "cursor": None}
                hits = timed("unique_token", "search", text=scale_token(7), **args)
                target = next(hit for hit in hits["items"] if hit["origin"] == "source")
                article = timed(
                    "anchor_in_long_article",
                    "article",
                    rid=target["id"],
                    capture=target["capture"],
                    doc=target["doc"],
                    cursor=None,
                )
                assert len(article["docs"]) <= 30 and article["focus"] == target["doc"]
                assert any(d["id"] == target["doc"] for d in article["docs"])
                assert article["total"] > 500
                common = timed("two_character_keyword", "search", text="索引", **args)
                assert common["items"]
                observed["matches"] = common["total"]
                timed("activity", "activity", page=1)
                timed("usage", "usage", days=30)
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise
            assert proc.returncode == 0
        return observed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[50, 500, 2000])
    parser.add_argument("--repeats", type=int, default=7)
    parser.add_argument("--runtime", default=sys.executable)
    args = parser.parse_args()
    for size in args.sizes:
        print(json.dumps(measure(size, args.runtime, args.repeats), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
