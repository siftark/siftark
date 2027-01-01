"""run_drill 四步演练测试：全绿路径、keep_restore_dir 两种行为、失败即停。"""

from __future__ import annotations

from siftark.drill import run_drill, verify_offline


def test_run_drill_all_ok_and_cleans_restore_dir(library, tmp_path, counts):
    base = tmp_path / "drill-base"
    report = run_drill(library.root, base)

    assert report.all_ok
    assert [step.name for step in report.steps] == [
        "backup",
        "restore",
        "rebuild_index",
        "verify_offline",
    ]
    assert all(step.ok for step in report.steps)

    # 备份目录保留且排除 cache/；恢复目录默认删除
    assert report.backup_path is not None and report.backup_path.is_dir()
    assert report.backup_path.name.startswith("web-clips-backup-")
    assert not (report.backup_path / "cache").exists()
    assert (report.backup_path / "catalog.sqlite").is_file()
    assert report.restore_path is not None and not report.restore_path.exists()

    # verify 步骤 detail 携带与源库一致的计数
    verify_step = report.steps[3]
    assert f"resources={library.expected_counts['resources']}" in verify_step.detail
    assert "search_probe=ok" in verify_step.detail
    assert "files_present=ok" in verify_step.detail
    assert "manifests_ok=1/1" in verify_step.detail
    assert counts(report.backup_path) == library.expected_counts


def test_run_drill_restore_dir_independent_of_backup(library, tmp_path, counts):
    base = tmp_path / "drill-base"
    report = run_drill(library.root, base, keep_restore_dir=True)

    assert report.all_ok
    assert report.restore_path is not None and report.restore_path.is_dir()
    # 独立临时目录：不在备份目录内，同级并列在 backup_base 下
    assert not report.restore_path.is_relative_to(report.backup_path)
    assert report.restore_path.parent == base
    assert report.backup_path.is_dir()  # 备份不受恢复/删除影响
    assert (report.restore_path / "catalog.sqlite").is_file()
    assert counts(report.restore_path) == library.expected_counts


def test_run_drill_on_empty_library_is_all_ok(tmp_path):
    from siftark.service import default_config, init_library

    fresh = tmp_path / "fresh-library"
    fresh.mkdir()
    init_library(default_config(fresh))

    report = run_drill(fresh, tmp_path / "base")
    assert report.all_ok
    verify_step = report.steps[3]
    assert "resources=0 captures=0 artifacts=0 documents=0" in verify_step.detail
    assert "search_probe=ok" in verify_step.detail


def test_run_drill_stops_at_first_failure(tmp_path):
    not_a_library = tmp_path / "not-a-library"
    not_a_library.mkdir()
    (not_a_library / "some.txt").write_text("x", encoding="utf-8")

    report = run_drill(not_a_library, tmp_path / "base")
    assert not report.all_ok
    assert len(report.steps) == 1  # 备份失败即停，后续步骤不跑
    assert report.steps[0].name == "backup" and not report.steps[0].ok
    assert "catalog.sqlite" in report.steps[0].detail
    assert report.backup_path is None and report.restore_path is None


def test_run_drill_failure_keeps_restore_dir_as_evidence(library, tmp_path):
    """keep_restore_dir=True 保留恢复目录；损坏其中文件可被 verify_offline 抓出。"""
    base = tmp_path / "drill-base"
    report = run_drill(library.root, base, keep_restore_dir=True)
    assert report.all_ok
    restored = report.restore_path
    assert restored is not None and restored.is_dir()

    next((restored / "articles").glob("*.md")).unlink()  # 人为损坏
    recheck = verify_offline(restored)
    assert not recheck.files_present_ok
