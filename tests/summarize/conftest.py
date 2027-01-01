"""tests/summarize 公共夹具：全离线 + tmp 库根 + 假 secrets 根。"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def secrets_dir(tmp_path: Path) -> Path:
    root = tmp_path / "secrets"
    root.mkdir()
    return root


@pytest.fixture
def key_file(secrets_dir: Path) -> Path:
    from smlib import TEST_KEY

    path = secrets_dir / "omlx_api_key"
    path.write_text(f"{TEST_KEY}\n", encoding="utf-8")
    return path
