"""Measure a fresh desktop service opening a new sample and reopening it.

Run with one or more built applications. Only synthetic libraries are used.
Numbers include Python startup, rendering data for navigation and the first
page (shelf before 0.3, Today from 0.3), and IPC. They exclude the GPU,
Launch Services and window creation.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import statistics
import subprocess
import tempfile
import time
from pathlib import Path


def open_page(runtime: Path, root: Path, page: str) -> float:
    started = time.perf_counter()
    command = [
        str(runtime),
        "-I",
        "-B",
        "-u",
        "-m",
        "siftark.desktop.bridge",
        "--sample",
        "--root",
        str(root),
    ]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            for request_id, (op, args) in enumerate(
                [
                    ("navigation", {}),
                    (page, {} if page == "today" else {"section": "all", "topic": None, "page": 1}),
                ],
                1,
            ):
                query = {"id": request_id, "op": op, "args": args}
                child.stdin.write(json.dumps(query).encode() + b"\n")
            child.stdin.flush()
            replies = [json.loads(child.stdout.readline()) for _ in range(2)]
            elapsed = (time.perf_counter() - started) * 1000
            assert [reply["id"] for reply in replies] == [1, 2]
            assert len(replies[0]["data"]["chats"]) == 3
            if page == "today":
                assert replies[1]["data"]["readable"] == 8 and replies[1]["data"]["picks"]
            else:
                assert len(replies[1]["data"]["items"]) == 8
            child.stdin.close()
            assert child.wait(timeout=20) == 0
        finally:
            if child.poll() is None:
                child.terminate()
    return round(elapsed, 3)


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("apps", type=Path, nargs="+")
    args.add_argument("--repeats", type=int, default=5)
    options = args.parse_args()
    apps = options.apps
    if options.repeats < 1:
        args.error("at least one run is needed")
    pages = {}
    for app in apps:
        with (app / "Contents/Info.plist").open("rb") as file:
            version = plistlib.load(file)["CFBundleShortVersionString"]
        pages[app] = "today" if tuple(map(int, version.split(".")[:2])) >= (0, 3) else "shelf"
    timings = {app: {"new": [], "reopen": []} for app in apps}
    for trial in range(options.repeats):
        for app in apps if trial % 2 == 0 else reversed(apps):
            runtime = app / "Contents/Resources/runtime/bin/python3"
            with tempfile.TemporaryDirectory(prefix="clip-native-boot-") as base:
                library = Path(base) / "sample"
                for phase in ("new", "reopen"):
                    timings[app][phase].append(open_page(runtime, library, pages[app]))
    for app in apps:
        summary = {
            "app": app.name,
            "location": app.parent.name,
            "first_page": pages[app],
            "samples_ms": timings[app],
            "median_ms": {k: statistics.median(v) for k, v in timings[app].items()},
        }
        print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
