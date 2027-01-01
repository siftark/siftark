"""四步备份恢复演练编排（任务卡 P1-T12）：备份 → 恢复 → 重建 → 离线验证。

恢复目录是**独立临时目录**（``<backup_base>/restore-drill-<ts>/``，
不在备份目录内），验证完按 ``keep_restore_dir`` 决定去留：False 删除，
True 保留供人工查看。任一步失败即停（后续步骤不跑），all_ok=False，
已产出的步骤结果保留；失败时恢复目录**不删**（现场即证据，铁律 6：
失败如实上报）。

真实库根的演练由主控在阶段出口门禁执行；本模块不碰真实库根——
root 由调用方（CLI/测试）传入。
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from siftark.drill.backup import backup_library
from siftark.drill.restore import restore_library
from siftark.drill.verify import rebuild_index, verify_offline

__all__ = [
    "DEFAULT_BACKUP_BASE",
    "DrillReport",
    "StepResult",
    "drill_report_json",
    "run_drill",
]

from siftark.service.user_config import DEFAULT_BACKUP_ROOT

#: Default backup base directory for restore drills.
DEFAULT_BACKUP_BASE = DEFAULT_BACKUP_ROOT

#: 备份目录名前缀（真实跑生成 ``siftark-backup-YYYYMMDD-HHMMSS/``）
BACKUP_DIR_PREFIX = "siftark-backup-"
COMPAT_BACKUP_DIR_PREFIXES: tuple[str, ...] = ("siftark-backup-", "web-clips-backup-")

#: 恢复目录名前缀（独立临时目录，不在备份目录内）
RESTORE_DIR_PREFIX = "restore-drill-"

#: 失败步骤 detail 的截断上限（防异常消息把报告撑爆）
_MAX_DETAIL_LEN = 400

_STEP_BACKUP = "backup"
_STEP_RESTORE = "restore"
_STEP_REBUILD = "rebuild_index"
_STEP_VERIFY = "verify_offline"


@dataclass(frozen=True, slots=True)
class StepResult:
    """单步结果：name ∈ {backup, restore, rebuild_index, verify_offline}。"""

    name: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class DrillReport:
    """一次四步演练的总报告（失败时只含已产出步骤）。"""

    backup_path: Path | None
    restore_path: Path | None
    steps: tuple[StepResult, ...]
    all_ok: bool


def _fail_detail(exc: BaseException) -> str:
    """失败步骤的脱敏 detail：异常类型 + 消息（截断，压掉换行）。"""
    text = f"{type(exc).__name__}: {exc}".replace("\n", " ")
    return text[:_MAX_DETAIL_LEN]


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def run_drill(
    root: Path, backup_base: Path, *, keep_restore_dir: bool = False
) -> DrillReport:
    """对 root 跑四步演练：备份 → 恢复 → 重建索引 → 离线验证。

    - 备份落 ``<backup_base>/siftark-backup-<ts>/``（保留，不清删）；
    - 恢复落 ``<backup_base>/restore-drill-<ts>/``（独立临时目录）；
    - 全部成功且 keep_restore_dir=False 时删除恢复目录；失败时保留现场；
    - 任一步失败即停，all_ok=False，已产出步骤保留在 steps 里。
    """
    root = Path(root)
    base = Path(backup_base)
    base.mkdir(parents=True, exist_ok=True)
    ts = _ts()

    steps: list[StepResult] = []
    backup_path: Path | None = None
    restore_path: Path | None = None

    # 1) 备份
    backup_dest = base / f"{BACKUP_DIR_PREFIX}{ts}"
    try:
        report = backup_library(root, backup_dest)
        backup_path = backup_dest
        steps.append(
            StepResult(
                _STEP_BACKUP,
                True,
                f"files={report.files_copied} bytes={report.bytes_copied} "
                f"duration_ms={report.duration_ms} -> {backup_dest}",
            )
        )
    except Exception as exc:
        steps.append(StepResult(_STEP_BACKUP, False, _fail_detail(exc)))
        return DrillReport(None, None, tuple(steps), False)

    # 2) 恢复到独立临时目录
    restore_path = base / f"{RESTORE_DIR_PREFIX}{ts}"
    try:
        restore_library(backup_dest, restore_path)
        steps.append(StepResult(_STEP_RESTORE, True, f"restored -> {restore_path}"))
    except Exception as exc:
        steps.append(StepResult(_STEP_RESTORE, False, _fail_detail(exc)))
        return DrillReport(backup_path, restore_path, tuple(steps), False)

    # 3) 重建派生索引
    try:
        rebuilt = rebuild_index(restore_path)
        detail = (
            f"integrity={'ok' if rebuilt.integrity_ok else 'corrupt'} "
            f"fts_rows_before={rebuilt.fts_rows_before} "
            f"fts_rows_after={rebuilt.fts_rows_after}"
        )
        steps.append(StepResult(_STEP_REBUILD, rebuilt.integrity_ok, detail))
        if not rebuilt.integrity_ok:
            return DrillReport(backup_path, restore_path, tuple(steps), False)
    except Exception as exc:
        steps.append(StepResult(_STEP_REBUILD, False, _fail_detail(exc)))
        return DrillReport(backup_path, restore_path, tuple(steps), False)

    # 4) 离线打开验证
    try:
        verified = verify_offline(restore_path)
        manifests_ok = sum(1 for check in verified.manifest_checks if check.ok)
        ok = (
            verified.catalog_ok
            and verified.search_probe_ok
            and verified.files_present_ok
            and all(check.ok for check in verified.manifest_checks)
            and not verified.errors
        )
        detail = (
            f"resources={verified.resources_n} captures={verified.captures_n} "
            f"artifacts={verified.artifacts_n} documents={verified.documents_n} "
            f"search_probe={'ok' if verified.search_probe_ok else 'fail'} "
            f"files_present={'ok' if verified.files_present_ok else 'fail'} "
            f"manifests_ok={manifests_ok}/{len(verified.manifest_checks)}"
        )
        if verified.errors:
            detail += " errors=" + ";".join(verified.errors[:5])
        if verified.notes:
            detail += " notes=" + ";".join(verified.notes[:3])
        steps.append(StepResult(_STEP_VERIFY, ok, detail))
    except Exception as exc:
        steps.append(StepResult(_STEP_VERIFY, False, _fail_detail(exc)))
        return DrillReport(backup_path, restore_path, tuple(steps), False)

    all_ok = all(step.ok for step in steps)
    if all_ok and not keep_restore_dir:
        shutil.rmtree(restore_path, ignore_errors=True)
    return DrillReport(backup_path, restore_path, tuple(steps), all_ok)


def drill_report_json(report: DrillReport, library_root: Path | None = None) -> str:
    """DrillReport 序列化成单行 JSON（verification-log 粘贴证据用）。"""
    payload = {
        "library_root": str(library_root) if library_root is not None else None,
        "backup_path": str(report.backup_path) if report.backup_path is not None else None,
        "restore_path": str(report.restore_path) if report.restore_path is not None else None,
        "steps": [
            {"name": step.name, "ok": step.ok, "detail": step.detail} for step in report.steps
        ],
        "all_ok": report.all_ok,
    }
    return json.dumps(payload, ensure_ascii=False)
