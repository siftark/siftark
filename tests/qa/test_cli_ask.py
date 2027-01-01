"""P3-5 CLI 层 ask 冒烟（clipctl ask）：输出契约 + 退出码。

离线注入：monkeypatch ``siftark.cli.app.ASK_LLM``（Fake LLM，
同 TRANSPORT/EMBEDDER 注入模式）；未注入零命中/显式 fake 均零网络。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from qa_support import FakeLlm, seed_root_docs

from siftark.cli.app import main

DOC_TEXT = "CLI 问答冒烟正文：苔原狐猴观察记录与习性笔记。"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "cliroot"
    seed_root_docs(root, [DOC_TEXT], title="CLI 问答冒烟文章")
    return root


def test_cli_ask_smoke(root: Path, monkeypatch, capsys) -> None:
    """正常路径：answer + 证据列表（[N] 定位元数据 + span 摘要前 100 字）。"""
    monkeypatch.setattr(
        "siftark.cli.app.ASK_LLM", FakeLlm("狐猴记录在观察笔记里 [来源1]。")
    )
    rc = main(["ask", "苔原狐猴", "--root", str(root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "问题: 苔原狐猴" in out
    assert "狐猴记录在观察笔记里 [来源1]。" in out
    assert "[1] CLI 问答冒烟文章" in out
    assert "平台=web" in out and "段落 1" in out and "doc_id=" in out
    assert DOC_TEXT[:100] in out  # span 摘要（≤100 字）
    assert "下一步:" in out


def test_cli_ask_zero_hit_exits_nonzero(root: Path, monkeypatch, capsys) -> None:
    """零命中：退出码 1（需用户动作，非静默成功）+ 不联网文案。"""
    monkeypatch.setattr("siftark.cli.app.ASK_LLM", FakeLlm("不该被调用"))
    rc = main(["ask", "紫麒麟凤凰不存在词", "--root", str(root)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "本地库无命中" in out
    assert "不联网补答" in out


def test_cli_ask_voided_answer_exits_nonzero(root: Path, monkeypatch, capsys) -> None:
    """引用越界作废：退出码 1 + 如实报类别 + 证据列表仍打印。"""
    monkeypatch.setattr("siftark.cli.app.ASK_LLM", FakeLlm("越界 [来源9]。"))
    rc = main(["ask", "苔原狐猴", "--root", str(root)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "citation_out_of_range" in out
    assert "[1] CLI 问答冒烟文章" in out  # 证据包保留


def test_cli_ask_empty_question(root: Path, capsys) -> None:
    """空问题：统一脱敏错误输出到 stderr（ValueError 在 _HANDLED_ERRORS 内）。"""
    rc = main(["ask", "   ", "--root", str(root)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "错误：" in captured.err
    assert "不能为空" in captured.err
