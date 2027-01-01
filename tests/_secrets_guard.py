"""真实凭证目录写入守卫（R03-T00）：快照与比对逻辑。

独立模块（唯一名，避免与各子目录 conftest 同名冲突）：tests/conftest.py
的 autouse 夹具与本目录自检测试共用同一模块对象。只取**元数据**
（相对路径 / 大小 / mtime），绝不读凭证内容（铁律 3）。

R14-T01r3 R2-03：恢复**整棵**凭证目录的保护。T01r2 曾为外部监控守护进程
的日志漂移排除过 device-monitoring 整个子树，独立审查证明该目录内新增/
修改/删除凭据均漏检（保护范围收窄），已撤销——任何目录、任何文件的
新增/修改/删除都必须检出。真实外部日志漂移导致的环境性守卫失败按
「环境未通过」如实记录，不以扩大排除换取绿灯。
"""

from __future__ import annotations

import os
from pathlib import Path

#: 真实凭证根。tests/conftest.py 在收集期导入本模块时解析（早于任何用例
#: 的 HOME monkeypatch）；自检用例经 monkeypatch 覆写本属性指向临时根。
REAL_SECRETS = Path.home() / ".secrets"


def secrets_snapshot() -> dict[str, tuple[int, int, int]] | None:
    """REAL_SECRETS 根的元数据快照；不可读/不存在返回 None（守卫跳过）。

    元组=(size, mtime_ns, mode)——mode 覆盖 chmod 破坏（T00 审查 P3）。
    整棵目录全量纳入（R2-03）：不做任何子树/文件名豁免。
    """
    if not REAL_SECRETS.is_dir():
        return None
    snap: dict[str, tuple[int, int, int]] = {}
    try:
        for dirpath, _dirnames, filenames in os.walk(REAL_SECRETS):
            for name in filenames:
                full = Path(dirpath) / name
                try:
                    st = full.stat(follow_symlinks=False)
                except OSError:
                    continue
                rel = str(full.relative_to(REAL_SECRETS))
                snap[rel] = (st.st_size, st.st_mtime_ns, st.st_mode)
    except OSError:
        return None
    return snap
