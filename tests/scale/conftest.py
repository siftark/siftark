"""tests/scale 公共夹具（R03-T23）：全离线、零网络、零真实库根。

- 与 tests/service/conftest.py 同纪律：NetworkGuard 注入假 DNS 解析器
  （本目录不跑 capture 链路，守卫是防御性的——构造 ClipService/worker
  的任何意外网络路径都在此拦下）；
- ``CLIP_SCALE=1`` 才建库（门禁在 measure.py 的用例层；fixture 层再兜
  一道，默认收集期零建库零 IO）；
- 会话级 ``scale_libs``：50/500/2000 三档库只建一次，跨用例共享；建库
  与向量填充耗时如实并入 LibraryStats；
- ``results``：会话级测量结果收集器；``CLIP_SCALE_OUT`` 环境变量指定
  路径时在会话末尾落 JSON（默认不写任何文件）。
"""

from __future__ import annotations

import dataclasses
import json
import os
import resource
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from libgen import _VEC_TIMINGS, LibraryStats, build_scale_library, populate_vectors

from siftark.policy import NetworkGuard, Policy

#: 门禁环境变量（measure.py 同款判定；fixture 层兜底）
SCALE_ENV = "CLIP_SCALE"

#: 三档资源数（计划原文 50/500/2000；2000 尽力）
SIZES: tuple[int, ...] = (50, 500, 2000)

_PUBLIC_ADDR = ["203.0.113.10"]  # TEST-NET-3：假 DNS，零真实网络


def scale_enabled() -> bool:
    return os.environ.get(SCALE_ENV, "") == "1"


@pytest.fixture(autouse=True)
def _offline_guard(monkeypatch):
    """防御性网络闸：任何意外构造的 NetworkGuard 走假 DNS。"""

    def _factory(policy: Policy) -> NetworkGuard:
        return NetworkGuard(policy, resolver=lambda host: _PUBLIC_ADDR)

    monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
    monkeypatch.setattr("siftark.service.orchestrator.NetworkGuard", _factory)


# ---------------------------------------------------------------------------
# 测量原语（计时 / 分位数 / RSS——口径写清，报告照抄）
# ---------------------------------------------------------------------------


def percentile(values: list[float], q: float) -> float:
    """最近邻法分位数（与 statistics.quantiles 无关，样本少时稳定）。"""
    ordered = sorted(values)
    rank = max(1, round(q * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def sample(
    fn: Callable[[], Any],
    *,
    repeats: int,
    warm: bool = False,
) -> dict[str, Any]:
    """重复计时：p50/p95/mean/min/max（秒）+ 峰值内存差。

    口径：

    - ``time.perf_counter_ns`` 全程包住单次调用；
    - ``warm=False``（冷）：每次重复前**新开 catalog 连接**由调用方 fn
      自理——本函数不假设连接管理，冷/热口径差异由调用方在 fn 内实现
      （measure.py 的冷=fn 每次新连接；热=fn 复用连接并丢弃首次）；
    - 峰值内存 = ``resource.getrusage(RUSAGE_SELF).ru_maxrss`` 差值
      （macOS 上 ru_maxrss 单位=字节，且是**高水位**只增不减——差值为 0
      表示本阶段未推高历史峰值，不代表零分配；报告按此口径陈述）。
    """
    durations: list[float] = []
    rss_start = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    returns: list[Any] = []
    for _ in range(repeats):
        t0 = time.perf_counter_ns()
        value = fn()
        durations.append((time.perf_counter_ns() - t0) / 1e9)
        returns.append(value)
    rss_end = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {
        "n": repeats,
        "p50": round(percentile(durations, 0.50), 6),
        "p95": round(percentile(durations, 0.95), 6),
        "mean": round(statistics.fmean(durations), 6),
        "min": round(min(durations), 6),
        "max": round(max(durations), 6),
        "rss_delta_bytes": max(0, rss_end - rss_start),
        "warm": warm,
        "_returns": returns,
    }


# ---------------------------------------------------------------------------
# 会话级库缓存 + 结果收集
# ---------------------------------------------------------------------------


class ScaleSession:
    """会话共享状态：三档库路径/统计 + 测量结果。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.libs: dict[int, tuple[Path, LibraryStats]] = {}
        self.results: dict[str, Any] = {"environment": {}, "libraries": {}, "measures": {}}

    def library(self, size: int) -> tuple[Path, LibraryStats]:
        if size not in self.libs:
            root = self.base / f"lib-{size}"
            root.mkdir(parents=True, exist_ok=True)
            base_stats = build_scale_library(root, size)
            vec_written = populate_vectors(root)
            vec_seconds = _VEC_TIMINGS.get(str(root), 0.0)
            stats = dataclasses.replace(
                base_stats, vec_rows=vec_written, vec_seconds=vec_seconds
            )
            self.libs[size] = (root, stats)
            self.results["libraries"][str(size)] = stats.as_dict()
        return self.libs[size]

    def record(self, key: str, value: Any) -> None:
        self.results["measures"].setdefault(key, []).append(value)

    def dump(self, path: str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.results, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )


@pytest.fixture(scope="session")
def scale_session(tmp_path_factory) -> ScaleSession:
    session = ScaleSession(tmp_path_factory.mktemp("scale-lib"))
    session.results["environment"] = {
        "python": sys.version,
        "sizes": list(SIZES),
        "seed": 20261006,
    }
    yield session
    out = os.environ.get("CLIP_SCALE_OUT", "")
    if out:
        session.dump(out)


@pytest.fixture(scope="session")
def scale_libs(scale_session: ScaleSession) -> dict[int, tuple[Path, LibraryStats]]:
    """三档库全量预建（按需惰性由各用例调 scale_session.library）。"""
    if not scale_enabled():
        pytest.skip("CLIP_SCALE=1 才启用规模测量（默认不拖 CI）")
    for size in SIZES:
        scale_session.library(size)
    return scale_session.libs
