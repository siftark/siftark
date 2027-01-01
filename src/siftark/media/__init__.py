"""媒体保留（R02-T11）：用户选择持久化、已取得媒体资产化、旧 cache 清单。

公共入口在 :mod:`siftark.media.retention`；本包只做再导出，
避免调用方感知内部模块布局。
"""

from siftark.media.retention import (
    KIND_AUDIO,
    KIND_VIDEO,
    CacheMediaItem,
    KeptMediaRecord,
    MediaChoice,
    MediaRetentionError,
    dry_run_long_lived_cache_media,
    persist_media_choice,
    read_media_choice,
    settle_media_retention,
    strip_keep_media,
)

__all__ = [
    "KIND_AUDIO",
    "KIND_VIDEO",
    "CacheMediaItem",
    "KeptMediaRecord",
    "MediaChoice",
    "MediaRetentionError",
    "dry_run_long_lived_cache_media",
    "persist_media_choice",
    "read_media_choice",
    "settle_media_retention",
    "strip_keep_media",
]
