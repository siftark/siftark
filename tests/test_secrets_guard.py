"""真实凭证目录守卫（tests/_secrets_guard.py）自检：快照必须检出任何改动。

守卫本身失效 = T00 第二层防线失效，故对检测逻辑做直接回归（不写真实现证）。
"""

from __future__ import annotations

from pathlib import Path

import _secrets_guard


def test_snapshot_detects_modify_and_create(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "secrets"
    root.mkdir()
    (root / "deepseek_api_key").write_text("value-a", encoding="utf-8")
    monkeypatch.setattr(_secrets_guard, "REAL_SECRETS", root)

    before = _secrets_guard.secrets_snapshot()
    assert set(before) == {"deepseek_api_key"}

    (root / "deepseek_api_key").write_text("value-b-longer", encoding="utf-8")
    (root / "new_key").write_text("x", encoding="utf-8")
    after = _secrets_guard.secrets_snapshot()

    assert after != before  # 修改被检出
    assert set(after) == {"deepseek_api_key", "new_key"}  # 新增被检出


def test_snapshot_stable_when_untouched(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "secrets"
    root.mkdir()
    (root / "k").write_text("v", encoding="utf-8")
    monkeypatch.setattr(_secrets_guard, "REAL_SECRETS", root)

    assert _secrets_guard.secrets_snapshot() == _secrets_guard.secrets_snapshot()


def test_snapshot_missing_root_returns_none(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_secrets_guard, "REAL_SECRETS", tmp_path / "absent")
    assert _secrets_guard.secrets_snapshot() is None


def test_snapshot_guards_entire_tree_including_daemon_like_dirs(
    monkeypatch, tmp_path: Path
) -> None:
    """R14-T01r3 R2-03：整棵目录全量保护——任何子目录（含外部守护进程
    命名的 device-monitoring 形态）内合成凭据的新增/修改/删除都必须检出。"""
    root = tmp_path / "secrets"
    (root / "device-monitoring").mkdir(parents=True)
    (root / "device-monitoring" / "komari-agent.log").write_text("log", encoding="utf-8")
    monkeypatch.setattr(_secrets_guard, "REAL_SECRETS", root)

    before = _secrets_guard.secrets_snapshot()
    assert set(before) == {"device-monitoring/komari-agent.log"}

    key = root / "device-monitoring" / "new-provider-key"
    key.write_text("synthetic-credential-a", encoding="utf-8")
    after_add = _secrets_guard.secrets_snapshot()
    assert before != after_add  # 新增检出

    key.write_text("synthetic-credential-b-longer", encoding="utf-8")
    after_modify = _secrets_guard.secrets_snapshot()
    assert after_add != after_modify  # 修改检出

    key.unlink()
    after_delete = _secrets_guard.secrets_snapshot()
    assert after_modify != after_delete  # 删除检出
    assert set(after_delete) == set(before)
