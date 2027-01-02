"""siftark 子命令实现（argparse 薄壳 + 中文人读输出）。

子命令：init / capture / import-file / import-video / status / approve /
deep-read / vision-sample / summarize / search / read / ask / snapshot / report /
drill / backup / restore-check / restore-backup / asr-probe / reindex / ui / app / native。
--root 全局参数（子命令前后都可给）：默认 SIFTARK_LIBRARY_ROOT / config.json 或
~/Documents/Siftark Library。错误退出码非 0 并打印脱敏错误信息（铁律 6）。

测试注入口：模块级 :data:`TRANSPORT` 会作为 ClipService 的 transport 参数、
:data:`ASR_TRANSPORT` 会作为 asr-probe 探测的 transport 参数、
:data:`LLM_TRANSPORT` 会作为 summarize 摘要模型的 transport 参数、
:data:`EMBEDDER` 会作为 reindex 向量索引的 embedding provider、
:data:`ASK_LLM` 会作为 ask 引用式问答的回答模型
（CLI 层测试 monkeypatch 注入 MockTransport / Fake，生产保持 None）。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from siftark.service.config import default_config

if TYPE_CHECKING:
    import httpx

    from siftark.qa import AskOutcome
    from siftark.search.embeddings import EmbeddingProvider
    from siftark.service import (
        LibraryConfig,
        SearchOutcome,
        SpanResult,
        StatusResult,
    )
    from siftark.summarize import LlmProvider

__all__ = [
    "ASK_LLM",
    "ASR_TRANSPORT",
    "EMBEDDER",
    "LLM_TRANSPORT",
    "TRANSPORT",
    "build_parser",
    "main",
]

#: 服务工厂的 transport 参数（测试 monkeypatch 注入 MockTransport；生产 None）
TRANSPORT: httpx.BaseTransport | None = None

#: asr-probe 探测的 transport 参数（同上；探测真实端点由主控手动跑）
ASR_TRANSPORT: httpx.BaseTransport | None = None

#: summarize 摘要模型的 transport 参数（同上；真实 oMLX 由主控手动跑）
LLM_TRANSPORT: httpx.BaseTransport | None = None

#: reindex 向量索引的 embedding provider（测试 monkeypatch 注入 Fake；
#: 生产 None = 显式构造真实 FastembedProvider——首次运行需显式下载约 1.2 GB
#: 模型权重，属真实运行，离线测试绝不触发）
EMBEDDER: EmbeddingProvider | None = None

#: reindex 向量索引的 embedding provider 构造器（测试 monkeypatch 注入替身；
#: 生产 None → 按需导入 siftark.search.embeddings.FastembedProvider，避免
#: 导入 CLI 模块时提前拉入搜索嵌入实现）
FastembedProvider: type[EmbeddingProvider] | None = None

#: 生产 reindex 的权重钉定开关值：HF_HUB_OFFLINE=1 让 fastembed 只用本地
#: 缓存（热缓存正常离线跑；冷缓存明确报错，用户显式联网下载，禁止静默
#: 按 HF HEAD 换权重）。setdefault——用户显式设过的值不覆盖。
HF_HUB_OFFLINE_DEFAULT = "1"

#: ask 引用式问答的回答模型（测试 monkeypatch 注入 Fake LLM；生产 None =
#: service 层默认构造 OmlxLlmProvider(policy)——本地回环模型，构造失败
#: （端点配错）自动降级证据包模式，运行期失败由管道如实报类别）
ASK_LLM: LlmProvider | None = None

#: 惰性服务工厂注入口（保持测试 monkeypatch ``siftark.cli.app.ClipService`` /
#: ``init_library`` 兼容，同时避免只读命令提前导入重型编排层）。
ClipService: Any = None
init_library: Any = None


def _get_clip_service() -> Any:
    if ClipService is not None:
        return ClipService
    from siftark.service.orchestrator import ClipService as _ClipService

    return _ClipService


def _get_init_library() -> Any:
    if init_library is not None:
        return init_library
    from siftark.service.library import init_library as _init_library

    return _init_library


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="库根目录（默认 SIFTARK_LIBRARY_ROOT / config.json 或 ~/Documents/Siftark Library）",
    )


def build_parser() -> argparse.ArgumentParser:
    """siftark CLI argument parser (--root works before or after subcommands)."""
    from siftark.contracts.import_formats import IMPORT_SUFFIXES
    from siftark.paths import default_backup_root
    from siftark.plugins import get_plugins, get_vault_provider

    default_backup_base = default_backup_root(expand=False)

    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    _add_common(common)

    parser = argparse.ArgumentParser(
        prog="siftark",
        description="Siftark CLI — local-first AI knowledge vault and MCP memory",
        parents=[common],
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    vault_provider = get_vault_provider()
    if vault_provider is not None and vault_provider.register_cli is not None:
        vault_provider.register_cli(sub, common)
    for plugin in get_plugins():
        if plugin.cli_register is not None:
            plugin.cli_register(sub, common)

    sub.add_parser(
        "init",
        help="初始化库根目录骨架（幂等，不触碰既有内容）",
        parents=[common],
        allow_abbrev=False,
    )

    set_intent = sub.add_parser(
        "set-intent",
        help="改资源保存意图（site_entry/page/report/file_register）",
        parents=[common],
        allow_abbrev=False,
    )
    set_intent.add_argument("resource_id", help="资源 ID")
    set_intent.add_argument(
        "intent",
        choices=["site_entry", "page", "report", "file_register"],
        help="保存意图（只改展示/整理语义：site_entry 不触发抓取、file_register 不下载）",
    )

    export = sub.add_parser(
        "export",
        help="选定资料脱敏输出（bundle.json + bundle.md；零凭证/零私密路径）",
        parents=[common],
        allow_abbrev=False,
    )
    scope_grp = export.add_mutually_exclusive_group(required=True)
    scope_grp.add_argument(
        "--resources",
        dest="resources",
        default=None,
        help="逗号分隔的 resource_id 清单",
    )
    scope_grp.add_argument(
        "--captures", dest="captures", default=None, help="逗号分隔的 capture_id 清单"
    )
    scope_grp.add_argument(
        "--topic", dest="topic", default=None, help="专题 ID（成员=默认排除软移除）"
    )
    export.add_argument("--out", required=True, help="输出目录（不存在则创建）")
    export.add_argument(
        "--blocks",
        action="store_true",
        help="并入原文块（每资源 ≤500 块，超出如实记 missing）",
    )
    export.add_argument(
        "--cite",
        action="store_true",
        help="解析摘要引文映射回块（doc_id/quote 可核对）",
    )
    export.add_argument(
        "--copy-local",
        dest="copy_local",
        action="store_true",
        help="复制库内已有媒体附件（默认仅描述+哈希；永不下载远端文件）",
    )

    capture = sub.add_parser(
        "capture", help="提交 URL 采集（幂等）", parents=[common], allow_abbrev=False
    )
    capture.add_argument("url", help="用户提交的 URL（裸链接或含链接的分享文案）")
    capture.add_argument("--note", default=None, help="收藏理由，保存在个人笔记中")
    capture.add_argument(
        "--intent",
        dest="intent",
        default=None,
        choices=["page", "report", "site_entry"],
        help="保存意图（R03-T18：site_entry=只登记入口走 save_site；report=时点"
        "报告落 save_intent；缺省=普通页收藏）。文件直链自动按 file_register。",
    )
    capture.add_argument(
        "--requested-level",
        dest="requested_level",
        default=None,
        help="请求的获取深度（page/report/deep；与 --intent report 等效意图）",
    )

    imp = sub.add_parser(
        "import-file",
        help="人工路线产物导入（将浏览器剪藏或本地保存的 HTML/MD 入库）",
        parents=[common],
        allow_abbrev=False,
    )
    imp.add_argument("file", help=f"本地文件路径（{'/'.join(IMPORT_SUFFIXES['file'])}）")
    imp.add_argument("url", help="内容对应的原始 URL（定身份；资源幂等复用）")
    imp.add_argument("--note", default=None, help="收藏理由，保存在个人笔记中")

    impv = sub.add_parser(
        "import-video",
        help="视频/音频文件导入兜底（P2-WX-3：视频号自动获取未获批时的手动文件路线，"
        "非自动抓取；导入后停深读授权门）",
        parents=[common],
        allow_abbrev=False,
    )
    impv.add_argument(
        "file",
        help=f"本地视频/音频文件路径（{'/'.join(IMPORT_SUFFIXES['video'])}；原文件只复制不移动）",
    )
    impv.add_argument(
        "url",
        help="内容对应的原始链接（视频号 finder 分享链或任意 https 链接；定身份，资源幂等复用）",
    )
    impv.add_argument(
        "--platform",
        default=None,
        help="平台手动覆盖（当前仅支持 weixin_channels：URL 解析不出视频号身份时把资源归到视频号）",
    )
    impv.add_argument("--note", default=None, help="收藏理由，同时用作本地媒体的默认显示名")

    status = sub.add_parser(
        "status", help="查任务状态（活跃 job 为真实进度源）", parents=[common], allow_abbrev=False
    )
    key = status.add_mutually_exclusive_group(required=True)
    key.add_argument("--resource", dest="resource_id", help="资源 ID")
    key.add_argument("--job", dest="job_id", help="任务 ID")

    approve = sub.add_parser(
        "approve", help="深读授权（仅权限快照，不触发转写）", parents=[common], allow_abbrev=False
    )
    approve.add_argument("--resource", dest="resource_id", required=True, help="资源 ID")
    approve.add_argument(
        "--capture",
        dest="capture_id",
        default=None,
        help="可选：仅授权指定的版本 capture_id（缺省授权当前活跃版本）",
    )
    approve.add_argument(
        "--scopes",
        required=True,
        help="授权 scope，逗号分隔（asr / vision）",
    )
    approve.add_argument(
        "--keep-media",
        dest="keep_media",
        action="store_true",
        help="保留媒体旁注（实际策略随 P2 ASR 管道生效）",
    )

    approve_request = sub.add_parser(
        "approve-request",
        help="R03-T15：裁决 MCP 通道发起的待确认授权请求（人类通道：approve 即合并快照）",
        parents=[common],
        allow_abbrev=False,
    )
    approve_request.add_argument("request_id", help="请求 ID（approvals 可查）")
    approve_request.add_argument("--deny", action="store_true", help="拒绝该请求（快照不变）")
    approve_request.add_argument("--note", default=None, help="裁决备注")

    approvals = sub.add_parser(
        "approvals",
        help="R03-T15：列出授权请求（缺省待确认；--all 全部）",
        parents=[common],
        allow_abbrev=False,
    )
    approvals.add_argument("--all", action="store_true", help="列出全部（含已裁决）")

    deep_read = sub.add_parser(
        "deep-read",
        help="深读转写（P2-A3：授权后音频提取→本地转写→统一格式落库→documents 可检索）",
        parents=[common],
        allow_abbrev=False,
    )
    deep_read.add_argument(
        "resource_id",
        help="资源 ID（活跃 job 须处于 awaiting_deep_read；权限快照须已 approve asr）",
    )

    vision_sample = sub.add_parser(
        "vision-sample",
        help="授权视觉抽帧入库（R02-S02：抽样抽帧→OCR→documents 可检索可引用；"
        "抽样非逐帧完整理解，须先 approve --scopes vision）",
        parents=[common],
        allow_abbrev=False,
    )
    vision_sample.add_argument(
        "resource_id",
        help="资源 ID（须有视频媒体；权限快照须已 approve vision）",
    )
    vision_sample.add_argument(
        "--frames",
        dest="n_frames",
        type=int,
        default=None,
        help="均匀抽样帧数（默认 6；上限 60——抽样非逐帧）",
    )

    summarize_cmd = sub.add_parser(
        "summarize",
        help="忠实摘要（P2-S1：三段提取→整合→摘要→程序化引文校验；校验失败=作废不落正式文件）",
        parents=[common],
        allow_abbrev=False,
    )
    summarize_cmd.add_argument(
        "resource_id",
        help="资源 ID（须已 completed 且有转写 span；本地 LLM 生成，无需云授权）",
    )

    run_stages = sub.add_parser(
        "run-stages",
        help="执行 queued 的 summarize/index 阶段任务（R02-T10；重启安全）",
        parents=[common],
        allow_abbrev=False,
    )
    run_stages.add_argument("--limit", type=int, default=None, help="单轮上限（默认 10）")

    retry_cmd = sub.add_parser(
        "retry",
        help="重试最新失败获取（R02-T08：network/rate_limited 自动重试；人工态如实拒绝）",
        parents=[common],
        allow_abbrev=False,
    )
    retry_cmd.add_argument("resource_id", help="资源 ID")
    refetch_cmd = sub.add_parser(
        "refetch",
        help="重新抓取（R02-T08：同资源新 capture，旧版本与原件不动）",
        parents=[common],
        allow_abbrev=False,
    )
    refetch_cmd.add_argument("resource_id", help="资源 ID")
    repair_images_cmd = sub.add_parser(
        "repair-images",
        help="从已保存原网页显式补齐缺失懒加载配图（只追加新版本，不触发 AI）",
        parents=[common],
        allow_abbrev=False,
    )
    repair_images_cmd.add_argument(
        "--resource-id",
        dest="resource_id",
        default=None,
        help="仅处理指定资源 ID（省略则扫描全部缺图公众号/网页）",
    )
    repair_images_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="仅只读预览缺图数量，不联网下载也不写库",
    )
    summarize_cmd.add_argument(
        "--fresh",
        action="store_true",
        help="受控代际绕过（仅绕过失败缓存一次；R02-T08）",
    )

    sites_cmd = sub.add_parser(
        "backfill-sites",
        help="sites.md 回填登记（R02-T14：幂等；--dry-run 只解析不写库）",
        parents=[common],
        allow_abbrev=False,
    )
    sites_cmd.add_argument("--dry-run", action="store_true", help="只解析 + 身份核对，不写库")

    check_link_cmd = sub.add_parser(
        "check-link",
        help="手动链接检查（R02-T18：HEAD/GET 取头即关，不下载不摘要；"
        "只写 link_checks 一行；60s 冷却）",
        parents=[common],
        allow_abbrev=False,
    )
    check_link_cmd.add_argument("resource_id", help="资源 ID")
    search = sub.add_parser(
        "search", help="检索库内内容（LIKE 回退，只返回片段）", parents=[common], allow_abbrev=False
    )
    search.add_argument("query", help="检索词")
    search.add_argument("--platform", default=None, help="按平台过滤（web/bilibili/…）")
    search.add_argument("--content-type", dest="content_type", default=None, help="按内容类型过滤")

    read = sub.add_parser(
        "read", help="读单个检索单元（span）", parents=[common], allow_abbrev=False
    )
    read.add_argument("doc_id", help="documents.doc_id")

    ask = sub.add_parser(
        "ask",
        help="引用式问答（P3-5：先检索本地库定位来源，再读证据 span 作答，"
        "回答附 [来源N] 引用；资料间矛盾并列呈现不合并；只查本地库，不联网补答）",
        parents=[common],
        allow_abbrev=False,
    )
    ask.add_argument("question", help="自然语言问题（问题本身即检索查询）")

    snapshot = sub.add_parser(
        "snapshot",
        help="对资源最新 capture 渲染快照截图（无头 Chrome + cwebp）",
        parents=[common],
        allow_abbrev=False,
    )
    snapshot.add_argument("resource_id", help="资源 ID")
    snapshot.add_argument(
        "--chrome-bin",
        dest="chrome_bin",
        default=None,
        help="Chrome 可执行文件路径（默认 /Applications/Google Chrome.app 内置位置）",
    )
    snapshot.add_argument(
        "--cwebp-bin",
        dest="cwebp_bin",
        default="cwebp",
        help="cwebp 可执行文件（默认 PATH 上的 cwebp）",
    )

    report = sub.add_parser(
        "report",
        help="任务状态报告（默认生成 exports/status.html 单文件页；--text 输出文本版）",
        parents=[common],
        allow_abbrev=False,
    )
    report.add_argument(
        "--text",
        action="store_true",
        help="输出文本版报告到终端（不生成 HTML 文件）",
    )

    drill = sub.add_parser(
        "drill",
        help="备份恢复演练（备份 → 新目录恢复 → 重建索引 → 离线验证）",
        parents=[common],
        allow_abbrev=False,
    )
    drill.add_argument(
        "--backup-base",
        dest="backup_base",
        default=None,
        help=f"备份基目录（默认 {default_backup_base}）",
    )
    drill.add_argument(
        "--keep-restore-dir",
        dest="keep_restore_dir",
        action="store_true",
        help="演练后保留恢复目录供人工查看（默认验证完删除）",
    )

    backup_cmd = sub.add_parser(
        "backup",
        help="一致性备份（R02-T19：写入暂停协调 + SQLite backup API + manifest 哈希；"
        "与 webui 在跑时须先停写入再备份——跨进程并发是已知边界，见报告）",
        parents=[common],
        allow_abbrev=False,
    )
    backup_cmd.add_argument(
        "--dest",
        default=None,
        help="备份目录（默认 ~/Documents/Siftark Backups/siftark-backup-<ts>，绝不覆盖已有目录）",
    )

    restore_check_cmd = sub.add_parser(
        "restore-check",
        help="校验备份目录（R02-T19：integrity / manifest 逐文件 sha / 资源计数 / "
        "旧版本需迁移标注）",
        parents=[common],
        allow_abbrev=False,
    )
    restore_check_cmd.add_argument("backup_dir", help="备份目录（或已恢复出的库根）")

    restore_cmd = sub.add_parser(
        "restore-backup",
        help="把备份恢复到新的空目录（R02-T19：绝不原地恢复真实库；恢复后即跑校验）",
        parents=[common],
        allow_abbrev=False,
    )
    restore_cmd.add_argument("backup_dir", help="备份目录（须是成功备份：有 manifest 无失败标记）")
    restore_cmd.add_argument(
        "--into",
        dest="into_dir",
        required=True,
        help="恢复目标（必须是不存在或空的目录；真实库原地恢复不在本命令范围）",
    )
    restore_cmd.add_argument(
        "--yes",
        action="store_true",
        help="确认执行恢复（不带时只打印将恢复的清单）",
    )

    asr_probe = sub.add_parser(
        "asr-probe",
        help="oMLX ASR 能力探测（模型 ID、时间戳字段、错误码实测）",
        parents=[common],
        allow_abbrev=False,
    )
    asr_probe.add_argument(
        "--transcribe",
        action="store_true",
        help="授权本次探测用 512 字节静音 WAV 实测转写（铁律 1：命令行明示授权；"
        "缺省时转写步被闸门拒绝，只探测模型清单）",
    )

    reindex = sub.add_parser(
        "reindex",
        help="全量构建向量索引（本地 fastembed 模型；需先下载约 1.2 GB "
        "模型权重，之后走本地缓存；索引建好后 search 的向量增强通道才可用）",
        parents=[common],
        allow_abbrev=False,
    )
    reindex.add_argument(
        "--rebuild",
        action="store_true",
        help="先清空旧向量再全量索引（documents 已删除的陈旧向量一并清除；"
        "默认增量 UPSERT，不清理陈旧行）",
    )

    native = sub.add_parser(
        "native", help="Siftark 原生桌面窗口（Rust / GPUI）", parents=[common], allow_abbrev=False
    )
    native.add_argument("--sample", action="store_true", help="在单独的体验库打开本地样例")

    # ------------------------------------------------- 0.12.0 siftark.cli/v1
    ver_cmd = sub.add_parser(
        "version", help="输出 CLI 协议与数据库架构版本", parents=[common], allow_abbrev=False
    )
    ver_cmd.add_argument("--json", action="store_true")

    cap_cmd = sub.add_parser(
        "capabilities", help="列出可用能力与本机就绪状态", parents=[common], allow_abbrev=False
    )
    cap_cmd.add_argument("--domain", default=None)
    cap_cmd.add_argument("--probe-asr", action="store_true")
    cap_cmd.add_argument("--json", action="store_true")
    cap_cmd.add_argument("--stdin-json", action="store_true")

    doc_cmd = sub.add_parser(
        "doctor", help="只读检查资料库与本机转写就绪状态", parents=[common], allow_abbrev=False
    )
    doc_cmd.add_argument("--probe-asr", action="store_true")
    doc_cmd.add_argument("--json", action="store_true")
    doc_cmd.add_argument("--stdin-json", action="store_true")

    res_cmd = sub.add_parser(
        "resources", help="只读资源清单、指代定位与状态检查", parents=[common], allow_abbrev=False
    )
    res_sub = res_cmd.add_subparsers(dest="resources_cmd", required=True)
    res_list = res_sub.add_parser("list", parents=[common], allow_abbrev=False)
    res_list.add_argument("--limit", type=int, default=20)
    res_list.add_argument("--cursor", default=None)
    res_list.add_argument("--json", action="store_true")
    res_list.add_argument("--stdin-json", action="store_true")
    res_resolve = res_sub.add_parser("resolve", parents=[common], allow_abbrev=False)
    res_resolve.add_argument("--query", default="")
    res_resolve.add_argument("--id", default=None)
    res_resolve.add_argument("--capture", default=None)
    res_resolve.add_argument("--native-id", default=None)
    res_resolve.add_argument("--json", action="store_true")
    res_resolve.add_argument("--stdin-json", action="store_true")
    res_inspect = res_sub.add_parser("inspect", parents=[common], allow_abbrev=False)
    res_inspect.add_argument("--id", default=None)
    res_inspect.add_argument("--capture", default=None)
    res_inspect.add_argument("--native-id", default=None)
    res_inspect.add_argument("--probe-provider", action="store_true")
    res_inspect.add_argument("--json", action="store_true")
    res_inspect.add_argument("--stdin-json", action="store_true")

    vid_cmd = sub.add_parser(
        "video", help="视频转写状态与待确认申请", parents=[common], allow_abbrev=False
    )
    vid_sub = vid_cmd.add_subparsers(dest="video_cmd", required=True)
    vid_status = vid_sub.add_parser("status", parents=[common], allow_abbrev=False)
    vid_status.add_argument("--id", default=None)
    vid_status.add_argument("--capture", default=None)
    vid_status.add_argument("--native-id", default=None)
    vid_status.add_argument("--probe-provider", action="store_true")
    vid_status.add_argument("--json", action="store_true")
    vid_status.add_argument("--stdin-json", action="store_true")
    vid_tx = vid_sub.add_parser("transcribe", parents=[common], allow_abbrev=False)
    vid_tx.add_argument("--id", default=None)
    vid_tx.add_argument("--capture", default=None)
    vid_tx.add_argument("--keep-audio", action="store_true")
    vid_tx.add_argument("--request", action="store_true")
    vid_tx.add_argument("--idempotency-key", default=None)
    vid_tx.add_argument("--json", action="store_true")
    vid_tx.add_argument("--stdin-json", action="store_true")

    act_cmd = sub.add_parser(
        "actions", help="查询待确认或进行中的动作请求", parents=[common], allow_abbrev=False
    )
    act_sub = act_cmd.add_subparsers(dest="actions_cmd", required=True)
    act_get = act_sub.add_parser("get", parents=[common], allow_abbrev=False)
    act_get.add_argument("--id", required=True)
    act_get.add_argument("--json", action="store_true")
    act_get.add_argument("--stdin-json", action="store_true")
    act_list = act_sub.add_parser("list", parents=[common], allow_abbrev=False)
    act_list.add_argument("--resource-id", default=None)
    act_list.add_argument("--state", action="append", default=None)
    act_list.add_argument("--limit", type=int, default=20)
    act_list.add_argument("--json", action="store_true")
    act_list.add_argument("--stdin-json", action="store_true")

    job_cmd = sub.add_parser("jobs", help="查询后台任务状态", parents=[common], allow_abbrev=False)
    job_sub = job_cmd.add_subparsers(dest="jobs_cmd", required=True)
    job_get = job_sub.add_parser("get", parents=[common], allow_abbrev=False)
    job_get.add_argument("--id", required=True)
    job_get.add_argument("--json", action="store_true")
    job_get.add_argument("--stdin-json", action="store_true")
    job_list = job_sub.add_parser("list", parents=[common], allow_abbrev=False)
    job_list.add_argument("--resource-id", default=None)
    job_list.add_argument("--kind", default=None)
    job_list.add_argument("--state", default=None)
    job_list.add_argument("--limit", type=int, default=20)
    job_list.add_argument("--json", action="store_true")
    job_list.add_argument("--stdin-json", action="store_true")

    docs_cmd = sub.add_parser(
        "documents", help="按版本分页读取正文块", parents=[common], allow_abbrev=False
    )
    docs_sub = docs_cmd.add_subparsers(dest="documents_cmd", required=True)
    docs_read = docs_sub.add_parser("read", parents=[common], allow_abbrev=False)
    docs_read.add_argument("--id", default=None)
    docs_read.add_argument("--capture", default=None)
    docs_read.add_argument("--cursor", default=None)
    docs_read.add_argument("--limit", type=int, default=20)
    docs_read.add_argument("--json", action="store_true")
    docs_read.add_argument("--stdin-json", action="store_true")

    mcp_cmd = sub.add_parser(
        "mcp", help="MCP stdio 服务与客户端配置生成", parents=[common], allow_abbrev=False
    )
    mcp_sub = mcp_cmd.add_subparsers(dest="mcp_cmd", required=True)
    mcp_sub.add_parser("serve", parents=[common], allow_abbrev=False)
    mcp_cfg = mcp_sub.add_parser(
        "config",
        help="输出 Claude Desktop / Claude Code / Cursor / Codex 可直接粘贴的 MCP 配置",
        parents=[common],
        allow_abbrev=False,
    )
    mcp_cfg.add_argument(
        "--client",
        choices=["claude_desktop", "claude_code", "cursor", "codex"],
        default=None,
        help="仅输出指定客户端的配置片段",
    )
    mcp_cfg.add_argument("--json", action="store_true", help="输出结构化 JSON")

    emb_cmd = sub.add_parser(
        "embeddings",
        help="本地语义检索模型状态与按需下载",
        parents=[common],
        allow_abbrev=False,
    )
    emb_sub = emb_cmd.add_subparsers(dest="embeddings_cmd", required=True)
    emb_status = emb_sub.add_parser("status", parents=[common], allow_abbrev=False)
    emb_status.add_argument("--json", action="store_true")
    emb_dl = emb_sub.add_parser("download", parents=[common], allow_abbrev=False)
    emb_dl.add_argument("--json", action="store_true")
    emb_reindex = emb_sub.add_parser(
        "reindex",
        help="重建本地向量索引（等价于 siftark reindex）",
        parents=[common],
        allow_abbrev=False,
    )
    emb_reindex.add_argument(
        "--rebuild",
        action="store_true",
        help="先清空旧向量再全量索引（清除已删文档的陈旧向量）",
    )

    worker_cmd = sub.add_parser(
        "worker", help="运行阶段与可选 ASR 后台任务执行器", parents=[common], allow_abbrev=False
    )
    worker_cmd.add_argument("--once", action="store_true")
    worker_cmd.add_argument("--kinds", default="summarize,translate,index")
    worker_cmd.add_argument("--include-asr", action="store_true")
    worker_cmd.add_argument("--limit", type=int, default=8)
    worker_cmd.add_argument("--poll-interval", type=float, default=2.0)
    return parser


# ---------------------------------------------------------------------------
# 子命令输出（中文人读文本；状态文案复用 service 层）
# ---------------------------------------------------------------------------


def _cmd_init(cfg: LibraryConfig) -> int:
    from siftark.service.user_config import load_user_config

    try:
        report = _get_init_library()(cfg)
    except PermissionError as exc:
        print(
            f"错误：没有权限在 {cfg.library_root} 初始化资料库（{exc.strerror or exc}）。",
            file=sys.stderr,
        )
        return 1
    user_cfg = load_user_config()
    if report.changed:
        created = "、".join(report.created_dirs) if report.created_dirs else "无"
        print(f"库根就绪: {report.library_root}")
        print(f"  新建目录: {created}")
        print(f"  policy.json: {'已生成默认政策' if report.policy_created else '已存在，未改动'}")
        print(f"  catalog.sqlite: {'已创建' if report.catalog_created else '已存在，未改动'}")
    else:
        print(f"库根已就绪（幂等，本次零变化）: {report.library_root}")
    print(f"  配置文件: {user_cfg.config_path}")
    print(f"  凭证目录: {user_cfg.secrets_dir}")
    print(
        "下一步: 运行 `siftark doctor` 检查环境，`siftark capture <url>` 收藏链接，"
        "或 `siftark mcp config` 获取 AI 客户端配置。"
    )
    return 0


def _cmd_capture(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    if args.intent == "site_entry":
        # R03-T18：网站入口（metadata_only，不抓取）
        saved = service.save_site(args.url, note=args.note)
        print(f"resource_id: {saved.resource_id}")
        print("状态: completed（网站入口已登记，不抓取整站）")
        print("已存在（未重复登记）" if saved.reused else "")
        return 0
    level = args.requested_level
    if level is None and args.intent in ("page", "report"):
        level = args.intent
    result = service.capture_url(args.url, note=args.note, requested_level=level)
    print(f"job_id: {result.job_id}")
    print(f"resource_id: {result.resource_id}")
    print(f"状态: {result.state}")
    print(f"下一步: {result.next_action}")
    if args.intent == "report":
        print("保存意图: report（时点报告；新快照走 refetch）")
    if result.duplicate:
        print("（重复提交：以上为该资源活跃 job 的真实进度）")
    return 0


def _cmd_set_intent(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    try:
        value = service.set_save_intent(args.resource_id, args.intent)
    except LookupError as exc:
        print(f"失败: {exc}")
        return 1
    except ValueError as exc:
        print(f"失败: {exc}")
        return 2
    print(f"保存意图: {value}")
    return 0


def _cmd_export(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """选定资料脱敏输出（R03-T21）：build_bundle + render_markdown 落盘。

    topic 形态注入 topics.topic_resource_ids 解析器（T20 已并线；闭包只
    转调不含 SQL）。失败如实报错退出（铁律 6）。
    """
    from siftark.export import build_bundle, render_markdown
    from siftark.export.selection import ExportScope
    from siftark.service import topics as topics_mod

    service = _get_clip_service()(cfg, transport=TRANSPORT)
    resources = [s for s in (args.resources or "").split(",") if s.strip()]
    captures = [s for s in (args.captures or "").split(",") if s.strip()]
    with service.catalog_connection() as conn:
        resolver = None
        if args.topic:

            def resolver(tid: str, _conn=conn) -> tuple[str, ...]:  # type: ignore[misc]
                return topics_mod.topic_resource_ids(_conn, tid)

        scope = ExportScope(
            resource_ids=resources or None,
            capture_ids=captures or None,
            topic_id=args.topic,
            topic_resolver=resolver,
        )
        try:
            bundle = build_bundle(
                conn,
                scope,
                library_root=cfg.library_root,
                include_blocks=args.blocks,
                cite_blocks=args.cite,
                copy_local=args.copy_local,
                copy_target=args.out,
            )
        except (ValueError, LookupError) as exc:
            print(f"导出失败: {exc}")
            return 2
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "bundle.json"
    md_path = out_dir / "bundle.md"
    json_path.write_text(
        json.dumps(bundle.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(render_markdown(bundle), encoding="utf-8")
    n_missing = len(bundle.missing_report)
    print(f"条目: {bundle.scope.count}")
    print(f"输出: {json_path}")
    print(f"      {md_path}")
    if n_missing:
        print(f"缺失报告: {n_missing} 条（见 bundle.json missing_report）")
    return 0


def _cmd_import_file(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    result = service.import_manual_file(args.file, args.url, note=args.note)
    print(f"job_id: {result.job_id}")
    print(f"resource_id: {result.resource_id}")
    print(f"状态: {result.state}")
    print(f"下一步: {result.next_action}")
    if result.duplicate:
        print("（资源已存在：本次导入建立了新 capture，未覆盖旧资料包）")
    return 0


def _cmd_import_video(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    result = service.import_video_file(args.file, args.url, note=args.note, platform=args.platform)
    print(f"job_id: {result.job_id}")
    print(f"resource_id: {result.resource_id}")
    print(f"状态: {result.state}")
    print(f"下一步: {result.next_action}")
    if result.duplicate:
        print("（资源已存在：本次导入建立了新 capture，未覆盖旧资料包）")
    if result.note:
        print(f"说明: {result.note}")
    print("原文件未移动，已复制入 cache；深读授权后自动转写（P2-A）")
    return 0


def _cmd_status(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg)
    status: StatusResult = service.get_status(resource_id=args.resource_id, job_id=args.job_id)
    print(f"resource_id: {status.resource_id}")
    print(f"活跃 job: {status.job_id}")
    print(f"状态: {status.state}")
    coverage = status.coverage or "尚无 capture（未抓到内容）"
    print(f"覆盖度: {coverage}")
    missing = (
        "无记录"
        if status.missing is None
        else ("无" if not status.missing else "、".join(status.missing))
    )
    print(f"缺失: {missing}")
    print(f"错误类别: {status.last_error_category or '-'}")
    print(f"下一步: {status.next_action}")
    return 0


def _cmd_approve(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg)
    scopes = [part.strip() for part in args.scopes.split(",") if part.strip()]
    result = service.approve(
        args.resource_id,
        scopes,
        keep_media=args.keep_media,
        channel="cli",
        capture_id=getattr(args, "capture_id", None),
    )
    print(f"job_id: {result.job_id}")
    print(f"权限快照: {result.permissions_snapshot}")
    print(f"keep_media: {result.keep_media}")
    print(f"状态: {result.status}")
    if result.request_id:
        print(f"请求 ID: {result.request_id}")
    print(f"说明: {result.note}")
    print(f"下一步: {result.next_action}")
    return 0


def _cmd_approve_request(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R03-T15：裁决 MCP 通道发起的待确认授权请求（人类通道）。

    approve = 落批准记录 + 合并权限快照（该 scope 即刻生效）；
    deny = 落拒绝记录，快照不动。
    """
    service = _get_clip_service()(cfg)
    record, merged = service.decide_approval_request(
        args.request_id,
        approve=not args.deny,
        decided_by="cli",
        note=args.note,
    )
    if merged is not None:
        print(f"已批准并合并权限快照: {merged.permissions_snapshot}")
    else:
        print("已拒绝（权限快照不变）")
    print(
        f"请求 {record.request_id[:8]}… 资源 {record.resource_id[:8]}… "
        f"scopes={record.scopes} 状态={record.status}"
    )
    return 0


