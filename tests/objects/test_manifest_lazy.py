"""Verify Draft202012Validator in manifest.py is lazily compiled on first validation."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from siftark.objects.manifest import ManifestInvalid, validate_manifest


def test_manifest_validator_is_lazy_on_fresh_import() -> None:
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = f"{src_root}:{env.get('PYTHONPATH', '')}".rstrip(":")
    code = (
        "import siftark.objects.manifest as m; "
        "assert m._VALIDATOR is None, 'validator compiled eagerly at import'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


def test_manifest_lazy_validator_validates_correctly() -> None:
    with pytest.raises(ManifestInvalid):
        validate_manifest({"schema_version": 1})
