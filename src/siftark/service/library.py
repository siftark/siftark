"""库根初始化（任务卡 P1-T9；v2 升级点 P3-1；v3 升级点 P3-3）：目录骨架 + 默认政策 + 目录库，幂等。

只做「缺什么补什么」：目录/policy.json/catalog.sqlite 已存在即跳过新建，
**绝不移动、不修改既有内容**（articles/ assets/ 等原地保留——D2 铁律）。
唯一例外是 catalog 的 schema 版本：既有库经 :func:`siftark.catalog.migrate`
升到代码已知最新版本（P3-3 起 v3 = vec_docs 向量虚表 + catalog_meta；
sqlite-vec 属可选组件——无扩展环境记 marker 跳过 vec 表、版本照常升 3，
详见 catalog.migrations_v3。幂等——已到顶的库零变化，只加新对象不改表
不丢数据）。重复执行零变化；不生成任何占位空文件（§3.1 规则）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog.indexes import ensure_perf_indexes
from siftark.policy.default import write_default_policy
from siftark.service.config import LibraryConfig

__all__ = ["DIR_SKELETON", "InitReport", "init_library"]

#: 目录骨架（§3.1 在库根内新建的部分；相对路径，parents 逐级创建）
DIR_SKELETON: tuple[str, ...] = ("policy", "objects", "cache/media", "jobs", "exports")


@dataclass(frozen=True)
class InitReport:
    """一次 init_library 的结果（全部「已存在」时三字段为空/False）。"""

    library_root: Path
    created_dirs: tuple[str, ...]
    policy_created: bool
    catalog_created: bool
    #: 既有 catalog 本次被迁移升级（False = 新建或已在最新版本；P3-1 起）
    catalog_migrated: bool = False

    @property
    def changed(self) -> bool:
        """本次调用是否产生了任何变化（幂等二跑应为 False）。"""
        return (
            bool(self.created_dirs)
            or self.policy_created
            or self.catalog_created
            or self.catalog_migrated
        )


def init_library(cfg: LibraryConfig) -> InitReport:
    """确保库根骨架就绪（幂等；只新建缺失项，不触碰既有内容）。

    - 目录骨架：policy/ objects/ cache/media/ jobs/ exports/（存在即跳过）；
    - policy.json：不存在 → ``policy.default.write_default_policy`` 生成；
      已存在 → 不覆盖、不动（哪怕内容与默认值不同——政策是用户的）；
    - catalog.sqlite：不存在 → ``catalog.init_db`` 建到最新版本；已存在 →
      ``catalog.migrate`` 升到代码已知最新版本（P3-3：v2 → v3 vec_docs +
      catalog_meta，无扩展环境记 marker 降级不阻塞；已在最新版本时零变化；
      库比代码新时 MigrationError 如实上抛）。
    """
    created: list[str] = []
    for rel in DIR_SKELETON:
        target = cfg.library_root / rel
        if target.exists():
            continue
        target.mkdir(parents=True, exist_ok=True)
        created.append(rel)

    policy_created = False
    if not cfg.policy_path.exists():
        write_default_policy(cfg.policy_path)
        policy_created = True

    catalog_created = False
    catalog_migrated = False
    if not cfg.catalog_path.exists():
        conn = init_db(cfg.catalog_path)
        try:
            ensure_perf_indexes(conn)
        finally:
            conn.close()
        catalog_created = True
    else:
        # P3-1：既有库也要拿到 v2 触发器；P3-3：再升 v3 vec_docs（幂等升级；
        # 数据与既有 schema 不动；无扩展环境记 marker 不阻塞）
        conn = connect(cfg.catalog_path)
        try:
            before = current_version(conn)
            migrate(conn)
            ensure_perf_indexes(conn)
            catalog_migrated = current_version(conn) > before
        finally:
            conn.close()

    return InitReport(
        library_root=cfg.library_root,
        created_dirs=tuple(created),
        policy_created=policy_created,
        catalog_created=catalog_created,
        catalog_migrated=catalog_migrated,
    )