def _cmd_approvals(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R03-T15：列出授权请求（缺省 pending；--all 全部）。"""

    service = _get_clip_service()(cfg)
    with service.catalog_connection() as conn:
        sql = "SELECT request_id, resource_id, scopes, requested_by, status, created_at, decided_at, decided_by, note FROM approval_requests"  # noqa: E501
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
    if not args.all:
        rows = [r for r in rows if r["status"] == "pending"]
    if not rows:
        print("（无授权请求）" if args.all else "（无待确认请求）")
        return 0
    for r in rows:
        head = r["request_id"][:8]
        state = r["status"] + (f"（by {r['decided_by']}）" if r["decided_by"] else "")
        print(
            f"{head}… 资源 {r['resource_id'][:8]}… scopes={r['scopes']} "
            f"发起={r['requested_by']} 状态={state} note={r['note'] or '-'}"
        )
    return 0


def _cmd_deep_read(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.asr import AsrError
    from siftark.policy import PermissionDenied
    from siftark.service import next_action_text

    service = _get_clip_service()(cfg, transport=TRANSPORT)
    try:
        result = service.deep_read(args.resource_id)
    except (AsrError, PermissionDenied) as exc:
        # 两类异常都已脱敏（AsrError 只含类别/状态码；PermissionDenied 只含
        # scope 与 reason），可直接给人读输出
        print(f"错误：深读无法进行（{exc}）", file=sys.stderr)
        return 1
    print(f"状态: {result.state}")
    print(f"覆盖度: {result.coverage_mode or '-'}")
    missing = "无" if not result.missing else "、".join(result.missing)
    print(f"缺失: {missing}")
    if result.error_category:
        print(f"错误类别: {result.error_category}")
    print(f"documents 行数: {result.documents_n}")
    for path in result.transcript_artifacts:
        print(f"转写产物: {path}")
    print(f"下一步: {next_action_text(result.state, result.error_category)}")
    # completed=0；needs_file/retryable 等旁路态=1（需用户动作，非静默成功）
    return 0 if result.state == "completed" else 1


def _cmd_vision_sample(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-S02：授权视觉抽帧入库（未授权→如实退出码 1 + approve 提示）。"""
    from siftark.policy import PermissionDenied
    from siftark.service import next_action_text
    from siftark.vision.provider import VisionError
    from siftark.vision.sample import UniformStrategy

    strategy = UniformStrategy(n_frames=args.n_frames) if args.n_frames else None
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    try:
        result = service.vision_sample(args.resource_id, strategy=strategy)
    except VisionError as exc:
        # 脱敏异常（policy.llm 未配云端/端点被拒），可直接给人读
        print(f"错误：视觉 provider 不可用（{exc}）", file=sys.stderr)
        return 1
    except PermissionDenied as exc:
        print(
            f"错误：视觉抽帧未授权（{exc}）。\n"
            f"先授权：siftark approve --resource {args.resource_id} --scopes vision"
            "（云端图片模态还需 policy 的 cloud_processing 默认授权或逐次批准）",
            file=sys.stderr,
        )
        return 1
    print(f"job_id: {result.job_id}")
    print(f"状态: {result.state}")
    print(f"抽样口径: {result.strategy_desc}")
    print(f"帧数: {result.frames_n}（图像证据入库 {len(result.frame_artifacts)} 个）")
    print(f"OCR documents 行数: {result.ocr_documents_n}")
    for t_ms in result.frame_times_ms:
        print(f"  帧时刻: {t_ms} ms")
    for path in result.frame_artifacts:
        print(f"  帧资产: {path}")
    if result.missing:
        print(f"部分失败（如实标注）: {'、'.join(result.missing)}")
    if result.error_category:
        print(f"错误类别: {result.error_category}")
    print(f"下一步: {next_action_text(result.state, result.error_category)}")
    # completed=0；needs_file/retryable_failure 等旁路态=1（需用户动作，非静默成功）
    return 0 if result.state == "completed" else 1


def _cmd_run_stages(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T10：执行 queued 阶段 job（summarize 经 regenerate 幂等、index 增量）。"""
    from siftark.search.embedder_factory import lazy_embedder
    from siftark.service.stages import run_due_stages

    service = _get_clip_service()(cfg, embedder=lazy_embedder())
    kwargs = {"limit": args.limit} if args.limit else {}
    events = run_due_stages(service, **kwargs)
    if not events:
        print("无待执行阶段任务")
        return 0
    for evt in events:
        print(f"{evt.kind} {evt.outcome} job={evt.job_id}")
    failed = [e for e in events if e.outcome == "failed"]
    return 1 if failed else 0


def _cmd_retry(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T08 retry：对最新失败尝试重试；信封非 accepted 退出码 1。"""
    service = _get_clip_service()(cfg)
    result = service.retry_resource(args.resource_id)
    print(f"action_status: {result.action_status.value}")
    print(result.message)
    if result.next_action:
        print(f"下一步: {result.next_action}")
    return 0 if result.action_status.value == "accepted" else 1


def _cmd_refetch(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T08 refetch：同资源新 capture（旧版本不动）。"""
    service = _get_clip_service()(cfg)
    result = service.refetch(args.resource_id)
    print(f"action_status: {result.action_status.value}")
    print(result.message)
    if result.next_action:
        print(f"下一步: {result.next_action}")
    return 0 if result.action_status.value == "accepted" else 1


def _cmd_backfill_sites(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T14：sites.md 幂等回填（只读 md 与快照，不移动不重写）。"""
    from siftark.backfill.sites import backfill_sites_report
    from siftark.catalog import connect as catalog_connect

    sites_md = Path(cfg.library_root) / "sites.md"
    if not sites_md.is_file():
        print(f"未找到 {sites_md}（无可回填的网站索引）")
        return 0
    text = sites_md.read_text(encoding="utf-8")
    conn = catalog_connect(cfg.catalog_path)
    try:
        report = backfill_sites_report(
            conn, text, library_root=Path(cfg.library_root), apply=not args.dry_run
        )
    finally:
        conn.close()
    mode = "dry-run" if args.dry_run else "已登记"
    print(
        f"sites.md 回填（{mode}）：共 {report.total} 条 = "
        f"新建 {len(report.created)} · 复用 {len(report.reused)} · 失败 {len(report.failures)}"
    )
    for item in report.created:
        mark = "将新建" if args.dry_run else "已新建"
        print(f"  [+] {item.title} -> {item.resource_id}（{mark}）")
    for item in report.reused:
        print(f"  [=] {item.title} -> {item.resource_id}（已存在，复用）")
    for failure in report.failures:
        print(f"  [!] {failure.title}：{failure.reason}")
    return 0 if not report.failures else 1


def _cmd_check_link(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T18：手动链接检查（HEAD/GET-headers；只写 link_checks 一行）。"""
    from siftark.service.linkcheck import (
        NoRegisteredUrl as LinkcheckNoUrl,
    )
    from siftark.service.linkcheck import (
        UnknownResource as LinkcheckUnknown,
    )
    from siftark.service.linkcheck import (
        check_link,
    )

    service = _get_clip_service()(cfg, transport=TRANSPORT)
    try:
        result = check_link(service, args.resource_id)
    except LinkcheckUnknown:
        print("错误：资源不存在", file=sys.stderr)
        return 1
    except LinkcheckNoUrl:
        print("错误：该资源没有可检查的已登记 URL（如无来源链的纯导入件）", file=sys.stderr)
        return 1
    if result.status_class == "cooldown":
        print(f"类别: cooldown（{result.cooldown_remaining}s 内已检查过，本次未发请求）")
        print(f"最近检查: {result.checked_at}")
        return 0
    print(f"类别: {result.status_class}")
    if result.status_code is not None:
        print(f"状态码: {result.status_code}")
    print(f"方法: {result.method}")
    if result.final_url:
        print(f"final_url: {result.final_url}")
    if result.note:
        print(f"说明: {result.note}")
    print(f"检查时间: {result.checked_at}")
    return 0


def _cmd_summarize(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.policy import PermissionDenied
    from siftark.summarize import LlmError

    service = _get_clip_service()(cfg)
    if getattr(args, "fresh", False):
        # R02-T08：fresh=对选定 capture 受控代际重采样（绕过失败缓存一次）
        from siftark.service.capture_select import select_capture

        with service._session() as (conn, _q):  # noqa: SLF001 — CLI 与 service 同包语境
            try:
                selected = select_capture(
                    conn, args.resource_id, None, library_root=cfg.library_root
                )
            except Exception:
                selected = None
        if selected is None:
            print("错误：资源不存在或无 capture", file=sys.stderr)
            return 1
        result = service.regenerate_summary(selected.capture_id, fresh=True)
        print(f"action_status: {result.action_status.value}")
        print(result.message)
        if result.next_action:
            print(f"下一步: {result.next_action}")
        outcome = result.summary_outcome
        ok = result.action_status.value == "accepted" and (outcome is None or outcome.ok)
        return 0 if ok else 1
    # 摘要 provider 由 policy 决定（P09：llm 块配了 deepseek → 云端，orchestrator
    # 按类型包 cloud_processing 快照；缺块 → 本地 oMLX）。LLM_TRANSPORT=测试注入口
    from siftark.summarize import default_llm_provider

    try:
        provider = default_llm_provider(service.policy, transport=LLM_TRANSPORT)
        result = service.summarize(args.resource_id, provider=provider)
    except LlmError as exc:
        # 脱敏异常（端点不在白名单 fail-closed / key 问题），可直接给人读
        print(f"错误：摘要模型不可用（{exc}）", file=sys.stderr)
        return 1
    except PermissionDenied as exc:
        # 云端 provider 未获 cloud_processing 授权（policy permissions_default）
        print(f"错误：云端摘要未授权（{exc}）", file=sys.stderr)
        return 1
    o = result.outcome
    print(f"resource_id: {result.resource_id}")
    if o.ok:
        print(f"摘要已入库: {o.summary_path}")
        print(f"引用校验: {o.citations_valid}/{o.citations_total} 全部映射回原始 span")
        print(f"prompt 版本: {o.prompt_version}  模型: {o.model_revision or '-'}")
        if o.number_warnings:
            joined = "、".join(o.number_warnings)
            print(f"数字抽查警示（未在原文出现，疑似换算/概括）: {joined}")
        print(f"下一步: {result.next_action}")
        return 0
    # 失败也是诚实输出（铁律 6）：作废原因 + 失败引用明细
    if o.error_category == "citation_failed":
        print(f"摘要作废（引用校验未过）: {o.citations_valid}/{o.citations_total} 处引用有效")
        print("失败明细:")
        for failure in o.citation_failures:
            print(f"  - {failure}")
    else:
        print(f"摘要未生成: 类别={o.error_category}")
    print(f"下一步: {result.next_action}")
    return 1


def _cmd_search(args: argparse.Namespace, cfg: LibraryConfig, *, read_only: bool = False) -> int:
    if read_only:
        import sqlite3
        from contextlib import closing

        from siftark.export.public_text import sanitize_urls_in_text
        from siftark.search.retrieval import search_scoped
        from siftark.search.scope import scope_from_legacy

        if not cfg.catalog_path.is_file():
            print(f"错误：资料库不存在: {cfg.catalog_path}", file=sys.stderr)
            return 1
        ro_uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
        filters = {
            key: value
            for key, value in (
                ("platform", args.platform),
                ("content_type", args.content_type),
            )
            if value is not None
        }
        with closing(sqlite3.connect(ro_uri, uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            outcome = search_scoped(
                conn,
                args.query,
                scope_from_legacy(filters or None),
            )
        print(f"命中 {len(outcome.hits)} 段（总命中 {outcome.total}；mode={outcome.mode}）")
        for index, hit in enumerate(outcome.hits, start=1):
            raw_title = sanitize_urls_in_text(hit.title, cfg.library_root) if hit.title else ""
            title = raw_title or "(无标题)"
            snippet = sanitize_urls_in_text(hit.snippet, cfg.library_root)
            print(f"{index}. {title}  [{hit.resource_id}]")
            print(f"   doc_id={hit.doc_id}")
            print(f"   片段: {snippet}")
        return 0
    from siftark.export.public_text import sanitize_urls_in_text

    service = _get_clip_service()(cfg, embedder=_load_embedder())
    filters = {
        key: value
        for key, value in (
            ("platform", args.platform),
            ("content_type", args.content_type),
        )
        if value is not None
    }
    outcome: SearchOutcome = service.search(args.query, filters or None)
    print(f"命中 {len(outcome.hits)} 段（总命中 {outcome.total}；mode={outcome.mode or '-'}）")
    for index, hit in enumerate(outcome.hits, start=1):
        raw_title = sanitize_urls_in_text(hit.title, cfg.library_root) if hit.title else ""
        title = raw_title or "(无标题)"
        snippet = sanitize_urls_in_text(hit.snippet, cfg.library_root)
        print(f"{index}. {title}  [{hit.resource_id}] 平台覆盖={hit.coverage or '-'}")
        print(f"   doc_id={hit.doc_id}")
        print(f"   片段: {snippet}")
    return 0


def _cmd_repair_images(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    import sqlite3
    from contextlib import closing

    from siftark.catalog import MIGRATIONS, current_version
    from siftark.plugins import iter_platform_plugins
    from siftark.service.article_repair import (
        preview_image_repair,
        repair_article_images,
    )

    repair_platforms = ["web", *(p.id for p in iter_platform_plugins() if p.repair_saved_html)]
    placeholders = ",".join("?" for _ in repair_platforms)
    if args.dry_run:
        if not cfg.catalog_path.is_file():
            print(f"错误：资料库不存在: {cfg.catalog_path}", file=sys.stderr)
            return 1
        uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn:
            conn.row_factory = sqlite3.Row
            if current_version(conn) != max(MIGRATIONS):
                print("错误：资料库版本不匹配，无法只读预览。", file=sys.stderr)
                return 1
            if args.resource_id:
                rids = [args.resource_id]
            else:
                rids = [
                    row[0]
                    for row in conn.execute(
                        f"""SELECT r.resource_id FROM resources r
                           LEFT JOIN resource_user_state s USING(resource_id)
                           WHERE r.platform IN ({placeholders}) AND s.removed_at IS NULL
                           ORDER BY r.created_at, r.resource_id""",
                        repair_platforms,
                    ).fetchall()
                ]
            previews = [preview_image_repair(conn, cfg.library_root, rid) for rid in rids]
        candidates = [p for p in previews if p.can_repair]
        for p in previews:
            if p.can_repair or args.resource_id:
                print(
                    f"{p.resource_id} ({p.platform}) discovered={p.discovered_images} "
                    f"saved={p.saved_images} missing={p.missing_images} "
                    f"can_repair={p.can_repair} reason={p.reason or '-'}"
                )
        print(f"可补图资源：{len(candidates)} / {len(previews)}")
        return 0

    service = _get_clip_service()(cfg)
    with service.catalog_connection() as conn:
        if args.resource_id:
            rids = [args.resource_id]
        else:
            rids = [
                row[0]
                for row in conn.execute(
                    f"""SELECT r.resource_id FROM resources r
                       LEFT JOIN resource_user_state s USING(resource_id)
                       WHERE r.platform IN ({placeholders}) AND s.removed_at IS NULL
                       ORDER BY r.created_at, r.resource_id""",
                    repair_platforms,
                ).fetchall()
            ]
        previews = [preview_image_repair(conn, cfg.library_root, rid) for rid in rids]
    candidates = [p for p in previews if p.can_repair]
    for p in candidates:
        outcome = repair_article_images(service, p.resource_id, expected_capture_id=p.capture_id)
        print(f"{p.resource_id}: {outcome.status} — {outcome.message}")
    return 0


def _cmd_read(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    service = _get_clip_service()(cfg)
    span: SpanResult | None = service.read_span(args.doc_id)
    if span is None:
        print(f"错误：doc_id 不存在: {args.doc_id}", file=sys.stderr)
        return 1
    print(f"doc_id: {span.doc_id}")
    print(f"resource_id: {span.resource_id}")
    print(f"capture_id: {span.capture_id}")
    if span.ord is not None:
        print(f"段落序: {span.ord}")
    if span.start_ms is not None:
        print(f"起始时间: {span.start_ms} ms")
    print(
        f"provenance: adapter={span.provenance.get('adapter')} "
        f"adapter_revision={span.provenance.get('adapter_revision')}"
    )
    print("正文:")
    print(span.text)
    return 0


def _load_embedder():
    """惰性嵌入工厂（R02-T07：进程级单例，CLI/桌面/浏览器三入口共用）。

    构造零模型成本（不 import fastembed，权重首查才加载，离线钉定不下载）；
    失败返回 None——检索自动降级纯关键词，原因可查
    （siftark.search.embedder_factory.embedder_status）。
    """
    from siftark.search.embedder_factory import lazy_embedder

    return lazy_embedder()


def _cmd_ask(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """引用式问答（P3-5）：answer_md + 证据列表（[N] 定位元数据 + 前 100 字摘要）。"""
    from siftark.export.public_text import sanitize_urls_in_text
    from siftark.qa import position_label

    service = _get_clip_service()(cfg, embedder=_load_embedder())
    outcome: AskOutcome = service.ask(args.question, llm=ASK_LLM)
    print(f"问题: {sanitize_urls_in_text(outcome.question, cfg.library_root)}")
    if outcome.answer_md is not None:
        print()
        print(sanitize_urls_in_text(outcome.answer_md, cfg.library_root))
    else:
        reason = (
            f"（未生成回答：{outcome.error_category}）"
            if outcome.error_category
            else "（未生成回答）"
        )
        print(reason)
    print()
    print(f"证据（{len(outcome.evidence)} 条）：")
    for number, span in enumerate(outcome.evidence, start=1):
        title = sanitize_urls_in_text(span.title, cfg.library_root) if span.title else ""
        title = title or "(无标题)"
        snippet = sanitize_urls_in_text(span.text, cfg.library_root)[:100]
        print(
            f"[{number}] {title} 平台={span.platform or '-'} "
            f"位置={position_label(span)} doc_id={span.doc_id}"
        )
        print(f"    {snippet}")
    print(f"下一步: {outcome.next_action}")
    # 未生成回答（零命中/无 LLM/作废/失败）= 1：需用户动作，非静默成功（铁律 6）
    return 0 if outcome.answer_md is not None else 1


def _cmd_snapshot(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.objects import ArtifactExistsError

    service = _get_clip_service()(cfg)
    try:
        result = service.snapshot(
            args.resource_id, chrome_bin=args.chrome_bin, cwebp_bin=args.cwebp_bin
        )
    except ArtifactExistsError:
        # 同日重复快照：CaptureWriter 拒绝同名 artifact（防御与管道
        # already_exists 双防线一致），这里给人读文案而非裸 traceback
        print("错误：同日快照已存在，不覆盖（铁律 4：不覆盖旧快照）", file=sys.stderr)
        return 1
    print(f"resource_id: {result['resource_id']}")
    print(f"capture_id: {result['capture_id']}")
    print(f"路径: {result['path']}")
    print(f"大小: {result['bytes']} 字节")
    if result["downsampled"]:
        print("已降采样：纯无损压缩超过政策红线，已按长边上限等比缩放（条目注明「已降采样」）")
    else:
        print("未降采样：纯无损压缩未超政策红线")
    return 0


def _cmd_report(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    if args.text:
        from siftark.service import text_report

        print(text_report(cfg))
        return 0
    # 默认（P1-T11）：无框架单 HTML 状态报告页 → exports/status.html
    service = _get_clip_service()(cfg)
    path = service.html_report()
    print(f"状态报告页: {path}")
    print("（纯静态离线文件：无脚本、无外链；--text 可输出文本版）")
    return 0


def _cmd_drill(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.drill import DEFAULT_BACKUP_BASE, drill_report_json, run_drill

    base = (
        Path(args.backup_base).expanduser()
        if args.backup_base
        else DEFAULT_BACKUP_BASE.expanduser()
    )
    report = run_drill(cfg.library_root, base, keep_restore_dir=args.keep_restore_dir)
    print(f"演练库根: {cfg.library_root}")
    print(f"备份目录: {report.backup_path if report.backup_path else '-'}（演练后保留）")
    if report.restore_path is None:
        print("恢复目录: -")
    else:
        display = str(report.restore_path)
        if report.restore_path.exists():
            note = "（保留供人工查看）" if args.keep_restore_dir else "（失败现场保留）"
        else:
            note = "（验证完已删除）"
        print(f"恢复目录: {display}{note}")
    for step in report.steps:
        mark = "OK  " if step.ok else "FAIL"
        print(f"[{mark}] {step.name}: {step.detail}")
    print(f"DRILL_REPORT {drill_report_json(report, cfg.library_root)}")
    if not report.all_ok:
        print("演练失败：见上方 FAIL 步骤（失败现场已保留，绝不包装成成功）", file=sys.stderr)
    return 0 if report.all_ok else 1


def _cmd_backup(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T19：一致性备份（写入暂停窗 + SQLite backup API + manifest 哈希）。"""
    from siftark.service import backup as backup_svc
    from siftark.service.user_config import DEFAULT_BACKUP_ROOT, load_user_config

    if not cfg.library_root.is_dir() or not cfg.catalog_path.is_file():
        print(
            f"错误：资料库不存在或缺少 catalog.sqlite: {cfg.library_root}"
            "（backup 不会自动创建空库）",
            file=sys.stderr,
        )
        return 1
    if args.dest:
        dest = Path(args.dest).expanduser()
    else:
        base = (
            load_user_config().backup_root
            if backup_svc.DEFAULT_BACKUP_BASE == DEFAULT_BACKUP_ROOT
            else backup_svc.DEFAULT_BACKUP_BASE.expanduser()
        )
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = base / f"{backup_svc.BACKUP_DIR_PREFIX}{stamp}"
        suffix = 2
        while dest.exists():
            dest = base / f"{backup_svc.BACKUP_DIR_PREFIX}{stamp}-{suffix}"
            suffix += 1
    service = _get_clip_service()(cfg, transport=TRANSPORT)
    print(f"备份到: {dest}")
    print(
        "（写入暂停窗内快照：catalog 用 backup API，文件逐个 sha256 记 manifest；"
        "cache/ 与 policy/ 不进备份）"
    )
    result = backup_svc.create_backup(service, dest)
    if result.ok:
        print(f"备份完成 ✓ {result.files_n} 个文件 · {result.bytes_n} 字节")
        print(f"清单: {result.manifest_path}")
        print("下一步: siftark restore-check 可随时校验该备份")
        return 0
    print(f"备份失败（未留成功标记）: {result.error}", file=sys.stderr)
    print(f"失败现场保留在: {result.dest}（BACKUP-FAILED.txt 说明原因）", file=sys.stderr)
    return 1


def _print_restore_check(check) -> None:
    counts = " ".join(
        f"{name}={value if value is not None else '缺表'}"
        for name, value in sorted(check.counts.items())
    )
    migration = "需启动时迁移（旧版本库，init/首次打开自动升级）" if check.needs_migration else "无"
    print(f"catalog完整性: {'ok' if check.integrity_ok else 'FAIL'}")
    print(f"manifest复核: {'ok' if check.manifest_ok else 'FAIL'}")
    print(f"计数一致: {'ok' if check.counts_match else 'FAIL'}")
    print(f"schema版本: {check.user_version}（{migration}）")
    print(
        f"文件: {check.files_n} 个 · {check.bytes_n} 字节 · 目录内多余文件 {check.extra_files_n} 个"
    )
    print(f"计数: {counts}")
    if check.errors:
        print("错误:")
        for err in check.errors:
            print(f"  - {err}")


def _cmd_restore_check(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T19：校验备份目录（只读，绝不修改目标）。"""
    from siftark.service.backup import restore_check

    check = restore_check(Path(args.backup_dir).expanduser())
    print(f"备份目录: {args.backup_dir}")
    _print_restore_check(check)
    if not check.ok:
        print("校验未通过（如实失败，绝不包装成成功）", file=sys.stderr)
    return 0 if check.ok else 1


def _cmd_restore_backup(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    """R02-T19：恢复到新空目录（--yes 前只打印清单）。"""
    import json

    from siftark.service import backup as backup_svc

    backup_dir = Path(args.backup_dir).expanduser()
    target = Path(args.into_dir).expanduser()
    manifest_path = backup_dir / backup_svc.MANIFEST_NAME
    if not manifest_path.is_file():
        print(
            f"错误：备份缺 {backup_svc.MANIFEST_NAME}（不是 R02-T19 成功备份，拒绝恢复）",
            file=sys.stderr,
        )
        return 1
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"错误：manifest 不可读（{exc}）", file=sys.stderr)
        return 1
    counts = manifest.get("counts") or {}
    if not args.yes:
        print("将恢复以下内容（高影响操作，加 --yes 确认执行）:")
        print(
            f"  备份: {backup_dir}（{manifest.get('created_at', '-')}，"
            f"schema v{manifest.get('schema_version', '?')}）"
        )
        files = manifest.get("files") or {}
        total = sum(
            (item or {}).get("bytes", 0) for item in files.values() if isinstance(item, dict)
        )
        print(f"  文件: {len(files)} 个 · {total} 字节")
        print(f"  计数: {' '.join(f'{k}={v}' for k, v in sorted(counts.items()))}")
        print(f"  恢复到: {target}（必须为空目录；绝不原地恢复真实库）")
        return 1
    try:
        check = backup_svc.restore_backup(backup_dir, target)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print(f"已恢复到: {target}")
    _print_restore_check(check)
    if not check.ok:
        print("恢复完成但校验未通过（现场保留供排查，绝不包装成成功）", file=sys.stderr)
    else:
        print("下一步: 恢复副本可直接离线打开（siftark search --root 指向该目录验证）")
    return 0 if check.ok else 1


def _cmd_reindex(
    args: argparse.Namespace, cfg: LibraryConfig, *, forbid_create: bool = False
) -> int:
    """全量构建向量索引（P3-4）：vecindex.index_all + catalog_meta marker。

    provider 注入遵循 TRANSPORT 模式：``EMBEDDER`` 模块变量（测试注入
    Fake）；生产 None → 显式构造真实 FastembedProvider（需先下载约 1.2 GB 模型
    权重——帮助文本已注明，属真实运行）。marker 落
    catalog_meta（key='vec_index'，值 JSON：model/dim/indexed_at/rows/
    weights——weights 为 provider.weights_digest() 的权重钉定指纹，
    None 记 "unpinned"）。

    v3 降级自愈（Phase 3 审查 I-1）：连接后先过 ``open_vec``（挂扩展 +
    ``IF NOT EXISTS`` 建 vec_docs），无扩展环境迁移过的库在这一步补建
    表并把 ``vec_extension`` marker 修正回 ``ok``——恢复路径不再依赖
    重跑迁移。扩展仍不可用 → VecIndexError（extension_load_failed），
    沿 main 的统一脱敏处理如实失败。
    """
    import sqlite3
    from contextlib import closing

    from siftark.catalog import MIGRATIONS, current_version, init_db
    from siftark.catalog import connect as catalog_connect
    from siftark.search.vecindex import index_all, open_vec

    latest = max(MIGRATIONS)
    if cfg.catalog_path.is_file():
        ro_uri = cfg.catalog_path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(ro_uri, uri=True, timeout=3)) as ro_conn:
                ver = current_version(ro_conn)
        except sqlite3.DatabaseError:
            print(
                f"错误（corrupt_catalog）：无法读取资料库索引 {cfg.catalog_path}（可能已损坏）。",
                file=sys.stderr,
            )
            return 1
        if ver != latest:
            print(
                f"错误（schema_upgrade_required）：资料库架构版本为 v{ver}，"
                f"当前命令需要 v{latest}。reindex 不会隐式迁移资料库；"
                "请先在 Siftark 桌面端确认备份并升级，或运行 siftark init 完成显式升级。",
                file=sys.stderr,
            )
            return 1
    elif forbid_create:
        print(
            f"错误（catalog_missing）：资料库不存在或缺少 catalog.sqlite: {cfg.library_root}",
            file=sys.stderr,
        )
        return 1
    else:
        _get_init_library()(cfg)
    conn = (
        catalog_connect(cfg.catalog_path)
        if cfg.catalog_path.exists()
        else init_db(cfg.catalog_path)
    )
    try:
        degraded = None
        marker_row = conn.execute(
            "SELECT value FROM catalog_meta WHERE key = 'vec_extension'"
        ).fetchone()
        if marker_row is not None and marker_row["value"] == "unavailable":
            degraded = True
        # 自愈挂扩展 + 建表（v3 迁移时无扩展跳过过的库在此补建）
        open_vec(conn)
        if degraded:
            conn.execute(
                "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES ('vec_extension', 'ok')"
            )
            conn.commit()
            print("自愈: vec_docs 已补建，vec_extension marker 修正为 ok")
        if EMBEDDER is not None:
            provider = EMBEDDER
        else:
            # 生产路径权重钉定：HF_HUB_OFFLINE 必须在 fastembed 首次导入
            # （caps/embed_texts 内懒导入）之前生效——huggingface_hub 在
            # import 时冻结该开关（实测 1.33.0）；本 CLI 进程的 import 链
            # 不提前触碰 fastembed，故此处 setdefault 即可钉定全程。
            os.environ.setdefault("HF_HUB_OFFLINE", HF_HUB_OFFLINE_DEFAULT)
            if FastembedProvider is None:
                from siftark.search.embeddings import FastembedProvider as _FastembedProvider

                provider = _FastembedProvider()
            else:
                provider = FastembedProvider()
        caps = provider.caps()  # 离线能力声明（marker 元数据；不触发模型加载）
        start = time.perf_counter()
        rows = index_all(conn, provider, rebuild=args.rebuild)
        elapsed = time.perf_counter() - start
        digest = provider.weights_digest()  # 索引完成后权重指纹已定格
        marker = {
            "model": caps.model_name,
            "dim": caps.dim,
            "indexed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "rows": rows,
            "weights": digest if digest is not None else "unpinned",
        }
        conn.execute(
            "INSERT OR REPLACE INTO catalog_meta (key, value) VALUES ('vec_index', ?)",
            (json.dumps(marker, ensure_ascii=False),),
        )
        conn.commit()
    finally:
        conn.close()
    print(f"索引行数: {rows}（documents 里 strip 后非空的文本全量入 vec_docs）")
    print(f"耗时: {elapsed:.1f}s")
    print(f"模型: {caps.model_name}（provider={caps.provider_name}，dim={caps.dim}）")
    print(f"权重钉定: {json.dumps(marker['weights'], ensure_ascii=False)}")
    print(f"marker: catalog_meta.vec_index = {json.dumps(marker, ensure_ascii=False)}")
    if args.rebuild:
        print("（rebuild：旧向量已全量清除后重建）")
    print("下一步：search 的向量增强需调用方注入 embedder（P3-5 决定实际暴露面）")
    return 0


def _cmd_mcp_config(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.application.mcp_config import build_mcp_config

    payload = build_mcp_config(cfg.library_root)
    if args.client:
        payload = {
            **payload,
            "clients": [c for c in payload["clients"] if c["id"] == args.client],
        }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"Library Root: {payload['library_root']}")
    print(f"MCP Command:  {payload['command']}")
    for client in payload["clients"]:
        print(f"\n=== {client['name']} ({client['path_hint']}) ===")
        print(client["snippet"])
    return 0


def _validate_hf_endpoint(
    cfg: LibraryConfig,
    *,
    resolver: Callable[[str], Sequence[str]] | None = None,
) -> None:
    """Validate optional ``HF_ENDPOINT`` env var against ``NetworkGuard(..., FETCH_EXTERNAL)``."""
    raw = os.environ.get("HF_ENDPOINT", "").strip()
    if not raw:
        return
    from urllib.parse import urlsplit

    from siftark.policy.default import default_policy_dict
    from siftark.policy.engine import Policy, PolicyLoadError, load_policy
    from siftark.policy.network import FETCH_EXTERNAL, NetworkForbidden, NetworkGuard

    try:
        parts = urlsplit(raw)
    except ValueError:
        raise NetworkForbidden("invalid_target", raw) from None
    if parts.username is not None or parts.password is not None:
        raise NetworkForbidden("invalid_target", raw)
    try:
        policy = load_policy(cfg.policy_path) if cfg.policy_path.is_file() else None
    except PolicyLoadError:
        policy = None
    if policy is None:
        policy = Policy.from_dict(default_policy_dict())
    NetworkGuard(policy, resolver=resolver).check_url(raw, FETCH_EXTERNAL)


def _cmd_embeddings(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.policy.network import NetworkForbidden
    from siftark.search.embeddings import download_embeddings, embedding_cache_status

    if args.embeddings_cmd == "download":
        try:
            _validate_hf_endpoint(cfg)
        except NetworkForbidden as exc:
            print(
                f"错误：HF_ENDPOINT 被网络策略拒绝（{exc.category}），已中止模型下载。",
                file=sys.stderr,
            )
            return 1
        except OSError as exc:
            print(
                f"错误：无法解析 HF_ENDPOINT（{type(exc).__name__}），已中止模型下载。",
                file=sys.stderr,
            )
            return 1
        data = download_embeddings()
    else:
        data = embedding_cache_status()
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    state = "installed" if data["installed"] else "missing (FTS5-only)"
    print(f"Model:    {data['model']} ({data['repo']}@{data['revision'][:12]})")
    print(f"Status:   {state} — {data['mode']}")
    print(f"Cache:    {data['path']} ({data['size_mb']:.1f} MB)")
    print(data["message"])
    return 0


def _cmd_doctor_human(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    import sqlite3

    from siftark.cli.machine import _ro_doctor

    try:
        data = _ro_doctor(cfg, probe_asr=bool(getattr(args, "probe_asr", False)))
    except sqlite3.DatabaseError:
        print(
            f"错误：无法读取资料库索引 {cfg.catalog_path}（可能已损坏）。",
            file=sys.stderr,
        )
        return 1
    env = data["environment"]
    emb = env["embeddings"]
    lic = data["license"]
    print(f"Library Root: {data['library_root']}")
    print(f"Config Path:  {data['config_path']}")
    print(f"Secrets Dir:  {data['secrets_dir']}")
    print(f"Backup Root:  {data['backup_root']}")
    print(f"Platform:     {data['platform']}")
    print(
        f"Catalog:      {'ok' if data['schema_ok'] else 'missing/mismatch'} "
        f"(schema={data['schema_version']}, expected={data['expected_schema_version']})"
    )
    print(f"Policy:       {'ok' if data['policy_ok'] else 'missing/invalid'}")
    print(f"License:      {lic['tier']} ({lic['edition']})")
    print(f"Python:       {env['python']}")
    print(f"yt-dlp:       {env['yt_dlp'] or 'not found'}")
    print(f"ffmpeg:       {env['ffmpeg'] or 'not found'}")
    print(f"cwebp:        {env['cwebp'] or 'not found'}")
    print(
        f"Embeddings:   {emb['mode']} ({'installed' if emb['installed'] else 'not downloaded'}, "
        f"{emb['path']})"
    )
    hosts = ", ".join(f"{k}={v}" for k, v in env["browser_host"].items())
    print(f"Browser Host: {hosts}")
    plugins = env["plugins"]
    if plugins:
        names = ", ".join(f"{p['name']}@{p['version']}" for p in plugins)
        print(f"Plugins:      {names}")
    else:
        print("Plugins:      none (OSS core)")
    for hc in data.get("health_checks") or ():
        detail = f" — {hc['message']}" if hc.get("message") else ""
        print(f"Health [{hc['id']}]: {hc['status']}{detail}")
    hints = data.get("hints") or ()
    if hints:
        print("Hints:")
        for hint in hints:
            print(f"  - {hint}")
    return 0 if (data["catalog_exists"] and data["schema_ok"] and data["policy_ok"]) else 1


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _bool_label(value: bool | None) -> str:
    return "未实测" if value is None else ("有" if value else "无")


def _cmd_asr_probe(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.asr import AsrError, probe_omlx
    from siftark.policy import PolicyEngine, load_policy

    policy = load_policy(cfg.policy_path)
    snapshot = None
    if args.transcribe:
        # --transcribe 即用户在命令行上的明示授权（铁律 1）：只批 asr，
        # 不隐含其他 scope；仅对本次探测的 512 字节静音 WAV 生效。
        snapshot = PolicyEngine(policy).effective_permissions({"asr": True})
    try:
        caps = probe_omlx(policy, transport=ASR_TRANSPORT, snapshot=snapshot)
    except AsrError as exc:
        # 脱敏异常（如端点不在白名单 fail-closed）；不含 key/响应体
        print(f"错误：ASR 探测无法进行（{exc}）", file=sys.stderr)
        return 1
    print(f"provider: {caps.provider_name}")
    print(f"endpoint: {caps.endpoint}")
    print(f"模型 ID: {caps.model_id or '未实测到'}")
    upper = "未实测" if caps.max_upload_bytes is None else f"{caps.max_upload_bytes} 字节"
    print(f"上传上限: {upper}")
    print(f"片段时间戳: {_bool_label(caps.segment_timestamps)}")
    print(f"词级时间戳: {_bool_label(caps.word_timestamps)}")
    codes = list(caps.http_error_codes_observed)
    print(f"观测错误码: {codes if codes else '无'}")
    print("探测注记:")
    for note in caps.notes:
        print(f"  - {note}")
    print(f"ASR_PROBE_JSON {json.dumps(dataclasses.asdict(caps), ensure_ascii=False)}")
    print("（以上结果不含 key 与响应体）")
    return 0


#: 已知错误类型 → 统一脱敏输出（未知异常放行 traceback，bug 如实暴露）。
#: ArtifactExistsError 只收「快照/artifact 已存在」这一预期用户场景；
#: 其余 CaptureIntegrityError 子类（manifest 不一致/孤儿文件）是库损坏
#: 信号，保持裸 traceback 如实暴露，不并进来。VecIndexError 只含脱敏
#: category（vec 表缺失/扩展挂载失败），可直接给人读。
def _handled_errors() -> tuple[type[BaseException], ...]:
    from siftark.drill import DrillError
    from siftark.identity import IdentityError
    from siftark.objects import ArtifactExistsError
    from siftark.policy import PolicyLoadError
    from siftark.search.vecindex import VecIndexError
    from siftark.service import ImportFileError, UnknownJob, UnknownResource
    from siftark.snapshot import SnapshotError

    return (
        PolicyLoadError,
        IdentityError,
        UnknownResource,
        UnknownJob,
        SnapshotError,
        DrillError,
        ArtifactExistsError,
        ImportFileError,
        VecIndexError,
        ValueError,
    )


def _has_flag_before_double_dash(argv: Sequence[str], *flags: str) -> bool:
    for arg in argv:
        if arg == "--":
            return False
        if arg in flags:
            return True
    return False


def _extract_leading_root(raw_argv: list[str]) -> tuple[str | None, list[str], bool]:
    leading_root: str | None = None
    saw_root = False
    idx = 0
    while idx < len(raw_argv):
        tok = raw_argv[idx]
        if tok == "--":
            break
        if tok == "--root" and idx + 1 < len(raw_argv):
            leading_root = raw_argv[idx + 1]
            saw_root = True
            idx += 2
            continue
        if tok.startswith("--root="):
            leading_root = tok[len("--root=") :]
            saw_root = True
            idx += 1
            continue
        break
    return leading_root, raw_argv[idx:], saw_root


def main(argv: Sequence[str] | None = None, *, forbid_root_override: bool = False) -> int:
    """siftark 入口（pyproject ``siftark = siftark.cli:main``）。"""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    leading_root, sub_argv, saw_leading_root = _extract_leading_root(raw_argv)
    # Route machine-mode requests cleanly even when --root precedes the subcommand.
    if (
        sub_argv
        and sub_argv[0] in {"capture", "summary", "translate", "index"}
        and _has_flag_before_double_dash(sub_argv[1:], "--request", "--json")
    ):
        return _dispatch_request_cli(
            sub_argv,
            forbid_root_override=forbid_root_override,
            leading_root=leading_root,
            saw_leading_root=saw_leading_root,
        )
    if (
        sub_argv
        and sub_argv[0] == "search"
        and _has_flag_before_double_dash(sub_argv[1:], "--json")
    ):
        return _dispatch_search_json(
            sub_argv,
            forbid_root_override=forbid_root_override,
            leading_root=leading_root,
            saw_leading_root=saw_leading_root,
        )
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if forbid_root_override and getattr(args, "root", None) is not None:
        from siftark.cli.machine import emit

        return emit(
            op="cli.packaged",
            ok=False,
            state="forbidden",
            error={
                "code": "root_override_forbidden",
                "message": "正式安装包命令行不允许覆盖资料库路径。",
            },
        )
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    visible = args.command == "native"
    if visible and any(name.startswith("CLIP_NATIVE_QA") for name in os.environ):
        print("自动化界面测试请使用 make native-offscreen，已阻止打开窗口。", file=sys.stderr)
        return 2
    cfg = default_config(getattr(args, "root", None))
    try:
        plugin_handler = getattr(args, "_plugin_handler", None)
        if callable(plugin_handler):
            return int(plugin_handler(args, cfg))
        if args.command == "doctor" and not (
            getattr(args, "json", False)
            or getattr(args, "stdin_json", False)
            or forbid_root_override
        ):
            return _cmd_doctor_human(args, cfg)
        if args.command in {
            "version",
            "capabilities",
            "doctor",
            "resources",
            "video",
            "actions",
            "jobs",
            "documents",
        }:
            from siftark.cli.machine import run_machine_command

            args.cmd = args.command
            return run_machine_command(args, cfg)
        if args.command == "mcp":
            if getattr(args, "mcp_cmd", "serve") == "config":
                return _cmd_mcp_config(args, cfg)
            from siftark.mcp_server.server import main as mcp_main

            mcp_main(cfg)
            return 0
        if args.command == "embeddings":
            if args.embeddings_cmd == "reindex":
                return _cmd_reindex(args, cfg, forbid_create=forbid_root_override)
            return _cmd_embeddings(args, cfg)
        if args.command == "worker":
            return _cmd_worker(args, cfg)
        if args.command == "init":
            return _cmd_init(cfg)
        if args.command == "capture":
            return _cmd_capture(args, cfg)
        if args.command == "set-intent":
            return _cmd_set_intent(args, cfg)
        if args.command == "export":
            return _cmd_export(args, cfg)
        if args.command == "import-file":
            return _cmd_import_file(args, cfg)
        if args.command == "import-video":
            return _cmd_import_video(args, cfg)
        if args.command == "status":
            return _cmd_status(args, cfg)
        if args.command == "approve":
            return _cmd_approve(args, cfg)
        if args.command == "approve-request":
            return _cmd_approve_request(args, cfg)
        if args.command == "approvals":
            return _cmd_approvals(args, cfg)
        if args.command == "deep-read":
            return _cmd_deep_read(args, cfg)
        if args.command == "vision-sample":
            return _cmd_vision_sample(args, cfg)
        if args.command == "summarize":
            return _cmd_summarize(args, cfg)
        if args.command == "run-stages":
            return _cmd_run_stages(args, cfg)
        if args.command == "retry":
            return _cmd_retry(args, cfg)
        if args.command == "refetch":
            return _cmd_refetch(args, cfg)
        if args.command == "repair-images":
            return _cmd_repair_images(args, cfg)
        if args.command == "backfill-sites":
            return _cmd_backfill_sites(args, cfg)
        if args.command == "check-link":
            return _cmd_check_link(args, cfg)
        if args.command == "search":
            return _cmd_search(args, cfg, read_only=forbid_root_override)
        if args.command == "read":
            return _cmd_read(args, cfg)
        if args.command == "ask":
            return _cmd_ask(args, cfg)
        if args.command == "snapshot":
            return _cmd_snapshot(args, cfg)
        if args.command == "report":
            return _cmd_report(args, cfg)
        if args.command == "drill":
            return _cmd_drill(args, cfg)
        if args.command == "backup":
            return _cmd_backup(args, cfg)
        if args.command == "restore-check":
            return _cmd_restore_check(args, cfg)
        if args.command == "restore-backup":
            return _cmd_restore_backup(args, cfg)
        if args.command == "asr-probe":
            return _cmd_asr_probe(args, cfg)
        if args.command == "reindex":
            return _cmd_reindex(args, cfg, forbid_create=forbid_root_override)
        if args.command == "native":
            from siftark.desktop.native import launch

            return launch(getattr(args, "root", None), sample=args.sample)
    except _handled_errors() as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    parser.error(f"未知子命令: {args.command}")
    raise AssertionError("unreachable")  # parser.error 会 SystemExit


def _dispatch_request_cli(
    raw_argv: list[str],
    *,
    forbid_root_override: bool = False,
    leading_root: str | None = None,
    saw_leading_root: bool = False,
) -> int:
    from siftark.cli.machine import emit, run_machine_command

    head = raw_argv[0]
    p = argparse.ArgumentParser(prog=f"siftark {head}", allow_abbrev=False)
    p.add_argument("--root", default=None)
    p.add_argument("--request", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--stdin-json", action="store_true")
    if head == "capture":
        p.add_argument("url", nargs="?", default="")
        p.add_argument("--note", default="")
        p.add_argument("--intent", default="page")
    else:
        p.add_argument("--id", default=None)
        p.add_argument("--capture", default=None)
        if head == "summary":
            p.add_argument("--fresh", action="store_true")
    ns = p.parse_args(raw_argv[1:])
    if forbid_root_override and (saw_leading_root or ns.root is not None):
        return emit(
            op="cli.packaged",
            ok=False,
            state="forbidden",
            error={
                "code": "root_override_forbidden",
                "message": "正式安装包命令行不允许覆盖资料库路径。",
            },
        )
    ns.cmd = f"{head}-req"
    effective_root = ns.root if ns.root is not None else leading_root
    cfg = default_config(effective_root)
    return run_machine_command(ns, cfg)


def _dispatch_search_json(
    raw_argv: list[str],
    *,
    forbid_root_override: bool = False,
    leading_root: str | None = None,
    saw_leading_root: bool = False,
) -> int:
    from siftark.cli.machine import emit, run_machine_command

    p = argparse.ArgumentParser(prog="siftark search", allow_abbrev=False)
    p.add_argument("--root", default=None)
    p.add_argument("query", nargs="?", default="")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--json", action="store_true")
    p.add_argument("--stdin-json", action="store_true")
    ns = p.parse_args(raw_argv[1:])
    if forbid_root_override and (saw_leading_root or ns.root is not None):
        return emit(
            op="cli.packaged",
            ok=False,
            state="forbidden",
            error={
                "code": "root_override_forbidden",
                "message": "正式安装包命令行不允许覆盖资料库路径。",
            },
        )
    ns.cmd = "search-json"
    effective_root = ns.root if ns.root is not None else leading_root
    cfg = default_config(effective_root)
    return run_machine_command(ns, cfg)


def _cmd_worker(args: argparse.Namespace, cfg: LibraryConfig) -> int:
    from siftark.jobs.asr_worker import AsrWorker, DesktopAsrLoop
    from siftark.jobs.worker import ALLOWED_STAGE_KINDS, StageWorker

    raw_kinds = tuple(k.strip() for k in str(args.kinds).split(",") if k.strip())
    allowed_cli_kinds = ALLOWED_STAGE_KINDS | {"asr"}
    unknown = sorted(set(raw_kinds) - allowed_cli_kinds)
    if unknown:
        print(f"错误：不支持的任务类型: {', '.join(unknown)}", file=sys.stderr)
        return 2
    run_asr = bool(args.include_asr) or ("asr" in raw_kinds)
    stage_kinds = tuple(k for k in raw_kinds if k != "asr")
    embedder = EMBEDDER if EMBEDDER is not None else _load_embedder()
    service = _get_clip_service()(cfg, embedder=embedder)
    stage_embedder = getattr(service, "embedder", embedder)

    if getattr(args, "once", False):
        events = (
            StageWorker(service, embedder=stage_embedder, kinds=stage_kinds).run_once(
                limit=max(1, int(args.limit))
            )
            if stage_kinds
            else []
        )
        asr_recovered = 0
        asr_result = None
        if run_asr:
            asr_worker = AsrWorker(service)
            asr_recovered = asr_worker.recover_interrupted()
            asr_result = asr_worker.run_once()
        print(
            json.dumps(
                {
                    "stages_run": len(events),
                    "stages_completed": sum(1 for e in events if e.outcome == "completed"),
                    "stages_waiting_embedder": sum(
                        1 for e in events if e.outcome == "waiting_embedder"
                    ),
                    "stage_events": [
                        {
                            "job_id": e.job_id,
                            "kind": e.kind,
                            "capture_id": e.capture_id,
                            "outcome": e.outcome,
                            "detail": e.detail,
                        }
                        for e in events
                    ],
                    "asr_recovered": asr_recovered,
                    "asr": asr_result,
                },
                ensure_ascii=False,
            )
        )
        return 0

    poll_interval = max(0.05, float(getattr(args, "poll_interval", 2.0)))
    stop_event = threading.Event()
    stage_worker = (
        StageWorker(service, embedder=stage_embedder, kinds=stage_kinds) if stage_kinds else None
    )
    asr_loop = (
        DesktopAsrLoop(service, poll_interval=poll_interval)
        if (run_asr and stage_worker)
        else None
    )
    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum: int, _frame: Any) -> None:
            stop_event.set()
            if stage_worker is not None:
                stage_worker.stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)
    try:
        if stage_worker is not None:
            if asr_loop is not None:
                asr_loop.start()
            stage_worker.serve(poll_interval=poll_interval, stop=stop_event)
        elif run_asr:
            asr_worker = AsrWorker(service)
            asr_worker.recover_interrupted()
            while not stop_event.is_set():
                ran = asr_worker.run_once()
                if ran is None:
                    stop_event.wait(poll_interval)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        if asr_loop is not None:
            asr_loop.stop()
        for sig, prev in prev_handlers.items():
            signal.signal(sig, prev)
    return 0
