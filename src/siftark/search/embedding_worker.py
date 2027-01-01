"""Private stdio-only local embedding worker; EOF exits with its parent."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading

from siftark.search.embedding_process import (
    MAX_EMBED_BATCH_SIZE,
    MAX_EMBED_PAD_BUDGET,
    file_stamp,
)
from siftark.search.embeddings import MAX_TEXT_CHARS, FastembedProvider

MAX_REQUEST_BYTES = 512 * 1024


def watch_parent(parent_pid: int) -> threading.Event:
    """Reap an orphan even while native loading/inference cannot read pipe EOF."""
    stopped = threading.Event()

    def watch():
        while not stopped.is_set():
            if os.getppid() != parent_pid:
                # Only in the private worker: no catalog or source writes to
                # flush. Native work must not keep GBs after the app crashes.
                os._exit(1)
            stopped.wait(1.0)

    threading.Thread(target=watch, name="embedding-parent-watch", daemon=True).start()
    return stopped


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--cache-dir", required=True)
    parser.add_argument("--threads", required=True, type=int)
    parser.add_argument("--parent-pid", type=int, default=None)
    args = parser.parse_args()
    watch_parent(args.parent_pid if args.parent_pid is not None else os.getppid())
    provider = FastembedProvider(
        model=args.model, cache_dir=args.cache_dir, isolated=False, threads=args.threads,
    )
    revision = None
    for line in iter(lambda: sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1), b""):
        if len(line) > MAX_REQUEST_BYTES or not line.endswith(b"\n"):
            break
        request = None
        try:
            request = json.loads(line)
            # Native libraries may print status; nothing except RPC goes to stdout.
            with contextlib.redirect_stdout(sys.stderr):
                if request["op"] == "embed":
                    texts = request["texts"]
                    if (
                        not isinstance(texts, list)
                        or not 1 <= len(texts) <= MAX_EMBED_BATCH_SIZE
                        or any(not isinstance(t, str) or len(t) > MAX_TEXT_CHARS for t in texts)
                        or (
                            len(texts) > 1
                            and len(texts) * max(len(t) for t in texts) > MAX_EMBED_PAD_BUDGET
                        )
                    ):
                        raise ValueError("invalid_input")
                    if revision is None:
                        revision = provider.local_revision()
                    if request.get("revision") is not None and request["revision"] != revision:
                        raise ValueError("weights_changed")
                    if any(file_stamp(path) != stamp for path, stamp in revision["files"].items()):
                        raise ValueError("weights_changed")
                    data = {"vectors": provider.embed_texts(texts), "revision": revision}
                elif request["op"] == "weights":
                    data = {"weights": provider.weights_digest()}
                elif request["op"] == "caps":
                    data = {"dim": provider.caps().dim}
                else:
                    raise ValueError("invalid_operation")
            reply = {"id": request["id"], "ok": True,
                     "loaded": provider.model_loaded, **data}
        except Exception:
            reply = {"id": request.get("id") if isinstance(request, dict) else None, "ok": False}
        sys.stdout.write(json.dumps(reply, allow_nan=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
