"""A local snapshot is the only live check. Browser simulations require isolation."""

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from siftark.policy import network
from siftark.service import ClipService, default_config
from siftark.service.browser_clips import Clip, save_clip

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/clipper"


def test_inbox_status_is_read_only_and_aggregate(tmp_path, monkeypatch):
    root = tmp_path / "library #1"
    cfg = default_config(root)

    def check():
        return subprocess.run(
            [sys.executable, "-IB", SCRIPTS / "inbox_status.py"],
            env={**os.environ, "CLIP_LIBRARY_ROOT": str(root)},
            capture_output=True,
            text=True,
        )

    assert check().returncode != 0
    assert not root.exists()
    ClipService(cfg)
    monkeypatch.setattr(network, "_default_resolver", lambda _: ["93.184.216.34"])
    url = "https://x.com/hiddenowner/status/812"
    save_clip(
        cfg,
        Clip(v=1, op="save", mode="bookmark", url=url),
        transport=httpx.MockTransport(lambda _: httpx.Response(403)),
    )
    save_clip(cfg, Clip(v=1, op="save", mode="page", url=url, text="私人测试正文"))
    save_clip(
        cfg,
        Clip(v=1, op="save", mode="page", url="https://x.com/guest/status/9", text="其他"),
    )
    before = cfg.catalog_path.read_bytes()
    result = check()
    result.check_returncode()
    data = json.loads(result.stdout)
    assert data.pop("latest_local_change")
    assert data == {"bookmarks": 1, "with_source_text": 1, "waiting": 0}
    assert cfg.catalog_path.read_bytes() == before
    assert not result.stderr


@pytest.mark.parametrize("mode", ["-IB", "-IBO"])
def test_browser_refuses_host_before_driver_import(tmp_path, mode):
    # No site-packages or display. A regression cannot reach any real driver.
    result = subprocess.run(
        [sys.executable, mode, "-S", SCRIPTS / "chromium_flow.py"],
        env={"HOME": str(tmp_path), "PATH": "", "DISPLAY": "forbidden"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "run-browser.sh" in result.stderr
    assert not list(tmp_path.iterdir())
