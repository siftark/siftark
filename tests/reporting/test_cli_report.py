"""CLI 接线冒烟（P1-T11）：report 默认生成 HTML，--text 保留文本版。

monkeypatch CLIP_LIBRARY_ROOT 指到 tmp 假库根（零真实库根；不传 --root，
覆盖默认根解析路径）。空库即可冒烟——报告页只读 catalog，无需抓取。
"""

from __future__ import annotations

from pathlib import Path

from siftark.cli import main
from siftark.reporting import STATUS_FILENAME
from siftark.service import CLIP_LIBRARY_ROOT_ENV


def test_cli_report_default_generates_html(root: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(CLIP_LIBRARY_ROOT_ENV, str(root))
    assert main(["report"]) == 0
    out = capsys.readouterr().out
    page = root / "exports" / STATUS_FILENAME
    assert str(page) in out
    content = page.read_text(encoding="utf-8")
    assert "共 0 条任务" in content
    assert "无任务" in content
    assert "重试为人工执行" in content
    assert "<script" not in content  # 无 JS 原则


def test_cli_report_text_flag_outputs_text_version(root: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(CLIP_LIBRARY_ROOT_ENV, str(root))
    # 先跑一次默认版：顺带幂等 init 假库根（catalog 存在 → 文本版走正常统计路径）
    main(["report"])
    capsys.readouterr()
    assert main(["report", "--text"]) == 0
    out = capsys.readouterr().out
    assert "共 0 条" in out
    assert "无任务" in out
