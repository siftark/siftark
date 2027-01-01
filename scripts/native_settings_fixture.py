"""Create an empty, offline settings fixture. Only a new temporary path is accepted."""

from __future__ import annotations

import argparse
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from siftark.application.settings import edit_policy
from siftark.service import ClipService, LibraryConfig
from siftark.usage.report import save_price


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve()
    if not any(
        root.is_relative_to(base.resolve()) for base in (Path("/tmp"), Path(tempfile.gettempdir()))
    ):
        parser.error("Only an empty location below the system temporary directory is supported.")
    root.mkdir(mode=0o700)
    service = ClipService(LibraryConfig(root))
    with edit_policy(service) as policy:
        policy["llm"] = {
            "provider": "deepseek",
            "base_url": "https://model.example/v1",
            "model": "deepseek-flash",
            "key_ref": str(root / "missing-test-reference"),
        }
        assert not any(policy["permissions_default"].values())
    with service.catalog_connection() as db, db:
        now = datetime.now(UTC) - timedelta(hours=12)
        for day in range(30):
            for n in range((day * 7 + day // 4 + 3) % 12):
                db.execute(
                    "INSERT INTO llm_requests(request_id,started_at,provider,model,purpose,state,"
                    "input_tokens,output_tokens,cache_read_tokens,cache_miss_tokens) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        f"sample-{day}-{n}",
                        (now - timedelta(days=day)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "model.example",
                        "deepseek-flash",
                        "chat",
                        "success" if n != 10 else "failed",
                        150,
                        65,
                        day * 5,
                        150 - day * 5,
                    ),
                )
        save_price(
            db,
            provider="model.example",
            model="deepseek-flash",
            currency="USD",
            input_per_million="1",
            output_per_million="2",
            cache_per_million="0.1",
        )
    (root / ".native-settings-fixture").write_text("synthetic\n", encoding="utf-8")


if __name__ == "__main__":
    main()
