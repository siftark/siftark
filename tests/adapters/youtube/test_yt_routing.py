"""service 平台路由单测：youtube URL → capture_youtube_video 分支（fake runner 注入）。

经 ClipService.capture_url 全链验证（幂等提交 + 路由分派 + next_action 文案），
HTTP transport 不注入——youtube 分支只走 yt-dlp 子进程，走 web 抓取器就会
失败暴露。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from siftark.adapters.youtube.runner import YtDlpCallError
from siftark.service import ClipService, LibraryConfig

VIDEO_ID = "dQw4w9WgXcQ"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"
PLAYLIST_URL = "https://www.youtube.com/playlist?list=PLxyz1234567890abcde"


@pytest.fixture
def make_service(tmp_path: Path, fake_runner, monkeypatch):
    """ClipService 工厂：tmp 假库根 + 注入 FakeRunner + 离线封面/DNS 桩。"""
    import io

    import httpx
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 40, 40)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    def _resolve(host: str) -> list[str]:
        if host in ("ytimg.com", "ggpht.com", "googleusercontent.com") or host.endswith(
            (".ytimg.com", ".ggpht.com", ".googleusercontent.com")
        ):
            return ["93.184.216.34"]
        raise AssertionError(f"unexpected real DNS lookup in yt routing test: {host}")

    monkeypatch.setattr("siftark.policy.network._default_resolver", _resolve)

    def _cover_handler(request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        if host in ("ytimg.com", "ggpht.com", "googleusercontent.com") or host.endswith(
            (".ytimg.com", ".ggpht.com", ".googleusercontent.com")
        ):
            return httpx.Response(200, headers={"content-type": "image/png"}, content=png_bytes)
        raise AssertionError(f"unexpected real HTTP request in yt routing test: {request.url}")

    default_transport = httpx.MockTransport(_cover_handler)

    def _make(runner) -> ClipService:
        return ClipService(
            LibraryConfig(library_root=tmp_path / "libroot"),
            youtube_runner=runner,
            transport=default_transport,
        )

    return _make


class TestRouting:
    def test_watch_url_routes_to_youtube_adapter(self, make_service, fake_runner):
        runner = fake_runner()  # dump_manual：zh-Hans 人工轨
        service = make_service(runner)
        result = service.capture_url(WATCH_URL)

        assert result.duplicate is False
        assert result.state == "completed"
        assert result.next_action == "已入库，可 search/read"
        # 路由证据：runner 收到视频号重建的规范 URL，零 HTTP transport
        assert runner.dump_calls[0]["url"] == WATCH_URL
        assert len(runner.dump_calls) == 1

        # catalog：youtube 资源 + platform_subtitle capture + 阶段 job（T10）
        conn = sqlite3.connect(service.cfg.catalog_path)
        conn.row_factory = sqlite3.Row
        try:
            res = conn.execute(
                "SELECT platform, native_id, part_id, content_type FROM resources "
                "WHERE resource_id=?",
                (result.resource_id,),
            ).fetchone()
            assert tuple(res) == ("youtube", VIDEO_ID, None, "video")
            cap = conn.execute(
                "SELECT coverage_mode, adapter FROM captures WHERE resource_id=?",
                (result.resource_id,),
            ).fetchone()
            assert tuple(cap) == ("platform_subtitle", "youtube")
            stages = conn.execute(
                "SELECT kind FROM jobs WHERE resource_id=? AND kind != 'capture'",
                (result.resource_id,),
            ).fetchall()
            assert {row["kind"] for row in stages} == {"summarize", "index"}
        finally:
            conn.close()

    def test_youtu_be_short_link_same_resource(self, make_service, fake_runner):
        """youtu.be 短链与 watch 长链命中同一资源（identity 层视频号归一）。"""
        runner = fake_runner()
        service = make_service(runner)
        first = service.capture_url(WATCH_URL)
        second = service.capture_url(f"https://youtu.be/{VIDEO_ID}?t=99")
        assert second.duplicate is True
        assert second.resource_id == first.resource_id
        assert len(runner.dump_calls) == 1  # 幂等：零重探测

    def test_playlist_url_needs_client_with_action_text(self, make_service, fake_runner):
        runner = fake_runner()
        service = make_service(runner)
        result = service.capture_url(PLAYLIST_URL)
        assert result.state == "needs_client"
        assert "watch?v=" in result.next_action
        assert runner.dump_calls == []  # 零探测
        status = service.get_status(resource_id=result.resource_id)
        assert status.state == "needs_client"
        assert status.last_error_category == "needs_client"

    @pytest.mark.parametrize(
        ("reason", "expected_state", "note_fragment"),
        [
            ("private_video", "unavailable", "私密"),
            ("video_removed", "unavailable", "删除"),
            ("age_restricted", "unavailable", "年龄验证"),
            ("geo_blocked", "unavailable", "区域限制"),
        ],
    )
    def test_unavailable_notes_are_specific(
        self, make_service, fake_runner, reason, expected_state, note_fragment
    ):
        """不可用四因的 next_action 说明各有专门文案（如实说明，不绕过）。"""
        runner = fake_runner(probe_error=YtDlpCallError(reason))
        service = make_service(runner)
        result = service.capture_url(WATCH_URL)
        assert result.state == expected_state
        assert note_fragment in result.next_action

    def test_network_error_retryable_generic_text(self, make_service, fake_runner):
        runner = fake_runner(probe_error=YtDlpCallError("network_error"))
        service = make_service(runner)
        result = service.capture_url(WATCH_URL)
        assert result.state == "retryable_failure"
        assert "network_error" in result.next_action

    def test_awaiting_deep_read_uses_existing_copy(self, make_service, fake_runner):
        """无字幕视频停授权门：沿用既有深读文案（approve_deep_read）。"""
        runner = fake_runner(meta_fixture="dump_no_subs.json")
        service = make_service(runner)
        result = service.capture_url(WATCH_URL)
        assert result.state == "awaiting_deep_read"
        assert "approve_deep_read" in result.next_action
        assert runner.download_calls == []  # 零字幕下载（更零媒体下载）

    def test_web_regression_with_mock_transport(self, tmp_path, fake_runner):
        """web 分支回归：注入 MockTransport 的服务对文章 URL 仍 completed；
        youtube runner 零调用（分派正确性）。"""
        import httpx

        article_url = "https://blog.example.com/posts/local-first-library"
        html = (
            "<html><body><article>"
            + "<p>本地优先的收藏库回归测试正文，足够长以通过正文校验。</p>" * 20
            + "</article></body></html>"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
            )

        runner = fake_runner()
        service = ClipService(
            LibraryConfig(library_root=tmp_path / "libroot"),
            transport=httpx.MockTransport(handler),
            youtube_runner=runner,
        )
        result = service.capture_url(article_url)
        assert result.state == "completed"
        assert runner.dump_calls == []  # web 资源不触碰 youtube runner

    def test_retry_refetch_reuses_youtube_pipeline(self, make_service, fake_runner):
        """T08 retry/refetch 分派：youtube 失败资源 retry 后走同一管道恢复。"""
        runner = fake_runner(probe_error=YtDlpCallError("network_error"))
        service = make_service(runner)
        first = service.capture_url(WATCH_URL)
        assert first.state == "retryable_failure"

        fixed = fake_runner()  # 同一资源换成功 runner
        service.youtube_runner = fixed
        retried = service.retry_resource(first.resource_id)
        assert retried.ok is True
        assert retried.job_state == "completed"
        assert fixed.dump_calls[0]["url"] == WATCH_URL
