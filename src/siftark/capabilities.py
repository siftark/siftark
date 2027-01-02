"""平台能力表（任务卡 R02-T18）：来源与输入类型的能力说明，纯数据模块。

零网络、零 IO、零依赖（只 import 标准库）——展示层（/capabilities 页）、
CLI 与文档共用同一份事实源。

如实三原则（铁律 6「失败/边界如实标注，不包装成可用」）：

1. **区分「实现存在 / 离线证明 / 最近 live 证明」**：每条能力挂
   :class:`EvidenceRef`（kind ∈ implemented | offline_proof | live_proof，
   where 指向代码/测试/verification-log 节名）。live 证明会过期，展示时
   只按 verification-log 节名引用，不宣称「永远可用」。
2. **未实现就是未实现**：未交付或受上游风控/鉴权限制的能力如实排除，
   绝不因为在代码里「看得到适配器目录」就宣称可用。YouTube 已交付单条
   获取（元信息 + 平台字幕 + 原站观看），但媒体下载/授权转写未接——能力
   集合如实不含这两项。
3. **能力存在 ≠ 流程打通**：视觉 provider（DeepSeekVisionProvider，P13）
   的 OCR 能力存在，但完整入库流程未接——单独列在 INPUT_ROUTES 状态里，
   不并入任何平台的 capabilities。

新增外部事实（某平台支持某能力）必须当时检索或实测并补 EvidenceRef；
本表内容被 tests/capabilities/test_table.py 的快照哈希锁定，静默漂移
（无证据更新就改表）会让测试失败。
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "CAP_METADATA",
    "CAP_PLATFORM_SUBTITLE",
    "CAP_ARTICLE_FULLTEXT",
    "CAP_AUTHORIZED_ASR",
    "CAP_ORIGIN_PLAY",
    "CAP_LOCAL_PLAY",
    "CAPABILITY_LABELS",
    "CAPABILITY_LABELS_EN",
    "EVIDENCE_LABELS",
    "EVIDENCE_LABELS_EN",
    "EVIDENCE_ORDER",
    "EvidenceKind",
    "EvidenceRef",
    "InputRoute",
    "INPUT_ROUTES",
    "PlatformCapability",
    "PLATFORM_CAPABILITIES",
    "all_platform_capabilities",
    "as_rows",
    "table_digest",
]

# ---------------------------------------------------------------------------
# 能力键与证据
# ---------------------------------------------------------------------------

#: 能力键（封闭集；展示层经 CAPABILITY_LABELS 取中文标签）
CAP_METADATA = "metadata"  # 平台元信息（标题/作者/时长…）
CAP_PLATFORM_SUBTITLE = "platform_subtitle"  # 平台字幕（CC/AI 字幕轨）
CAP_ARTICLE_FULLTEXT = "article_fulltext"  # 文章全文抓取
CAP_AUTHORIZED_ASR = "authorized_asr"  # 授权后本地转写（深读）
CAP_ORIGIN_PLAY = "origin_play"  # 原站观看入口（跳原平台）
CAP_LOCAL_PLAY = "local_play"  # 本地播放（保留媒体资产）

CAPABILITY_LABELS: dict[str, str] = {
    CAP_METADATA: "元信息",
    CAP_PLATFORM_SUBTITLE: "平台字幕",
    CAP_ARTICLE_FULLTEXT: "文章全文",
    CAP_AUTHORIZED_ASR: "授权转写",
    CAP_ORIGIN_PLAY: "原站观看",
    CAP_LOCAL_PLAY: "本地播放",
}

CAPABILITY_LABELS_EN: dict[str, str] = {
    CAP_METADATA: "Metadata",
    CAP_PLATFORM_SUBTITLE: "Platform Subtitles",
    CAP_ARTICLE_FULLTEXT: "Full Article",
    CAP_AUTHORIZED_ASR: "Authorized ASR",
    CAP_ORIGIN_PLAY: "Origin Playback",
    CAP_LOCAL_PLAY: "Local Playback",
}

#: 证据级别：实现存在 → 离线证明 → 最近 live 证明（强度递增；
#: live 证明只代表「当时实测可用」，不保证未来）
EvidenceKind = str
EVIDENCE_ORDER: tuple[str, ...] = ("implemented", "offline_proof", "live_proof")
EVIDENCE_LABELS: dict[str, str] = {
    "implemented": "已实现（代码存在）",
    "offline_proof": "离线证明（fixture 测试）",
    "live_proof": "live 证明（verification-log 节）",
}

EVIDENCE_LABELS_EN: dict[str, str] = {
    "implemented": "Implemented (code present)",
    "offline_proof": "Offline proof (fixture tests)",
    "live_proof": "Live proof (verification-log section)",
}


@dataclass(frozen=True)
class EvidenceRef:
    """一条证据：kind=证据级别；where=代码位置/测试文件/verification-log 节名。"""

    kind: EvidenceKind
    where: str

    def __post_init__(self) -> None:
        if self.kind not in EVIDENCE_ORDER:
            raise ValueError(f"unknown evidence kind {self.kind!r}")


@dataclass(frozen=True)
class PlatformCapability:
    """一个来源平台的能力说明（如实快照，非承诺）。"""

    platform: str
    display_name: str
    #: 该平台当前真实可用的能力键集合（封闭集见 CAPABILITY_LABELS）
    capabilities: frozenset[str] = field(default_factory=frozenset)
    #: 是否必须登录（凭证）才能完成上述能力
    login_required: bool = False
    login_note: str | None = None
    #: 如实限制清单（每条都是已验证事实，不是猜测）
    limits: tuple[str, ...] = ()
    #: 证据（平台至少一条；能力为空=未实现时同样要给「未实现」的出处）
    evidence: tuple[EvidenceRef, ...] = ()
    #: 可选英文展示字段（默认沿用主字段，不改变既有快照哈希）
    display_name_en: str | None = None
    login_note_en: str | None = None
    limits_en: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        unknown = self.capabilities - frozenset(CAPABILITY_LABELS)
        if unknown:
            raise ValueError(f"unknown capability keys for {self.platform}: {sorted(unknown)}")

    @property
    def evidence_levels(self) -> tuple[str, ...]:
        """按强度去重排序的该平台证据级别（展示用）。"""
        return tuple(k for k in EVIDENCE_ORDER if any(e.kind == k for e in self.evidence))


# ---------------------------------------------------------------------------
# 平台能力表（内容快照锁定，改动须带证据更新并同步测试哈希）
# ---------------------------------------------------------------------------

PLATFORM_CAPABILITIES: dict[str, PlatformCapability] = {
    "youtube": PlatformCapability(
        platform="youtube",
        display_name="YouTube",
        capabilities=frozenset({CAP_METADATA, CAP_PLATFORM_SUBTITLE, CAP_ORIGIN_PLAY}),
        login_required=False,
        login_note="Public metadata and subtitle tracks only (no account cookies required).",
        limits=(
            "Single video pages (watch?v=/youtu.be/shorts); playlists stay unsupported.",
            "Videos without subtitle tracks pause at awaiting_deep_read unless media is imported.",
            "Live streams and private/region-locked videos report unavailable honestly.",
        ),
        evidence=(
            EvidenceRef("implemented", "src/siftark/adapters/youtube/"),
            EvidenceRef("offline_proof", "tests/adapters/youtube/"),
            EvidenceRef("implemented", "src/siftark/service/video.py"),
        ),
    ),
    "web": PlatformCapability(
        platform="web",
        display_name="Web / Articles",
        capabilities=frozenset({CAP_ARTICLE_FULLTEXT}),
        login_required=False,
        login_note="Login-walled pages report needs_login honestly.",
        limits=(
            "File links (PDF/archives) register metadata without automatic downloads.",
            "Internal, loopback, and cloud-metadata targets are blocked by NetworkGuard.",
        ),
        evidence=(
            EvidenceRef("implemented", "src/siftark/adapters/web/pipeline.py"),
            EvidenceRef("offline_proof", "tests/adapters/web/"),
        ),
    ),
}


def all_platform_capabilities() -> dict[str, PlatformCapability]:
    """Return built-in OSS platform capabilities merged with installed platform plugins."""
    from siftark.plugins import iter_platform_plugins

    merged = dict(PLATFORM_CAPABILITIES)
    for plugin in iter_platform_plugins():
        if isinstance(plugin.capability, PlatformCapability):
            merged[plugin.id] = plugin.capability
    return merged

# ---------------------------------------------------------------------------
# 输入路线（来源之外的入口类型）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InputRoute:
    """一条输入路线的说明（不进平台能力集合；如实区分「能力存在」与「流程打通」）。"""

    key: str
    label: str
    description: str
    evidence: tuple[EvidenceRef, ...] = ()


INPUT_ROUTES: dict[str, InputRoute] = {
    "url_capture": InputRoute(
        key="url_capture",
        label="URL 采集",
        description="甩链接（CLI capture / 界面收件箱 / 粘贴与拖放）→ 按平台分派；"
        "重复 URL 幂等命中同一资源",
        evidence=(
            EvidenceRef("implemented", "src/siftark/service/orchestrator.py capture_url"),
            EvidenceRef("offline_proof", "tests/service/test_orchestrator.py"),
        ),
    ),
    "file_import": InputRoute(
        key="file_import",
        label="文件导入",
        description="视频/音频（mp4/mov/m4a/mp3/wav/aac/flac）与 HTML/MD/图片本地导入；"
        "导入媒体默认停深读授权门，授权转写结算后可播",
        evidence=(
            EvidenceRef("implemented", "src/siftark/adapters/local_video.py"),
            EvidenceRef("offline_proof", "tests/service/test_import_manual.py"),
        ),
    ),
    "site_entry": InputRoute(
        key="site_entry",
        label="网站入口",
        description="只登记链接与说明的书签类型（显式动作，不抓取整站；content_type=site）",
        evidence=(
            EvidenceRef("implemented", "src/siftark/application/intake.py"),
            EvidenceRef("offline_proof", "tests/cli/"),
        ),
    ),
    "vision_pipeline": InputRoute(
        key="vision_pipeline",
        label="视觉理解（OCR 抽样）",
        description="授权视觉抽帧入库（R02-S02）：抽样抽帧（默认均匀 6 帧，硬上限 60）"
        "→ OCR → artifacts(kind=frame)+documents 落库，可检索可引用；"
        "**抽样非逐帧完整理解**；需 approve --scopes vision（云端图片模态另受"
        " cloud_processing 闸门，未授权零调用）；入口 siftark vision-sample",
        evidence=(
            EvidenceRef(
                "implemented", "src/siftark/vision/（provider + sample 管道）"
            ),
            EvidenceRef(
                "offline_proof",
                "tests/vision/（provider 级测试 + 抽帧→OCR→入库全链离线测试）",
            ),
            EvidenceRef(
                "live_proof",
                "verification-log「P13 旧账清偿 + 视觉理解落地」（2026-10-06 live："
                "deepseek-flash 帧画面文字 OCR 全命中——provider 通道实测可用；"
                "入库管道为离线证明，真实样本待用户在场授权后跑 vision-sample）",
            ),
        ),
    ),
}


# ---------------------------------------------------------------------------
# 展示层出口
# ---------------------------------------------------------------------------


def as_rows(locale: str = "zh-CN") -> list[dict[str, object]]:
    """Capability table -> display rows (core OSS + installed platform plugins)."""
    from siftark.i18n import normalize_locale

    is_en = normalize_locale(locale) == "en-US"
    cap_labels = CAPABILITY_LABELS_EN if is_en else CAPABILITY_LABELS
    ev_labels = EVIDENCE_LABELS_EN if is_en else EVIDENCE_LABELS
    rows: list[dict[str, object]] = []
    for cap in all_platform_capabilities().values():
        if not cap.capabilities:
            caps = (
                "Not implemented (adapter unavailable)"
                if is_en
                else "未实现（获取适配器未接）"
            )
        else:
            sep = ", " if is_en else "、"
            caps = sep.join(cap_labels[k] for k in cap_labels if k in cap.capabilities)
        if is_en:
            login = "Login required" if cap.login_required else "No login required"
            note = cap.login_note_en or cap.login_note
            if note:
                login = f"{login}; {note}"
            display_name = cap.display_name_en or cap.display_name
            limits = list(cap.limits_en or cap.limits)
        else:
            login = "需登录" if cap.login_required else "无需登录"
            if cap.login_note:
                login = f"{login}；{cap.login_note}"
            display_name = cap.display_name
            limits = list(cap.limits)
        rows.append(
            {
                "platform": cap.platform,
                "display_name": display_name,
                "capabilities": caps,
                "login": login,
                "limits": limits,
                "evidence_levels": [ev_labels[k] for k in cap.evidence_levels],
            }
        )
    return rows


def table_digest() -> str:
    """表内容确定性摘要（sha256 前 16 位；快照测试锁定防静默漂移）。

    覆盖平台表与输入路线表的全部字段；表内容有意变更（须带证据）后
    同步更新 tests/capabilities/test_table.py 里的期望值。
    """
    import hashlib

    parts: list[str] = []
    for cap in PLATFORM_CAPABILITIES.values():
        parts.append(
            "|".join(
                (
                    cap.platform,
                    cap.display_name,
                    ",".join(sorted(cap.capabilities)),
                    str(cap.login_required),
                    cap.login_note or "",
                    ";;".join(cap.limits),
                    ";;".join(f"{e.kind}@{e.where}" for e in cap.evidence),
                )
            )
        )
    for route in INPUT_ROUTES.values():
        parts.append(
            "|".join(
                (
                    f"route:{route.key}",
                    route.label,
                    route.description,
                    ";;".join(f"{e.kind}@{e.where}" for e in route.evidence),
                )
            )
        )
    blob = "\n".join(parts).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]
