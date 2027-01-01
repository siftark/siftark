"""clipctl CLI 冒烟测试：init / capture / status / approve / search / read / report / snapshot。

直接调 ``main(argv)``（优先于 subprocess）；capture 用 monkeypatch
``siftark.cli.app.TRANSPORT`` 注入 MockTransport。
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from siftark.cli import main
from siftark.snapshot import SnapshotResult, snapshot_filename

#: 正常文章页 URL（与 conftest 一致）
ARTICLE_URL = "https://blog.example.com/posts/local-first-library"


@pytest.mark.parametrize("entry", [
    "from siftark.cli import main; main(['--help'])",
    "import siftark.asr; import siftark.service",
    "import siftark.vision; import siftark.service",
])
def test_entry_imports_succeed_in_a_fresh_interpreter(entry):
    # Shared pytest imports can mask cycles reached by the actual desktop CLI.
    completed = subprocess.run([sys.executable, "-c", entry], capture_output=True,
                               text=True, timeout=15)
    assert completed.returncode == 0, completed.stderr


def test_no_command_prints_help_and_returns_zero(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "siftark" in out


def test_init_idempotent(root, capsys):
    assert main(["init", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "已生成默认政策" in out
    assert main(["init", "--root", str(root)]) == 0
    assert "幂等" in capsys.readouterr().out


def test_capture_then_status(root, make_transport, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    assert main(["capture", ARTICLE_URL, "--root", str(root), "--note", "CLI 冒烟"]) == 0
    out = capsys.readouterr().out
    assert "状态: completed" in out
    assert "已入库，可 search/read" in out
    match = re.search(r"resource_id: (\S+)", out)
    assert match, out
    resource_id = match.group(1)

    # --root 也可以放在子命令后
    assert main(["status", "--resource", resource_id, "--root", str(root)]) == 0
    status_out = capsys.readouterr().out
    assert "状态: completed" in status_out
    assert "覆盖度: full_text" in status_out
    assert "错误类别: -" in status_out


def test_capture_duplicate_hint(root, make_transport, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    main(["capture", ARTICLE_URL, "--root", str(root)])
    capsys.readouterr()
    assert main(["capture", ARTICLE_URL, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "重复提交" in out


def test_search_and_read(root, capsys, seed_doc):
    doc_id = seed_doc()
    assert main(["search", "独角兽卡片", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "独角兽卡片" in out
    assert doc_id in out

    assert main(["read", doc_id, "--root", str(root)]) == 0
    read_out = capsys.readouterr().out
    assert "CLI 冒烟检索命中词独角兽卡片" in read_out
    assert "adapter=backfill" in read_out

    # 读不存在的 doc_id：退出码非 0 + 错误到 stderr
    assert main(["read", "01NOSUCH", "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "不存在" in captured.err


def test_search_with_filters(root, capsys, seed_doc):
    seed_doc()
    assert main(["search", "独角兽", "--platform", "web", "--root", str(root)]) == 0
    assert "命中 1 段" in capsys.readouterr().out
    assert main(["search", "独角兽", "--platform", "douyin", "--root", str(root)]) == 0
    assert "命中 0 段" in capsys.readouterr().out


def test_approve(root, make_transport, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    main(["capture", ARTICLE_URL, "--root", str(root)])
    resource_id = re.search(r"resource_id: (\S+)", capsys.readouterr().out).group(1)

    assert main(["approve", "--resource", resource_id, "--scopes", "asr,vision", "--keep-media",
                 "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "'asr': True" in out
    assert "不触发转写" in out

    # 非法 scope：退出码非 0
    assert main(["approve", "--resource", resource_id, "--scopes", "nuclear", "--root",
                 str(root)]) == 1
    assert "asr/vision" in capsys.readouterr().err


def test_report(root, make_transport, monkeypatch, capsys):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    main(["capture", ARTICLE_URL, "--root", str(root)])
    capsys.readouterr()

    # 默认（P1-T11）：生成 exports/status.html 单文件状态报告页
    assert main(["report", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    page = root / "exports" / "status.html"
    assert str(page) in out
    content = page.read_text(encoding="utf-8")
    assert "已完成" in content
    assert "全文已存" in content  # 覆盖度徽标（capture 走满 full_text）
    assert "<script" not in content  # 无 JS 原则

    # --text：保留文本版
    assert main(["report", "--text", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "共 3 条" in out  # R02-T10：capture + 2 条阶段 job（queued）
    assert "completed" in out


def test_status_unknown_resource_exits_nonzero(root, capsys):
    assert main(["status", "--resource", "01NOPE", "--root", str(root)]) == 1
    assert "资源不存在" in capsys.readouterr().err


def test_snapshot_same_day_duplicate_exits_nonzero(
    root, seed_doc, fetch_scalar, monkeypatch, capsys
):
    """同日重复 snapshot：人读文案 + 退出码非 0，绝无裸 traceback（铁律 4）。"""

    def _fake_take_snapshot(
        url, dest_dir, *, policy, guard, chrome_bin=None, cwebp_bin="cwebp"
    ):
        # 与真实管道同款最终名（当日日期），字节内容固定 → 同日两次同名
        name = snapshot_filename()
        data = b"fake-webp-bytes" + b"\x00" * 16
        Path(dest_dir, name).write_bytes(data)
        return SnapshotResult(
            webp_path=Path(name),
            bytes=len(data),
            downsampled=False,
            sha256=hashlib.sha256(data).hexdigest(),
        )

    monkeypatch.setattr(
        "siftark.service.orchestrator.take_snapshot", _fake_take_snapshot
    )
    seed_doc()
    resource_id = fetch_scalar("SELECT resource_id FROM resources")

    # 第一次：正常入库
    assert main(["snapshot", resource_id, "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "路径: captures/" in out
    assert "-snapshot.webp" in out
    assert fetch_scalar("SELECT COUNT(*) FROM artifacts") == 1

    # 同日第二次：CaptureWriter 拒绝同名 artifact → 人读错误 + 退出码 1
    assert main(["snapshot", resource_id, "--root", str(root)]) == 1
    captured = capsys.readouterr()
    assert "同日快照已存在，不覆盖" in captured.err
    assert "铁律 4：不覆盖旧快照" in captured.err
    # 失败不产生第二条登记（artifacts 行数不变）
    assert fetch_scalar("SELECT COUNT(*) FROM artifacts") == 1


def test_capture_short_link_needs_client(root, capsys, monkeypatch):
    """P04 后短链走真实展开器：注入离线 transport 令展开失败（ConnectError
    → network_error）→ needs_client 兜底，文案注明脱敏类别（零真实网络）。"""

    def _refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline short link expansion")

    monkeypatch.setattr("siftark.cli.app.TRANSPORT", httpx.MockTransport(_refuse))
    assert main(["capture", "https://bit.ly/abc123", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "状态: needs_client" in out
    assert "短链展开失败：network_error" in out


def test_jobs_row_count_after_two_captures(root, make_transport, monkeypatch, fetch_scalar):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    main(["capture", ARTICLE_URL, "--root", str(root)])
    main(["capture", ARTICLE_URL, "--root", str(root)])
    # R02-T10：capture + duplicate 标记 + 2 条阶段 job（queued）= 4
    assert fetch_scalar("SELECT COUNT(*) FROM jobs") == 4
    assert fetch_scalar("SELECT COUNT(*) FROM resources") == 1


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--root", "{root}", "capture", "{url}"], 0),
        (["capture", "{url}", "--root", "{root}"], 0),
    ],
)
def test_root_flag_positions(root, make_transport, monkeypatch, argv, expected):
    monkeypatch.setattr("siftark.cli.app.TRANSPORT", make_transport())
    formatted = [part.format(root=root, url=ARTICLE_URL) for part in argv]
    assert main(formatted) == expected
