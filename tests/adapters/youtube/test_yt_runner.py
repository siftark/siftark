"""youtube runner 子进程包装单测：全 mock subprocess.run；零凭证面是核心断言。

本卡凭证纪律形态：runner **根本没有 cookie/凭证参数**（YouTube 公开内容
零凭证）——测试断言 argv 全链无 ``--add-header``/``Cookie`` 与任何 secrets
读取；失败分类（stderr → 脱敏 reason）按「私有/删除/区域/年龄墙」区分。
"""

from __future__ import annotations

import json
import subprocess

import pytest

from siftark.adapters.youtube import runner as runner_mod
from siftark.adapters.youtube.runner import (
    PROBE_TIMEOUT_S,
    SUBTITLE_TIMEOUT_S,
    YtDlpCallError,
    YtDlpRunner,
    classify_stderr,
)

URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


class ProcStub:
    """subprocess.run 的返回桩。"""

    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def patch_run(monkeypatch, result=None, *, raises: BaseException | None = None):
    """替换 runner 模块用的 subprocess.run，返回 argv 记录器。"""
    argv_log: list[list[str]] = []
    kwargs_log: list[dict] = []

    def fake_run(argv, **kwargs):
        argv_log.append(list(argv))
        kwargs_log.append(dict(kwargs))
        if raises is not None:
            raise raises
        return result

    monkeypatch.setattr(runner_mod.subprocess, "run", fake_run)
    return argv_log, kwargs_log


def make_runner(**kwargs) -> YtDlpRunner:
    return YtDlpRunner(ytdlp_bin="/fake/bin/yt-dlp", **kwargs)


class TestProbeArgvDiscipline:
    def test_success_argv_and_timeout(self, monkeypatch):
        payload = {"id": "dQw4w9WgXcQ", "subtitles": {}, "automatic_captions": {}}
        argv_log, kwargs_log = patch_run(
            monkeypatch, ProcStub(stdout=json.dumps(payload, ensure_ascii=False))
        )
        data = make_runner().dump_single_json(URL)
        assert data["id"] == "dQw4w9WgXcQ"
        # argv：bin + 固定参数 + url（--no-playlist 保证 watch?v=&list= 只取单条）
        assert argv_log[0] == [
            "/fake/bin/yt-dlp",
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--skip-download",
            "--ignore-config",
            URL,
        ]
        # 子进程纪律：无 shell（list argv）、check=False、超时传递（60s 任务卡口径）
        assert kwargs_log[0]["timeout"] == PROBE_TIMEOUT_S
        assert kwargs_log[0]["check"] is False
        assert isinstance(argv_log[0], list)

    def test_zero_credential_surface(self, monkeypatch):
        """零凭证面：argv 里没有 --add-header/Cookie，runner 也没有凭证参数。"""
        argv_log, _ = patch_run(monkeypatch, ProcStub(stdout="{}"))
        make_runner().dump_single_json(URL)
        argv = argv_log[0]
        assert "--add-header" not in argv
        assert not any("cookie" in str(a).lower() for a in argv)
        # duck-type 契约：方法签名无 sessdata/credential 参数
        import inspect

        for method in ("dump_single_json", "download_subtitle"):
            params = inspect.signature(getattr(YtDlpRunner, method)).parameters
            assert not any(
                "cookie" in name or "sessdata" in name or "credential" in name
                for name in params
            ), method

    def test_stdout_not_json_object_is_ytdlp_failed(self, monkeypatch):
        patch_run(monkeypatch, ProcStub(stdout="a playlist\nof lines"))
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().dump_single_json(URL)
        assert excinfo.value.reason == "ytdlp_failed"

    def test_stdout_array_is_ytdlp_failed(self, monkeypatch):
        patch_run(monkeypatch, ProcStub(stdout="[1, 2, 3]"))
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().dump_single_json(URL)
        assert excinfo.value.reason == "ytdlp_failed"


class TestDownloadSubtitle:
    def test_manual_track_uses_write_subs(self, monkeypatch, tmp_path):
        argv_log, kwargs_log = patch_run(monkeypatch, ProcStub())
        dest = tmp_path / "subtitle"
        # yt-dlp 产物形态：<dest>.<lang>.<ext>
        (tmp_path / "subtitle.aa.vtt").touch()  # 另一个语言的成品排序更早
        (tmp_path / "subtitle.zh-Hans.aaa").mkdir()
        product = tmp_path / "subtitle.zh-Hans.vtt"
        product.write_text("WEBVTT\n", encoding="utf-8")
        found = make_runner().download_subtitle(URL, "zh-Hans", auto=False, dest=dest)
        assert found == product
        argv = argv_log[0]
        assert argv[1] == "--write-subs"
        assert argv[argv.index("--sub-langs") + 1] == "zh-Hans"
        assert argv[argv.index("--sub-format") + 1] == "json3/vtt"
        assert "--no-playlist" in argv
        assert "--skip-download" in argv
        assert "--ignore-config" in argv
        assert kwargs_log[0]["timeout"] == SUBTITLE_TIMEOUT_S

    def test_auto_track_uses_write_auto_subs(self, monkeypatch, tmp_path):
        argv_log, _ = patch_run(monkeypatch, ProcStub())
        dest = tmp_path / "subtitle"
        (tmp_path / "subtitle.en.json3").write_text('{"events": []}', encoding="utf-8")
        make_runner().download_subtitle(URL, "en", auto=True, dest=dest)
        assert argv_log[0][1] == "--write-auto-subs"
        assert "--ignore-config" in argv_log[0]

    def test_product_missing_is_subtitle_not_found(self, monkeypatch, tmp_path):
        patch_run(monkeypatch, ProcStub())  # 子进程成功但没落产物（轨道列表过期形态）
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().download_subtitle(URL, "zh-Hans", auto=False, dest=tmp_path / "s")
        assert excinfo.value.reason == "subtitle_not_found"

    def test_part_files_ignored(self, monkeypatch, tmp_path):
        """下载中断残留 .part 不算产物（locate 过滤 .part）。"""
        patch_run(monkeypatch, ProcStub())
        dest = tmp_path / "subtitle"
        done = tmp_path / "subtitle.zh-Hans.vtt"
        done.write_text("WEBVTT\n", encoding="utf-8")
        (tmp_path / "subtitle.en.vtt.part").write_text("", encoding="utf-8")
        found = make_runner().download_subtitle(URL, "en", auto=True, dest=dest)
        # 兜底 glob 跳过 .part：en 只有 .part → 找到的是 zh-Hans 成品？
        # （优先 <dest>.en.* 为空 → 兜底 <dest>.* 首个非 part 文件）
        assert found == done


