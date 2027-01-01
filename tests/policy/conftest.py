"""tests/policy 共用夹具：把 policy dict 写进临时目录（全离线）。"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from siftark.policy.default import DEFAULT_POLICY_DICT


@pytest.fixture
def write_policy(tmp_path: Path) -> Callable[..., Path]:
    """返回写入函数：默认写 DEFAULT_POLICY_DICT，可用 data/overrides 改写。"""

    def _write(
        data: dict[str, Any] | None = None,
        name: str = "policy.json",
        **overrides: Any,
    ) -> Path:
        doc = copy.deepcopy(DEFAULT_POLICY_DICT) if data is None else copy.deepcopy(data)
        doc.update(overrides)
        path = tmp_path / name
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    return _write
