"""备份恢复演练（任务卡 P1-T12）：备份 → 恢复 → 重建索引 → 离线验证。

脚本化四步演练（模块函数 + ``clipctl drill`` 子命令）；真实库根的演练
执行由主控在阶段出口门禁跑，本包交付代码 + 离线 tmp 假库测试，零网络
零真实库根。备份排除 cache/（临时媒体不是内容资产）；SQLite 备份前
WAL checkpoint 保证主库文件自含；恢复目录独立于备份目录，验证完默认
删除（--keep-restore-dir 保留）。
"""

from siftark.drill.backup import (
    EXCLUDED_TOP_DIRS,
    BackupReport,
    backup_library,
    checkpoint_wal,
)
from siftark.drill.restore import restore_library
from siftark.drill.run import (
    BACKUP_DIR_PREFIX,
    DEFAULT_BACKUP_BASE,
    RESTORE_DIR_PREFIX,
    DrillReport,
    StepResult,
    drill_report_json,
    run_drill,
)
from siftark.drill.verify import (
    DrillError,
    ManifestCheck,
    RebuildReport,
    VerifyReport,
    rebuild_index,
    verify_offline,
)

__all__ = [
    "BACKUP_DIR_PREFIX",
    "DEFAULT_BACKUP_BASE",
    "EXCLUDED_TOP_DIRS",
    "RESTORE_DIR_PREFIX",
    "BackupReport",
    "DrillError",
    "DrillReport",
    "ManifestCheck",
    "RebuildReport",
    "StepResult",
    "VerifyReport",
    "backup_library",
    "checkpoint_wal",
    "drill_report_json",
    "rebuild_index",
    "restore_library",
    "run_drill",
    "verify_offline",
]
