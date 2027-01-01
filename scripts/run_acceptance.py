#!/usr/bin/env python
"""P3-6 真实库验收问题集跑批入口（G3-1 证据生产；离线精确层在 tests/qa）。

用法::

    uv run python scripts/run_acceptance.py [--root <库根>] [--embedder fake|real]

行为（任务卡 P3-6 + 核验报告 §10.3「同一批用户问题验收真实找回能力」）：

- 对真实库 catalog 逐题跑 ``search_hybrid``（**不调 LLM**——问答链路
  P3-5 已单测，本脚本是检索层验收）；
- ``--embedder fake``（默认）：embedder=None → 纯关键词基线（真实向量
  索引未建也能跑）；``--embedder real``：FastembedProvider（首次运行
  联网下载约 1.2 GB 模型；且需先 ``siftark reindex`` 建向量索引，否则
  向量通道为空、语义问法按宽判据预期 miss）；
- 打开 catalog 用 ``init_db``：**应用 pending 迁移**（真实库 2026-10-05
  时点 user_version=1 → v2 建 FTS 触发器 + 全量 rebuild、v3 建 vec_docs
  表）——与 siftark 各命令一致的标准升级路径，脚本会打印迁移后版本；
- 判定是**宽判据**（hit_n>0 即 pass，miss_ok 预期反判）：只证明有命中，
  不证明命中内容正确——精确找回由离线层 ``ACCEPTANCE_PRECISION`` 钉死
  （tests/qa/test_acceptance.py）；同义表达（Q-09）等无法程序化精确断言
  的判据留给人工复核（--embedder real 跑后看表核对 top 片段）；
- 输出：逐题表（判定/id/类别/命中数/通道/query/top 片段）+ 汇总行 +
  单行 ``ACCEPTANCE_JSON``（粘贴 docs/verification-log.md 作 G3-1 证据）；
- exit code：0 全绿；1 有 fail；2 catalog 不存在。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from siftark.catalog import init_db
from siftark.qa.acceptance import run_acceptance
from siftark.search.embeddings import FastembedProvider
from siftark.service.config import default_config

#: verdict → 表格标记（fail 红灯在前，一眼可见）
_MARK = {"pass": "PASS", "miss_ok": "MISS_OK", "partial": "PARTIAL", "fail": "FAIL"}

#: 表格里 top 片段的单行化（换行/连续空白压成空格）
def _oneline(text: str) -> str:
    return " ".join(text.split())


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_acceptance",
        description="P3-6 固定验收问题集：对真实库跑十题检索验收（宽判据；不调 LLM）",
    )
    parser.add_argument(
        "--root",
        help="库根目录（默认 SIFTARK_LIBRARY_ROOT / config.json 或 ~/Documents/Siftark Library）",
    )
    parser.add_argument(
        "--embedder",
        choices=("fake", "real"),
        default="fake",
        help="fake=纯关键词基线（默认，不依赖向量索引）；real=FastembedProvider"
        "（首次运行联网下载模型，需先 siftark reindex）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    cfg = default_config(args.root)
    catalog_path: Path = cfg.catalog_path
    if not catalog_path.exists():
        print(f"错误：catalog 不存在：{catalog_path}（先完成库初始化/捕获）", file=sys.stderr)
        return 2

    embedder = FastembedProvider() if args.embedder == "real" else None
    conn = init_db(catalog_path)  # 应用 pending 迁移（FTS 触发器+rebuild；见模块 docstring）
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        # vec 扩展按需挂（挂失败降级为 0 行如实提示，不阻塞关键词通道）
        vec_rows = 0
        try:
            from siftark.search.vecindex import open_vec

            open_vec(conn)
            vec_rows = conn.execute("SELECT count(*) FROM vec_docs").fetchone()[0]
        except Exception as exc:  # noqa: BLE001 — 扩展不可用属环境事实
            print(
                f"注记: vec 扩展/索引不可用（{type(exc).__name__}），向量通道降级",
                file=sys.stderr,
            )
        doc_rows = conn.execute("SELECT count(*) FROM documents").fetchone()[0]
        print(f"库根: {cfg.library_root}")
        print(f"catalog: {catalog_path}（user_version={version}，documents={doc_rows}）")
        embedder_label = "FastembedProvider" if embedder else "None=纯关键词基线"
        print(f"embedder: {args.embedder}（{embedder_label}）")
        print(f"向量索引行数: {vec_rows}")
        if args.embedder == "real" and vec_rows == 0:
            print("注记: 向量索引为空——先跑 siftark reindex，否则语义问法（Q-01/09/10）预期 miss")
        report = run_acceptance(conn, embedder=embedder)
    finally:
        conn.close()

    print("-" * 72)
    for r in report.results:
        snippet = _oneline(r.top_snippet)
        print(
            f"[{_MARK[r.verdict]:7s}] {r.case.case_id} {r.case.category} "
            f"hits={r.hit_n} ch={r.top_channel or '-'} | {r.case.query}"
        )
        if r.hit_n:
            print(f"         片段: {snippet}")
            print(
                f"         定位: resource={r.top_resource_id} doc={r.top_doc_id} "
                f"start_ms={r.top_start_ms} coverage={r.top_coverage} mode={r.mode}"
            )
    print("-" * 72)
    total = len(report.results)
    print(
        f"汇总: pass {report.passed_n}（含 miss_ok）/ partial {report.partial_n} / "
        f"fail {report.failed_n} / 共 {total} 题"
    )
    print(
        "判据注记: 宽判据（hit_n>0 即 pass）；精确找回由离线层钉死"
        "（uv run pytest tests/qa/test_acceptance.py）；Q-09 同义表达请人工核对 top 片段"
    )

    evidence = {
        "ran_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "root": str(cfg.library_root),
        "embedder": args.embedder,
        "catalog_user_version": version,
        "vec_rows": vec_rows,
        "passed": report.passed_n,
        "partial": report.partial_n,
        "failed": report.failed_n,
        "cases": [
            {
                "id": r.case.case_id,
                "category": r.case.category,
                "query": r.case.query,
                "verdict": r.verdict,
                "hit_n": r.hit_n,
                "top_channel": r.top_channel,
                "top_resource_id": r.top_resource_id,
                "top_doc_id": r.top_doc_id,
                "top_start_ms": r.top_start_ms,
                "top_snippet": _oneline(r.top_snippet),
            }
            for r in report.results
        ],
    }
    print("ACCEPTANCE_JSON " + json.dumps(evidence, ensure_ascii=False))
    if report.failed_n:
        print(f"验收未过：{report.failed_n} 题 fail（见上方 FAIL 行）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
