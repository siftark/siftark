"""Exercise the bundled, offline desktop service on a new private three-item library."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PAGES = {
    "camera": "相机备用锂电池放入充电座，使用 USB 线连接插头。绿灯常亮后拔下。",
    "tea": "炒茶时把鲜叶倒入大锅，以高温快速杀青，揉捻后摊开晾干。",
    "wood": "木匠会顺着木纹刨平橡木桌面，再涂上两层蜂蜡，最后用布擦亮。",
}
QUESTION = "怎样为摄影器材补足能量"


def exercise(runtime: Path, weights: Path, work: Path) -> None:
    root = work / "library"
    env = {
        **os.environ,
        "FASTEMBED_CACHE_PATH": str(weights.resolve(strict=True)),
        "HF_HUB_OFFLINE": "1",
        "CLIP_LIBRARY_ROOT": str(root),
    }
    seq = 0
    with subprocess.Popen(
        [runtime, "-I", "-B", "-u", "-m", "siftark.desktop.bridge", "--root", root],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        cwd=work,
    ) as child:
        assert child.stdin and child.stdout

        def call(op: str, **args):
            nonlocal seq
            seq += 1
            payload = {"id": seq, "op": op, "args": args}
            print(json.dumps(payload), file=child.stdin, flush=True)
            reply = json.loads(child.stdout.readline())
            assert reply["id"] == seq and "data" in reply, reply.get("error")
            return reply["data"]

        nav = call("navigation")
        assert nav["total"] == 0 and not nav["ai_ready"]
        start = time.monotonic()
        ids = {}
        for name, text in PAGES.items():
            file = work / f"{name}.md"
            file.write_text(text, encoding="utf-8")
            ids[name] = call(
                "capture",
                url=f"https://books.example/{name}",
                note="",
                intent="page",
                file=str(file),
            )["id"]
        db = sqlite3.connect((root / "catalog.sqlite").as_uri() + "?mode=ro", uri=True)
        try:
            while True:
                jobs = dict(
                    db.execute("SELECT state,count(*) FROM jobs WHERE kind='index' GROUP BY state")
                )
                if not jobs.keys() & {"queued", "processing"}:
                    break
                if time.monotonic() - start > 120:
                    raise TimeoutError(jobs)
                time.sleep(0.1)
            print(json.dumps({"jobs": jobs, "index_ms": round(1000 * (time.monotonic() - start))}))
            assert jobs == {"completed": len(PAGES)}
            assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
        finally:
            db.close()
        for semantic in (False, True, True):
            start = time.monotonic()
            result = call("search", text=QUESTION, topic=None, cursor=None, semantic=semantic)
            elapsed = round(1000 * (time.monotonic() - start), 2)
            hits = result["items"]
            top = next((k for k, rid in ids.items() if hits and hits[0]["id"] == rid), None)
            print(
                json.dumps(
                    {
                        "semantic": semantic,
                        "mode": result["mode"],
                        "top": top,
                        "hits": len(hits),
                        "ms": elapsed,
                    }
                )
            )
            if not semantic:
                assert len(hits) == 0
                continue
            assert result["mode"].startswith("hybrid_semantic") and top == "camera"
            hit = hits[0]
            article = call(
                "article", rid=hit["id"], capture=hit["capture"], doc=hit["doc"], cursor=None
            )
            assert article["focus"] == hit["doc"]
            assert any(
                b["id"] == hit["doc"] and PAGES["camera"] in b["text"] for b in article["docs"]
            )
        child.stdin.close()
        assert child.wait(timeout=20) == 0
        print(json.dumps({"followed_to_source": True, "llm_requests": 0, "exit": 0}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path)
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    if args.app:
        resources = args.app.resolve(strict=True) / "Contents" / "Resources"
        runtime, cache = resources / "runtime/bin/python3", resources / "embeddings"
    elif args.cache:
        runtime, cache = Path(sys.executable), args.cache
    else:
        parser.error("请传入 --app 完整应用路径或 --cache 离线模型目录。")
    with tempfile.TemporaryDirectory(prefix="clip-native-search-") as tmp:
        exercise(runtime, cache, Path(tmp))
