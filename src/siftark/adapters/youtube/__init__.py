"""YouTube 单条视频适配器（任务卡 R02-S01）：yt-dlp 元信息 + 平台字幕获取。

四个子模块串成端到端管道：runner（零凭证子进程包装，失败脱敏分类）→
extract（dump-single-json 解析、选轨 zh>en>首轨、单条视频号判定）→
subtitles（vtt/json3 原文读取与 cue 解析）→ pipeline（编排：状态机推进 +
资料包落盘 + catalog 登记；service 层路由接线见 ClipService.capture_url）。

单条限制：只处理 11 字符视频号的单视频页；播放列表/频道页如实 unsupported。
无字幕视频停 awaiting_deep_read 深读授权门（铁律 1：绝不自动转写）。
零凭证：公开内容探测；年龄验证/会员墙如实 unavailable（不绕过访问权限）。
"""

from siftark.adapters.capture import CaptureOutcome
from siftark.adapters.youtube.extract import (
    AUTO_GENERATED,
    MACHINE_TRANSLATED,
    MANUAL,
    VIDEO_ID_RE,
    YtProbe,
    YtTrack,
    is_video_id,
    parse_dump_json,
    select_subtitle_track,
    watch_url,
)
from siftark.adapters.youtube.pipeline import (
    ADAPTER_NAME,
    COVERAGE_METADATA_ONLY,
    COVERAGE_PLATFORM_SUBTITLE,
    METHOD_BY_SUBTITLE_KIND,
    PLAYLIST_NEEDS_VIDEO_ACTION,
    capture_youtube_video,
)
from siftark.adapters.youtube.runner import (
    PROBE_TIMEOUT_S,
    SUBTITLE_TIMEOUT_S,
    YtDlpCallError,
    YtDlpRunner,
    classify_stderr,
)
from siftark.adapters.youtube.subtitles import (
    SUBTITLE_KIND_LABELS,
    Cue,
    SubtitleFormatError,
    parse_cues,
    read_payload,
    to_readable_markdown,
)

#: youtube 不可用类失败的专用 next_action 文案（按 last_error 类别取；
#: orchestrator 的 youtube 分派接线用——jobs.last_error 是封闭集，具体
#「删除/私密/直播」与「区域」与「年龄墙」的差异经类别+文案共同表达）
UNAVAILABLE_NOTES: dict[str, str] = {
    "upstream_gone": "YouTube 上游不可得（视频已删除、设为私密或正在直播），不绕过",
    "cdn_refused": "YouTube 区域限制内容：本库不绕过平台访问限制",
    "policy_refused": "YouTube 年龄验证墙：本库不配置平台凭证、不绕过访问限制，如实标注不可取得",
    "internal_error": "YouTube 获取环境缺失（yt-dlp 不可用）：安装 yt-dlp 后重试",
}

__all__ = [
    "ADAPTER_NAME",
    "AUTO_GENERATED",
    "COVERAGE_METADATA_ONLY",
    "COVERAGE_PLATFORM_SUBTITLE",
    "MACHINE_TRANSLATED",
    "MANUAL",
    "METHOD_BY_SUBTITLE_KIND",
    "PLAYLIST_NEEDS_VIDEO_ACTION",
    "PROBE_TIMEOUT_S",
    "SUBTITLE_KIND_LABELS",
    "SUBTITLE_TIMEOUT_S",
    "VIDEO_ID_RE",
    "CaptureOutcome",
    "Cue",
    "SubtitleFormatError",
    "UNAVAILABLE_NOTES",
    "YtDlpCallError",
    "YtDlpRunner",
    "YtProbe",
    "YtTrack",
    "capture_youtube_video",
    "classify_stderr",
    "is_video_id",
    "parse_cues",
    "parse_dump_json",
    "read_payload",
    "select_subtitle_track",
    "to_readable_markdown",
    "watch_url",
]