class TestSubprocessFailures:
    def test_timeout_maps_to_network_error(self, monkeypatch):
        patch_run(monkeypatch, raises=subprocess.TimeoutExpired("cmd", 60))
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().dump_single_json(URL)
        assert excinfo.value.reason == "network_error"
        # 超时异常原文含完整 argv——异常不得透传（消息只含 reason）
        assert str(excinfo.value) == "yt-dlp error: network_error"

    def test_oserror_maps_to_ytdlp_missing(self, monkeypatch):
        patch_run(monkeypatch, raises=OSError("no such file"))
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().dump_single_json(URL)
        assert excinfo.value.reason == "ytdlp_missing"

    def test_binary_not_on_path_raises_ytdlp_missing(self, monkeypatch):
        monkeypatch.setattr(runner_mod, "find_ytdlp", lambda: None)
        with pytest.raises(YtDlpCallError) as excinfo:
            YtDlpRunner()
        assert excinfo.value.reason == "ytdlp_missing"

    def test_find_ytdlp_respects_explicit_env_and_fallback(self, monkeypatch, tmp_path):
        from siftark.adapters.ytdlp_output import find_ytdlp

        fake_bin = tmp_path / "yt-dlp"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        assert find_ytdlp(fake_bin) == str(fake_bin)
        assert find_ytdlp(tmp_path / "nonexistent") is None
        monkeypatch.setenv("SIFTARK_YTDLP_BIN", str(fake_bin))
        assert find_ytdlp() == str(fake_bin)

    def test_nonzero_exit_message_is_sanitized(self, monkeypatch):
        """stderr 原文（可能含任意上游内容）不透传进异常消息。"""
        patch_run(monkeypatch, ProcStub(returncode=1, stderr="ERROR: [youtube] xxx: Private video"))
        with pytest.raises(YtDlpCallError) as excinfo:
            make_runner().dump_single_json(URL)
        assert str(excinfo.value) == "yt-dlp error: private_video (exit=1)"
        assert "Private video" not in str(excinfo.value)


class TestStderrClassification:
    @pytest.mark.parametrize(
        ("stderr", "expected"),
        [
            ("ERROR: [youtube] dQw: Private video. If you own this video...", "private_video"),
            ("ERROR: [youtube] dQw: Video unavailable", "video_removed"),
            ("ERROR: [youtube] dQw: This video has been removed (violating)", "video_removed"),
            ("ERROR: [youtube] dQw: not available in your country", "geo_blocked"),
            ("ERROR: [youtube] dQw: This content is geo-restricted", "geo_blocked"),
            ("ERROR: [youtube] dQw: Sign in to confirm your age", "age_restricted"),
            ("ERROR: [youtube] dQw: age-restricted video", "age_restricted"),
            ("HTTP Error 429: Too Many Requests", "rate_limited"),
            ("Sign in to confirm you're not a bot", "bot_check"),
            ("ERROR: [youtube] zzz: This video is unavailable", "video_removed"),
            ("ERROR: lecture about geography failed", "ytdlp_failed"),
            ("Failed connecting to proxy port 14290", "ytdlp_failed"),
            ("ModuleNotFoundError: No module named 'yt_dlp'", "ytdlp_env_broken"),
            ("unable to download webpage: network connection refused", "network_error"),
            ("read timed out", "network_error"),
            ("some completely unexpected failure", "ytdlp_failed"),
        ],
    )
    def test_stderr_classification(self, stderr, expected):
        assert classify_stderr(stderr.lower()) == expected

    def test_platform_specific_beats_generic_network(self):
        """「不可用」错误里即便混有 network 字样，也归平台具体因（顺序即优先级）。"""
        assert (
            classify_stderr("video unavailable due to network maintenance".lower())
            == "video_removed"
        )


class TestVersionCache:
    def test_version_cached_per_process_and_invalidated_on_binary_change(
        self, monkeypatch, tmp_path
    ):
        import os

        binary = tmp_path / "yt-dlp"
        binary.write_text("#!/bin/sh\necho 2026.01.01\n", encoding="utf-8")
        argv_log, _ = patch_run(monkeypatch, ProcStub(stdout="2026.01.01\n"))

        r1 = YtDlpRunner(ytdlp_bin=str(binary))
        r2 = YtDlpRunner(ytdlp_bin=str(binary))
        assert r1.version() == "2026.01.01"
        assert r2.version() == "2026.01.01"
        assert len(argv_log) == 1

        # Change mtime/size → cache invalidated automatically.
        binary.write_text("#!/bin/sh\necho 2026.02.02  # upgraded\n", encoding="utf-8")
        st = binary.stat()
        os.utime(binary, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        argv_log2, _ = patch_run(monkeypatch, ProcStub(stdout="2026.02.02\n"))
        assert YtDlpRunner(ytdlp_bin=str(binary)).version() == "2026.02.02"
        assert len(argv_log2) == 1
