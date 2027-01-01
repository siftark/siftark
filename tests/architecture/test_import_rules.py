"""Exercise static architecture gates on small packages with real Python import forms."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.architecture import boundary_errors, cyclic_components, inspect_imports


def _package(root, sources):
    for name, source in sources.items():
        path = root / "siftark" / f"{name}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def test_named_facades_do_not_hide_boundary_violations(tmp_path):
    _package(
        tmp_path,
        {
            "__init__": "",
            "adapters/__init__": "",
            "adapters/web/__init__": "from .public import run as capture",
            "adapters/web/public/__init__": "from ..pipeline import execute as run",
            "adapters/web/pipeline": "def execute(): pass",
            "adapters/douyin/__init__": "",
            "adapters/douyin/pipeline": "from ..web import capture as fetch",
            "webui/__init__": "from .app import build_app",
            "webui/app": "def build_app(): pass",
            "webui/feature": "from . import build_app",
        },
    )
    graph, targets = inspect_imports(tmp_path)
    errors = list(boundary_errors(targets))
    assert len(errors) == 2
    assert any(
        "adapters.douyin.pipeline -> siftark.adapters.web.pipeline" in e for e in errors
    )
    assert any("webui.feature -> siftark.webui.app" in e for e in errors)
    assert graph["siftark.webui.feature"] == {"siftark.webui"}
    assert graph["siftark.adapters.douyin.pipeline"] == {"siftark.adapters.web"}
    assert not cyclic_components(graph)


def test_type_guards_keep_only_the_runtime_branch_and_include_lazy_imports(tmp_path):
    _package(
        tmp_path,
        {
            "__init__": "",
            "webui/__init__": "",
            "webui/app": "",
            "domain": """
import typing as t
from typing import TYPE_CHECKING as TC
if TC:
    from .webui import app
else:
    from . import available
if not t.TYPE_CHECKING:
    from . import runtime
else:
    from . import type_only
def lazy():
    from . import later
""",
            "available": "",
            "runtime": "",
            "type_only": "",
            "later": "",
        },
    )
    graph, targets = inspect_imports(tmp_path)
    assert graph["siftark.domain"] == {
        "siftark.available",
        "siftark.runtime",
        "siftark.later",
    }
    assert not list(boundary_errors(targets))
    all_imports, _ = inspect_imports(tmp_path, include_type_only=True)
    assert all_imports["siftark.domain"] == graph["siftark.domain"] | {
        "siftark.webui.app",
        "siftark.type_only",
    }


def test_gate_requires_a_populated_source_root(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts/architecture.py"
    result = subprocess.run(
        [sys.executable, str(script), "--check", "--root", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "no siftark Python modules" in result.stderr


def test_native_and_shared_application_cannot_depend_on_web_features(tmp_path):
    _package(
        tmp_path,
        {
            "__init__": "",
            "webui/__init__": "",
            "webui/feature": "def run(): pass",
            "desktop/__init__": "",
            "desktop/bridge": "from ..webui.feature import run",
            "application/__init__": "",
            "application/reader": "from ..webui.feature import run",
        },
    )
    _, targets = inspect_imports(tmp_path)
    errors = list(boundary_errors(targets))
    assert len(errors) == 2
    assert any("desktop.bridge" in e and "siftark.application" in e for e in errors)
    assert any("application.reader" in e and "core code" in e for e in errors)


def test_html_pages_take_data_without_importing_http_handlers(tmp_path):
    _package(
        tmp_path,
        {
            "__init__": "",
            "webui/routes/reader": "def mount(): pass",
            "webui/pages/article": "from ..routes.reader import mount",
        },
    )
    _, targets = inspect_imports(tmp_path)
    errors = list(boundary_errors(targets))
    assert len(errors) == 1
    assert "pass data into pages" in errors[0]
