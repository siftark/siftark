"""yt-dlp 子进程包装（任务卡 R02-S01）：YouTube 元信息探测与字幕下载。

与 bilibili/ytdlp.py 同构的 subprocess 纪律（全 mock 可测）：所有出网动作
都是 ``subprocess.run`` 跑 ``<bin> …``（无 shell、list argv、timeout 传递），
测试 monkeypatch ``subprocess.run``，零真实调用。

凭证纪律（任务卡 R02-S01 拍板：**YouTube 公开内容零凭证**）：本模块**没有
cookie/凭证参数**——年龄验证与会员墙内容一律如实失败（映射
``age_restricted``），绝不注入登录态绕过（铁律：不绕过访问权限）。

失败分类（stderr → 脱敏 reason，判定顺序即优先级）：

========================  =========================================
reason                    触发证据（stderr 小写包含）
========================  =========================================
private_video             "private video"（视频被上传者设为私密）
video_removed             "video unavailable" / "has been removed"
geo_blocked               "not available in your country" / "geo"
age_restricted            "confirm your age" / "age-restricted"
rate_limited              "429" / "too many requests" / "not a bot"
network_error             "network" / "timed out" / "connection"
ytdlp_failed              其余未识别失败（提取器与页面不匹配类）
========================  =========================================

子进程超时 → network_error；二进制缺失 → ytdlp_missing。错误消息只含
reason 与退出码，不透传 stderr / 命令行原文。

网络边界：与 bilibili/ytdlp 同口径**不做网络闸门**——目标 URL 由调用方
（pipeline）以 11 字符视频号重建为规范 watch 页 URL，子进程内 yt-dlp 只打
YouTube/Google 公网域名；本模块绝不接受调用方之外的任意 URL。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from siftark.adapters.ytdlp_output import find_download

__all__ = [
    "PROBE_TIMEOUT_S",
    "SUBTITLE_TIMEOUT_S",
    "YtDlpCallError",
    "YtDlpRunner",
    "classify_stderr",
]

#: 元信息探测子进程超时（任务卡：dump-single-json 只取元数据，60s 足够）
PROBE_TIMEOUT_S = 60

#: 字幕下载子进程超时（字幕文件通常几百 KB～几 MB，给足慢网络余量）
SUBTITLE_TIMEOUT_S = 120

#: 产物定位兜底扩展名（--sub-format json3/vtt 的首选与回退）
_SUB_FORMAT_PREF = "json3/vtt"

#: 进程级 yt-dlp --version 缓存（键为 realpath + mtime_ns + size，二进制变更自动失效）
_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_CACHE: dict[tuple[str, int, int], str] = {}


class YtDlpCallError(Exception):
    """yt-dlp 子进程调用失败。

    消息只含脱敏 reason（与可选退出码），不透传 stderr / 命令行原文。
    ``reason`` 供 pipeline 层映射任务状态与错误类别。
    """

    def __init__(self, reason: str, *, exit_code: int | None = None) -> None:
        self.reason = reason
        self.exit_code = exit_code
        if exit_code is None:
            msg = f"yt-dlp error: {reason}"
        else:
            msg = f"yt-dlp error: {reason} (exit={exit_code})"
        super().__init__(msg)


_GEO_BLOCKED_RE = re.compile(
    r"\bgeo[-_\s]?(?:block|restrict|fence|gate)\w*\b|not available in your (?:country|region)"
)
_RATE_LIMIT_RE = re.compile(
    r"(?<!port\s)(?<!:)\b429\b|\btoo many requests\b|\brate[- ]limit\w*\b"
)


def classify_stderr(stderr_lower: str) -> str:
    """stderr（已 lower）→ 脱敏 reason；判定顺序即优先级，未命中 → ytdlp_failed。

    顺序依据：YouTube 的具体错误串先于泛网络词（"video unavailable" 里不含
    network，但 "unable to download webpage" 与区域错误可能同时出现——具体
    平台错误优先，如实归因）。
    """
    if "modulenotfounderror" in stderr_lower or "no module named" in stderr_lower:
        return "ytdlp_env_broken"
    if "private video" in stderr_lower:
        return "private_video"
    if (
        "this video is unavailable" in stderr_lower
        or "video is unavailable" in stderr_lower
        or "video unavailable" in stderr_lower
        or "has been removed" in stderr_lower
    ):
        return "video_removed"
    if _GEO_BLOCKED_RE.search(stderr_lower):
        return "geo_blocked"
    if "confirm your age" in stderr_lower or "age-restricted" in stderr_lower:
        return "age_restricted"
    if "not a bot" in stderr_lower or "bot check" in stderr_lower:
        return "bot_check"
    if _RATE_LIMIT_RE.search(stderr_lower):
        return "rate_limited"
    if "network" in stderr_lower or "timed out" in stderr_lower or "connection" in stderr_lower:
        return "network_error"
    return "ytdlp_failed"


class YtDlpRunner:
    """yt-dlp 子进程包装（零凭证版；纪律见模块 docstring）。

    :param ytdlp_bin: 可执行文件；None → ``shutil.which("yt-dlp")``，
        找不到 raise :class:`YtDlpCallError`（reason=ytdlp_missing）。
    :param probe_timeout_s: 元信息探测超时秒数。
    :param subtitle_timeout_s: 字幕下载超时秒数。
    """

    def __init__(
        self,
        ytdlp_bin: str | None = None,
        *,
        probe_timeout_s: int = PROBE_TIMEOUT_S,
        subtitle_timeout_s: int = SUBTITLE_TIMEOUT_S,
    ) -> None:
        resolved = ytdlp_bin if ytdlp_bin is not None else shutil.which("yt-dlp")
        if not resolved:
            raise YtDlpCallError("ytdlp_missing")
        self.ytdlp_bin = resolved
        self.probe_timeout_s = probe_timeout_s
        self.subtitle_timeout_s = subtitle_timeout_s
        self._version_cache: str | None = None

    # ------------------------------------------------------------ subprocess

    def _run(self, argv: list[str], *, timeout_s: int) -> str:
        """跑子进程返回 stdout；失败 raise 脱敏后的 YtDlpCallError。"""
        try:
            # bin 由构造参数/which 限定，argv 全程 list（无 shell）
            proc = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise YtDlpCallError("network_error") from None
        except OSError:
            # 二进制不存在 / 不可执行（显式传入的 bin 只在执行期发现）
            raise YtDlpCallError("ytdlp_missing") from None
        if proc.returncode != 0:
            reason = classify_stderr((proc.stderr or "").lower())
            raise YtDlpCallError(reason, exit_code=proc.returncode)
        return proc.stdout or ""

    # ----------------------------------------------------------------- API

    def dump_single_json(self, url: str) -> dict:
        """``yt-dlp --dump-single-json`` 取单条视频元信息 dict（只探测不下载）。

        ``--no-playlist``：watch?v=X&list=Y 只取当前视频（播放列表上下文
        不构成身份，identity 层同口径）。stdout 非单个合法 JSON 对象 →
        YtDlpCallError(ytdlp_failed)。
        """
        argv = [
            self.ytdlp_bin,
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--skip-download",
            "--ignore-config",
            url,
        ]
        stdout = self._run(argv, timeout_s=self.probe_timeout_s)
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            raise YtDlpCallError("ytdlp_failed") from None
        if not isinstance(data, dict):
            raise YtDlpCallError("ytdlp_failed")
        return data

    def download_subtitle(
        self,
        url: str,
        lang_key: str,
        *,
        auto: bool,
        dest: Path,
    ) -> Path:
        """下载一条字幕轨到 ``dest`` 模板旁（yt-dlp 落 ``<dest>.<lang>.<ext>``）。

        ``auto`` 按轨道属性决定参数：平台自动生成/翻译轨（automatic_captions）
        → ``--write-auto-subs``；人工上传轨（subtitles）→ ``--write-subs``。
        ``--sub-format json3/vtt``：优先 json3（原生毫秒精度），回退 vtt。
        产物文件找不到 → YtDlpCallError(subtitle_not_found)。
        """
        argv = [
            self.ytdlp_bin,
            "--write-auto-subs" if auto else "--write-subs",
            "--no-playlist",
            "--no-warnings",
            "--skip-download",
            "--ignore-config",
            "--sub-langs",
            lang_key,
            "--sub-format",
            _SUB_FORMAT_PREF,
            "-o",
            str(dest),
            url,
        ]
        self._run(argv, timeout_s=self.subtitle_timeout_s)
        found = find_download(dest, subtitle_language=lang_key)
        if found is None:
            raise YtDlpCallError("subtitle_not_found")
        return found

    def version(self) -> str:
        """报告 yt-dlp 实际版本（进程级缓存，按可执行文件路径/mtime/size 失效）。"""
        cache_key: tuple[str, int, int] | None = None
        try:
            resolved = os.path.realpath(self.ytdlp_bin)
            st = os.stat(resolved)
            cache_key = (resolved, st.st_mtime_ns, st.st_size)
        except OSError:
            cache_key = None
        if cache_key is not None:
            with _VERSION_CACHE_LOCK:
                cached = _VERSION_CACHE.get(cache_key)
                if cached is not None:
                    return cached
        elif self._version_cache is not None:
            return self._version_cache
        output = self._run([self.ytdlp_bin, "--version"], timeout_s=30).strip()
        ver = output.splitlines()[0] if output else "unknown"
        if cache_key is not None:
            with _VERSION_CACHE_LOCK:
                _VERSION_CACHE[cache_key] = ver
        else:
            self._version_cache = ver
        return ver
