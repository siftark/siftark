"""Unit tests for shared safe video cover downloader and thumbnail extraction."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
from PIL import Image

from siftark.adapters.video_cover import VIDEO_COVER_KIND, download_video_cover
from siftark.adapters.youtube.extract import parse_dump_json as parse_yt_meta
from siftark.adapters.youtube.pipeline import capture_youtube_video
from siftark.catalog import init_db
from siftark.identity.parsers import parse
from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.plugins import PlatformPlugin, Plugin, register_plugin
from siftark.policy import PolicyEngine, load_policy
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.network import NetworkGuard


def _png_bytes(width: int = 16, height: int = 9, color=(30, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_policy(tmp_path):
    p = tmp_path / "policy.json"
    data = json.loads(json.dumps(DEFAULT_POLICY_DICT))
    data["secrets_refs"] = {}
    p.write_text(json.dumps(data), encoding="utf-8")
    return load_policy(p)


def _public_guard(policy):
    return NetworkGuard(policy, resolver=lambda _host: ["93.184.216.34"])


def test_yt_thumbnail_candidates_sorted_and_deduped():
    yt = parse_yt_meta(
        {
            "id": "dQw4w9WgXcQ",
            "thumbnails": [
                {
                    "url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/default.jpg",
                    "width": 120,
                    "height": 90,
                },
                {
                    "url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxres.jpg",
                    "width": 1280,
                    "height": 720,
                },
            ],
        }
    )
    assert yt.thumbnail_url == "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxres.jpg"
    assert yt.thumbnail_urls == (
        "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxres.jpg",
        "https://i.ytimg.com/vi/dQw4w9WgXcQ/default.jpg",
    )

    yt_empty = parse_yt_meta({"id": "dQw4w9WgXcQ"})
    assert yt_empty.thumbnail_url is None
    assert yt_empty.thumbnail_urls == ()


def test_download_video_cover_plugin_referer_and_artifact(tmp_path):
    register_plugin(
        Plugin(
            name="cover-test-plugin",
            platforms=(
                PlatformPlugin(
                    id="demo_video",
                    label="DemoVideo",
                    source_kind="demo_video",
                    is_video=True,
                    image_referer_rules=(("cdn.demo-video.example", "https://demo-video.example/"),),
                ),
            ),
        )
    )
    policy = _make_policy(tmp_path)
    seen_headers: list[dict] = []
    png = _png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(req.headers))
        return httpx.Response(200, headers={"content-type": "image/png"}, content=png)

    rid, cid = new_ulid(), new_ulid()
    writer = CaptureWriter(tmp_path, rid, cid)
    rec, err = download_video_cover(
        "demo_video",
        ["//img.cdn.demo-video.example/archive/cover.png"],
        writer,
        policy=policy,
        guard=_public_guard(policy),
        transport=httpx.MockTransport(handler),
    )
    assert err is None
    assert rec is not None
    assert rec.kind == VIDEO_COVER_KIND
    assert rec.path == f"captures/{cid}/assets/cover.png"
    assert seen_headers[0].get("referer") == "https://demo-video.example/"


def test_download_video_cover_rejects_foreign_host_and_corrupt_bytes(tmp_path):
    policy = _make_policy(tmp_path)
    called: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        called.append(str(req.url))
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"not-a-real-png")

    writer = CaptureWriter(tmp_path, new_ulid(), new_ulid())
    rec, err = download_video_cover(
        "youtube",
        ["https://evil.example.com/cover.png"],
        writer,
        policy=policy,
        guard=_public_guard(policy),
        transport=httpx.MockTransport(handler),
    )
    assert rec is None
    assert err == "host_rejected"
    assert called == []

    rec2, err2 = download_video_cover(
        "youtube",
        ["https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"],
        writer,
        policy=policy,
        guard=_public_guard(policy),
        transport=httpx.MockTransport(handler),
    )
    assert rec2 is None
    assert err2 is not None
    assert called == ["https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"]

    rec3, err3 = download_video_cover(
        "youtube",
        [],
        writer,
        policy=policy,
        guard=_public_guard(policy),
        transport=httpx.MockTransport(handler),
    )
    assert rec3 is None and err3 is None


class _FakeYtRunner:
    def __init__(self, meta: dict, subtitle_text: str = "") -> None:
        self._meta = meta
        self._subtitle_text = subtitle_text

    def dump_single_json(self, _url: str) -> dict:
        return json.loads(json.dumps(self._meta))

    def download_subtitle(self, _url: str, lang_key: str, *, auto: bool, dest: Path):
        p = Path(dest).parent / f"{dest.name}.{lang_key}.vtt"
        p.write_text(self._subtitle_text, encoding="utf-8")
        return p

    def version(self) -> str:
        return "2026.07.04"


def _yt_sub_vtt() -> str:
    return "WEBVTT\n\n00:00:00.000 --> 00:01:00.000\nHello world\n"


def _png_transport(png: bytes) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda _req: httpx.Response(200, headers={"content-type": "image/png"}, content=png)
    )


def _fail_cover_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda _req: httpx.Response(404))


def test_youtube_pipeline_cover_matrix_and_zero_video_cache(tmp_path):
    policy = _make_policy(tmp_path)
    guard = _public_guard(policy)
    png = _png_bytes()

    sub_meta = {
        "id": "dQw4w9WgXcQ",
        "title": "YT Demo",
        "uploader": "Channel",
        "duration": 60.0,
        "thumbnail": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
        "subtitles": {"zh-Hans": [{"ext": "vtt", "name": "中文"}]},
        "automatic_captions": {},
    }
    empty_meta = {**sub_meta, "subtitles": {}}

    conn = init_db(tmp_path / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))

    r1 = queue.submit(parse("https://www.youtube.com/watch?v=dQw4w9WgXcQ"))
    o1 = capture_youtube_video(
        conn,
        queue,
        r1.job_id,
        library_root=tmp_path,
        runner=_FakeYtRunner(sub_meta, _yt_sub_vtt()),
        policy=policy,
        cover_guard=guard,
        cover_transport=_png_transport(png),
    )
    assert o1.state is JobState.COMPLETED
    c1 = conn.execute(
        "SELECT coverage_complete, missing FROM captures WHERE capture_id=?",
        (o1.capture_id,),
    ).fetchone()
    assert c1["coverage_complete"] == 1
    assert json.loads(c1["missing"]) == []
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE capture_id=? AND kind='video_cover'",
            (o1.capture_id,),
        ).fetchone()[0]
        == 1
    )

    r2 = queue.submit(parse("https://www.youtube.com/watch?v=abcdefghijk"))
    fail_meta = {**sub_meta, "id": "abcdefghijk"}
    o2 = capture_youtube_video(
        conn,
        queue,
        r2.job_id,
        library_root=tmp_path,
        runner=_FakeYtRunner(fail_meta, _yt_sub_vtt()),
        policy=policy,
        cover_guard=guard,
        cover_transport=_fail_cover_transport(),
    )
    assert o2.state is JobState.COMPLETED
    c2 = conn.execute(
        "SELECT coverage_complete, missing FROM captures WHERE capture_id=?",
        (o2.capture_id,),
    ).fetchone()
    assert c2["coverage_complete"] == 1
    assert json.loads(c2["missing"]) == ["video_cover:http_error"]

    r3 = queue.submit(parse("https://www.youtube.com/watch?v=12345678901"))
    no_sub_meta = {**empty_meta, "id": "12345678901"}
    o3 = capture_youtube_video(
        conn,
        queue,
        r3.job_id,
        library_root=tmp_path,
        runner=_FakeYtRunner(no_sub_meta),
        policy=policy,
        cover_guard=guard,
        cover_transport=_png_transport(png),
    )
    assert o3.state is JobState.AWAITING_DEEP_READ
    c3 = conn.execute(
        "SELECT missing FROM captures WHERE capture_id=?",
        (o3.capture_id,),
    ).fetchone()
    assert json.loads(c3["missing"]) == ["subtitle"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE capture_id=? AND kind='video_cover'",
            (o3.capture_id,),
        ).fetchone()[0]
        == 1
    )

    assert (
        conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE kind IN ('video', 'video_cache', 'audio')"
        ).fetchone()[0]
        == 0
    )
    video_files = [
        p for p in tmp_path.rglob("*") if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".m4a"}
    ]
    assert video_files == []
    conn.close()
