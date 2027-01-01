"""Run the guarded Mac renderer with isolated, reproducible fixtures and no desktop fallback."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx

from siftark.policy import network
from siftark.service import ClipService, LibraryConfig

SCRIPTS = Path(__file__).resolve().parent
TARGET = SCRIPTS.parent / "desktop-native" / "target"
DEMO = (
    "study",
    "study-small",
    "sequence",
    "sequence-small",
    "compare",
    "compare-small",
    "feed-demo",
    "batch-demo",
    "sample",
    "compact",
    "intake",
    "side-demo",
)
CASES = (
    *DEMO,
    "agent",
    "models",
    "models-small",
    "beside",
    "beside-small",
    "feed",
    "feed-small",
    "batch",
    "reader",
    "pictures",
    "paired",
    "hint",
    "long",
    "limits",
    "appearance",
    "posts",
    "browser",
    "browser-small",
    "workbench",
    "workbench-small",
    "layout-stress",
    "layout-stress-980",
)


def _synth_webp(size: tuple[int, int], color: tuple[int, int, int]) -> bytes:
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, color)
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rounded_rectangle(
        (w // 12, h // 8, w - w // 12, h - h // 8),
        radius=max(6, min(w, h) // 10),
        outline=(255, 255, 255),
        width=max(2, min(w, h) // 40),
    )
    draw.ellipse(
        (w // 3, h // 3, w * 2 // 3, h * 2 // 3),
        fill=(min(255, color[0] + 55), min(255, color[1] + 55), min(255, color[2] + 55)),
    )
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=88)
    return buf.getvalue()


def workbench(root: Path, home: Path) -> None:
    """Synthetic mixed-platform library with avatar, image, quote, replies, and vault evidence."""
    from siftark.adapters.web.article import register_article_capture
    from siftark.adapters.web.extract import ExtractedArticle
    from siftark.application.intake import import_image_payload
    from siftark.extract.result import ExtractResult, RawBlock, finalize_blocks
    from siftark.jobs import new_ulid
    from siftark.objects.writer import CaptureWriter
    from siftark.service import organize

    service = ClipService(LibraryConfig(root))
    vault = home / "siftark-fixture-vault/data"
    avatars = vault / "assets/avatars"
    frames = vault / "assets/frames/910001"
    avatars.mkdir(parents=True)
    frames.mkdir(parents=True)
    (avatars / "designcraft.webp").write_bytes(_synth_webp((96, 96), (52, 92, 168)))
    frame1 = "data/assets/frames/910001/f1.webp"
    frame2 = "data/assets/frames/910001/f2.webp"
    (home / "siftark-fixture-vault" / frame1).write_bytes(
        _synth_webp((480, 270), (36, 48, 72))
    )
    (home / "siftark-fixture-vault" / frame2).write_bytes(
        _synth_webp((480, 270), (42, 74, 86))
    )

    def add_doc(url: str, platform: str, title: str, author: str | None, blocks: list[RawBlock],
                created_at: str, *, missing=(), photos=(), tags=(), adapter="local_import"):
        rid, cid = new_ulid(), new_ulid()
        writer = CaptureWriter(root, rid, cid)
        written = []
        for idx, (fname, data, w, h) in enumerate(photos, 1):
            art = writer.write_artifact("image", fname, data, mime="image/webp", subdir="assets")
            written.append(
                dict(
                    ordinal=idx,
                    path=art.path,
                    status="saved",
                    format="WEBP",
                    width=w,
                    height=h,
                    frames=1,
                )
            )
        import dataclasses

        body_text = "\n\n".join(b.text for b in blocks)
        writer.write_artifact("source_text", "source-text.md", body_text, mime="text/plain")
        manifest = dict(
            schema_version=1,
            resource_id=rid,
            capture_id=cid,
            submitted_url=url,
            resolved_page_url=None,
            canonical_identity=dict(platform=platform, native_id=url, part_id=None),
            content_type="article",
            access_state="public",
            captured_at=created_at,
            published_at=None,
            provenance=dict(adapter=adapter, adapter_revision="1", method="synthetic"),
            coverage=dict(mode="full_text", complete=not missing, missing=list(missing)),
            permissions=dict(asr=False, vision=False, cloud_processing=False),
            artifacts=[dataclasses.asdict(a) for a in writer.artifacts],
            images=written,
            relations=[],
        )
        writer.write_manifest(manifest)
        writer.finish()
        docs, _ = finalize_blocks(blocks)
        with service.catalog_connection() as db, db:
            db.execute(
                "INSERT INTO resources("
                "resource_id,platform,native_id,content_type,title,author,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (rid, platform, url, "article", title, author, created_at),
            )
            register_article_capture(
                db,
                adapter=adapter,
                job_id=None,
                resource_id=rid,
                capture_id=cid,
                submitted_url=url,
                resolved_page_url=None,
                captured_at=created_at,
                published_at=None,
                adapter_revision="1",
                coverage_complete=not missing,
                missing=list(missing),
                capture_rel_dir=f"objects/{rid}/captures/{cid}",
                writer=writer,
                article=ExtractedArticle(title, author, None, "", body_text, []),
                doc_result=ExtractResult(docs),
                access_state="public",
            )
            for tag in tags:
                organize.add_tag(db, rid, tag)

    add_doc(
        "https://x.com/designcraft/status/910001",
        "web",
        "DesignCraft: 拆解现代三栏桌面工作台的阅读节奏",
        "DesignCraft",
        [
            RawBlock(
                "把收藏流从单调的文字列表升级为三栏杂志卡片后，扫读效率提升非常明显。"
                "先用作者头像与平台图标完成第一眼辨识，再把正文精读和深度证据放在右侧原地切换。",
                "paragraph",
                meta={"x_role": "main", "x_post": "910001"},
            ),
            RawBlock(
                "好的个人知识工作台应该克制：冷中性底色衬托图片与文字，而不是用花哨装饰喧宾夺主。",
                "quote",
                meta={"x_role": "quote", "x_post": "900888"},
            ),
            RawBlock(
                "补充一点：窄屏窗口自动收起中栏，把点击切换回整页阅读，这样小屏笔记体验也不会拥挤。",
                "paragraph",
                meta={"x_role": "reply", "x_post": "910002"},
            ),
            RawBlock(
                "另外视频分镜和 GitHub 仓库档案都用卡片展示，"
                "比纯文本堆在一起更容易快速筛出值得深看的项目。",
                "paragraph",
                meta={"x_role": "reply", "x_post": "910003"},
            ),
        ],
        "2026-12-26T12:00:00Z",
        missing=["x_thread_unverified"],
        photos=[("x-0001.webp", _synth_webp((640, 360), (48, 86, 152)), 640, 360)],
        tags=["X 书签"],
        adapter="x_vault",
    )
    add_doc(
        "https://mp.weixin.qq.com/s/sample-editorial-01",
        "weixin_mp",
        "信息整理工具如何保持长期清爽",
        "产品观察室",
        [
            RawBlock("长文阅读讲究稳定的行长和留白，避免频繁打断注意力。", "paragraph"),
            RawBlock(
                "当工具把平台来源、作者与摘要分层摆清楚后，"
                "回到几个月前收藏的文章也能立刻接上上下文。",
                "paragraph",
            ),
        ],
        "2026-12-26T11:30:00Z",
    )
    add_doc(
        "https://github.com/example/clean-notes",
        "web",
        "example/clean-notes · 本地优先的阅读归档工具",
        "example",
        [
            RawBlock(
                "一个注重离线可读性、版本绑定和严格媒体准入的知识库参考实现。",
                "paragraph",
            ),
        ],
        "2026-12-26T11:00:00Z",
    )
    add_doc(
        "https://www.bilibili.com/video/BV1xx411c7mD",
        "bilibili",
        "10 分钟看懂桌面端信息密度设计",
        "界面笔记",
        [
            RawBlock("视频讲解了侧栏、列表与正文三层宽度的常见取舍与折叠策略。", "paragraph"),
        ],
        "2026-12-26T10:30:00Z",
    )
    img_path = root.parent / "diagram.webp"
    img_path.write_bytes(_synth_webp((640, 400), (58, 96, 118)))
    _, img_receipt = import_image_payload(
        service, img_path, "https://example.org/diagram", "布局参考图"
    )
    with service.catalog_connection() as db, db:
        db.execute(
            "UPDATE resources SET created_at=? WHERE resource_id=?",
            ("2026-12-26T10:00:00Z", img_receipt["resource_id"]),
        )

    from siftark.policy import network as _net
    from siftark.service.browser_clips import save_rich_x_clip
    from siftark.service.browser_records import RichXClip

    rich_avatar = _synth_webp((128, 128), (64, 130, 175))
    rich_photo = _synth_webp((640, 360), (92, 118, 148))

    def _mock_x_media(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/profile_images/"):
            return httpx.Response(
                200,
                headers={"content-type": "image/webp"},
                stream=httpx.ByteStream(rich_avatar),
            )
        return httpx.Response(
            200,
            headers={"content-type": "image/webp"},
            stream=httpx.ByteStream(rich_photo),
        )

    rich_clip = RichXClip.model_validate(
        {
            "v": 2,
            "op": "save",
            "mode": "bookmark_rich",
            "url": "https://x.com/pixelnote/status/920001",
            "scope": "detail",
            "main": {
                "id": "920001",
                "handle": "pixelnote",
                "author_name": "PixelNote",
                "text": "随手收藏一条详情页帖子：主帖、引用、配图、视频封面和作者头像一次收齐。",
                "expanded": True,
            },
            "quote": {
                "id": "920002",
                "url": "https://x.com/gridlab/status/920002",
                "handle": "gridlab",
                "author_name": "GridLab",
                "text": "克制的冷中性布局让信息密度与可读性同时在线。",
            },
            "replies": [
                {
                    "id": "920003",
                    "url": "https://x.com/pixelnote/status/920003",
                    "handle": "pixelnote",
                    "author_name": "PixelNote",
                    "text": "作者续帖也会自动归到主帖下方，保留清晰时间线。",
                }
            ],
            "comments": [
                {
                    "id": "920004",
                    "url": "https://x.com/reader_a/status/920004",
                    "handle": "reader_a",
                    "author_name": "阿青",
                    "text": "这条评论单独展示，不会混进作者正文和 AI 摘要里。",
                }
            ],
            "media": [
                {
                    "owner": "920001",
                    "role": "avatar",
                    "ordinal": 1,
                    "url": "https://pbs.twimg.com/profile_images/920001/avatar_400x400.webp",
                },
                {
                    "owner": "920001",
                    "role": "photo",
                    "ordinal": 2,
                    "url": "https://pbs.twimg.com/media/sample-photo.webp",
                },
            ],
            "has_video": True,
        }
    )
    with patch.object(_net, "_default_resolver", lambda host: ["93.184.216.34"]):
        assert (
            save_rich_x_clip(
                LibraryConfig(root), rich_clip, transport=httpx.MockTransport(_mock_x_media)
            )
            == "saved"
        )
    with service.catalog_connection() as db, db:
        db.execute(
            "UPDATE resources SET created_at=? WHERE native_id=?",
            ("2026-12-26T09:00:00Z", "https://x.com/pixelnote/status/920001"),
        )

    post = {
        "tweet_id": "910001",
        "url": "https://x.com/designcraft/status/910001",
        "author": {"screen_name": "designcraft"},
        "full_text": "把收藏流从单调的文字列表升级为三栏杂志卡片后，扫读效率提升非常明显。",
        "images": [],
        "videos": [{"source": "main"}],
        "has_video": True,
        "thread_replies": [
            {
                "tweet_id": "910002",
                "text": "补充一点：窄屏窗口自动收起中栏。",
                "is_author": True,
                "screen_name": "designcraft",
            },
            {
                "tweet_id": "910003",
                "text": "视频分镜和仓库档案都用卡片展示。",
                "is_author": True,
                "screen_name": "designcraft",
            },
        ],
    }
    enriched = dict(
        post,
        video_analysis={
            "has_speech": True,
            "transcript": "三栏布局的关键在于留白、清晰的来源标签与稳定的选中高亮。",
            "visual_breakdown": "两段画面展示卡片流与深度资料切换。",
            "keyframes": [
                {"path": frame1, "timestamp_sec": 8.0, "caption": "左侧导航与卡片流比例"},
                {"path": frame2, "timestamp_sec": 42.0, "caption": "右侧深度资料卡片布局"},
            ],
        },
        external_dossiers=[
            {
                "url": "https://github.com/example/clean-notes",
                "kind": "github",
                "title": "example/clean-notes",
                "fetch_status": "ok",
                "stars": 12400,
                "license": "MIT",
                "last_updated": "2026-12",
                "tech_stack": ["Rust", "Python", "SQLite"],
                "summary": "离线优先的阅读与归档工具。",
            },
            {
                "url": "https://github.com/example/card-grid",
                "kind": "github",
                "title": "example/card-grid",
                "fetch_status": "ok",
                "stars": 3850,
                "license": "Apache-2.0",
                "last_updated": "2026-11",
                "tech_stack": ["TypeScript", "CSS"],
                "summary": "克制的冷中性卡片流排版参考。",
            },
        ],
    )
    (vault / "raw_bookmarks.json").write_text(json.dumps([post], ensure_ascii=False))
    (vault / "enriched_items.json").write_text(json.dumps([enriched], ensure_ascii=False))
    (root / ".native-workbench-fixture").write_text("synthetic\n")


def posts(root: Path) -> None:
    """Two public-format, synthetic posts. No platform request or session."""

    def mock(request: httpx.Request):
        assert request.url.host == "publish.x.com"
        url = request.url.params["url"]
        author = url.split("/")[3]
        return httpx.Response(
            200,
            json={
                "type": "rich",
                "provider_name": "X",
                "author_url": f"https://x.com/{author}",
                "url": url,
                "html": (
                    '<blockquote class="twitter-tweet"><p lang="zh">'
                    "沿着石阶回到河岸。Notebook 里留下了清晨的潮线。</p>"
                    f'&mdash; Example (@{author}) <a href="{url}">December 5, 2026</a></blockquote>'
                ),
            },
        )

    service = ClipService(LibraryConfig(root), transport=httpx.MockTransport(mock))
    with patch.object(network, "_default_resolver", lambda host: ["93.184.216.34"]):
        for index in range(2):
            service.capture_url(f"https://x.com/field_{index}/status/1234567{index}?s=20")
    (root / ".native-post-fixture").write_text("public-text-only\n")


def browser(root: Path) -> None:
    from siftark.service.browser_clips import Clip, save_clip

    cfg = LibraryConfig(root)
    ClipService(cfg)

    def mock(request: httpx.Request):
        assert request.url.host == "publish.x.com"
        url = request.url.params["url"]
        if url.endswith("/81878"):
            return httpx.Response(403)
        return httpx.Response(
            200,
            json={
                "type": "rich",
                "provider_name": "X",
                "author_url": "https://x.com/fieldnotes",
                "url": url,
                "html": (
                    '<blockquote class="twitter-tweet">'
                    "<p>沿着河岸走了一圈，笔记里留下了清晨的潮线。</p>"
                    f'<a href="{url}">December 2026</a></blockquote>'
                ),
            },
        )

    with patch.object(network, "_default_resolver", lambda host: ["93.184.216.34"]):
        for mode, url, title, text in [
            ("link", "https://magazine.example/walk", "周末散步指南", ""),
            (
                "selection",
                "https://paper.example/notes",
                "在城市里听见自然",
                "清晨出发，走到山的另一边。",
            ),
            ("bookmark", "https://x.com/windnotes/status/81878", "", ""),
            (
                "page",
                "https://book.example/light",
                "在一间书店里，重新认识光线",
                "光从窄窗落下来，在书脊上形成一条细线。",
            ),
            ("bookmark", "https://x.com/fieldnotes/status/81879", "", ""),
        ]:
            save_clip(
                cfg,
                Clip(v=1, op="save", mode=mode, url=url, title=title, text=text),
                transport=httpx.MockTransport(mock),
            )
    (root / ".native-browser-fixture").write_text("synthetic\n")


def layout_stress(root: Path, home: Path) -> None:
    """Realistic B站 5-point long CJK summary + WeChat paragraphs for overflow & hover checks."""
    workbench(root, home)
    from siftark.jobs import new_ulid
    from siftark.service import ClipService, LibraryConfig

    service = ClipService(LibraryConfig(root))
    with service.catalog_connection() as db:
        row = db.execute(
            "SELECT r.resource_id, c.capture_id FROM resources r "
            "JOIN captures c ON c.resource_id = r.resource_id "
            "WHERE r.platform = 'bilibili' LIMIT 1"
        ).fetchone()
        assert row is not None
        rid, cid = row["resource_id"], row["capture_id"]
        doc_rows = db.execute(
            "SELECT doc_id FROM documents WHERE capture_id = ? ORDER BY ord",
            (cid,),
        ).fetchall()
        first_doc = doc_rows[0]["doc_id"]
        extra_docs = [
            (
                new_ulid(),
                "paragraph",
                "第一段正文：这是一段带有时间戳的中文长段落，"
                "用来在离屏渲染里实测鼠标悬停时段落悬浮工具栏是否压住首行文字。",
                1,
                15000,
                28000,
            ),
            (
                new_ulid(),
                "paragraph",
                "第二段正文：紧跟在上一段下方，"
                "用来核对段落悬浮工具栏上边界与上一段末行之间是否有清晰留白，不会互相遮挡或裁切。",
                2,
                30000,
                46000,
            ),
            (
                new_ulid(),
                "paragraph",
                "第三段正文：包含长链接 "
                "https://example.com/very/long/unbroken/path/segment/for/gpui/"
                "overflow/verification/20261228 以确保无横向撑爆。",
                3,
                48000,
                62000,
            ),
        ]
        with db:
            for doc_id, kind, text, ord_idx, start_ms, end_ms in extra_docs:
                db.execute(
                    "INSERT INTO documents(doc_id,capture_id,ord,kind,text,origin,start_ms,end_ms) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (doc_id, cid, ord_idx, kind, text, "source", start_ms, end_ms),
                )
            summary_md = "\n".join(
                [
                    "## 一句话速览",
                    (
                        "视频围绕海外平台热传的一个话题展开：有人发帖求助相机在巴黎被盗，"
                        "随即引发“在安全环境里长大的人是否缺乏危险意识”的讨论，"
                        "给出五条需要完整换行而绝不能溢出右侧工具栏的详细要点。"
                    ),
                    "",
                    "## 核心要点",
                    (
                        "- 话题起点是被盗求助与“宝宝论”。视频提出，源头是一个人在巴黎"
                        "把相机放在旁边凳子上几秒内被偷，只想要回内存卡，"
                        "随后引发大量关于海外防盗与安全边界的长篇讨论。"
                        f"[来源1](#rd-{first_doc})"
                    ),
                    (
                        "- 视频引述多国见闻佐证“海外更危险”。视频提出，在街头突发事件里"
                        "当地人立刻避险，而部分游客反应慢半拍；另有说法称去年在多座热门城市"
                        "出现了类似的随身包失窃案例。"
                        f"[来源2](#rd-{extra_docs[0][0]})"
                    ),
                    (
                        "- “渡渡鸟/傻孢子”比喻与其解释。视频介绍渡渡鸟是毛里求斯孤岛上不会飞、"
                        "没有天敌、见人也不逃的温顺鸟类，用来比喻长期生活在稳定治安环境中而缺少街头戒心。"
                        f"[来源3](#rd-{extra_docs[1][0]})"
                    ),
                    (
                        "- 视频借巴黎见闻强化不同环境的风险差。视频引述有常驻博主吐槽"
                        "出门时背包和手机要时刻看紧，不要因为习惯了国内高安全环境就放松警惕，"
                        "尤其是夜间乘车和排队时段。"
                        f"[来源4](#rd-{extra_docs[2][0]})"
                    ),
                    (
                        "- 另一位博主讲述叙事差异与事实核查的重要性，提醒大家阅读长视频与热帖时"
                        "区分个案经历、情绪表达和统计结论，避免被单一标题带节奏，并完整保留核查依据在卡片内。"
                        f"[来源5](#rd-{first_doc})"
                    ),
                ]
            )
            import hashlib

            cap_dir = root / f"objects/{rid}/captures/{cid}"
            summary_rel = f"objects/{rid}/captures/{cid}/summary.md"
            summary_bytes = summary_md.encode("utf-8")
            (cap_dir / "summary.md").write_bytes(summary_bytes)
            summary_sha = hashlib.sha256(summary_bytes).hexdigest()
            db.execute(
                "INSERT INTO artifacts("
                "artifact_id,capture_id,kind,path,mime,bytes,sha256,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    new_ulid(),
                    cid,
                    "summary",
                    summary_rel,
                    "text/markdown",
                    len(summary_bytes),
                    summary_sha,
                    "2026-12-28T12:00:00Z",
                ),
            )


def run(case: str, work: Path) -> None:
    root = work / ("limits" if case == "appearance" else case)
    output = work / f"frames-{case}"
    home = work / f"home-{case}"
    home.mkdir(mode=0o700, exist_ok=True)
    env = {
        key: value for key, value in os.environ.items() if not key.startswith(("CLIP_", "PYTHON"))
    }
    env.update(
        HOME=str(home),
        CLIP_LIBRARY_ROOT=str(root),
        CLIP_NATIVE_QA=str(output),
        CLIP_NATIVE_QA_CASE=case,
        CLIP_NATIVE_PYTHON=sys.executable,
        HF_HUB_OFFLINE="1",
    )
    if case in DEMO:
        env["CLIP_NATIVE_SAMPLE"] = "1"
    elif case in ("browser", "browser-small"):
        browser(root)
        archive = home / "siftark-fixture-vault/data"
        archive.mkdir(parents=True, exist_ok=True)
        post={"tweet_id":"81879","url":"https://x.com/fieldnotes/status/81879",
              "author":{"screen_name":"fieldnotes"},"full_text":"沿着河岸走了一圈，笔记里留下了清晨的潮线。",
              "images":[],"videos":[{"source":"main"}],"has_video":True,
              "thread_replies":[dict(tweet_id="81881",text="白鹭回到了浅滩。",
                                     is_author=True,screen_name="fieldnotes")]}
        analysis=dict(has_speech=True,transcript="白鹭在潮水退去后回到岸边。",
                      visual_breakdown="清晨的河岸。",keyframes=[])
        (archive/"raw_bookmarks.json").write_text(json.dumps([post]))
        (archive/"enriched_items.json").write_text(json.dumps([dict(post,video_analysis=analysis)]))
    elif case in ("workbench", "workbench-small"):
        workbench(root, home)
    elif case in ("layout-stress", "layout-stress-980"):
        layout_stress(root, home)
    elif case == "posts":
        posts(root)
    elif case != "appearance":
        flags = []
        if case in ("agent", "beside", "beside-small", "models", "models-small"):
            fixture = "agent"
        elif case in ("feed", "feed-small", "batch"):
            fixture = "feed"
        elif case == "limits":
            fixture = "settings"
        else:
            fixture = "reader"
            if case in ("pictures", "paired", "hint"):
                flags.append("--pictures")
            if case == "long":
                flags.append("--long-read")
        subprocess.run(
            [sys.executable, "-IB", SCRIPTS / f"native_{fixture}_fixture.py", root, *flags],
            check=True,
            env=env,
        )
        if fixture in ("agent", "feed"):
            env["CLIP_NATIVE_PYTHON"] = str(root / "test-python")

    log = work / f"{case}.log"
    with log.open("x") as stream:
        result = subprocess.run(
            [TARGET / "verify-offscreen", TARGET / "debug" / "siftark-desktop"],
            env=env,
            stdout=stream,
            stderr=subprocess.STDOUT,
        )
    if result.returncode:
        raise SystemExit(f"{case} stopped. See {log}")
    receipt = json.loads(output.with_suffix(".visibility.json").read_text())
    if not receipt["passed"] or receipt["case"] != case:
        raise SystemExit(f"{case} visibility check failed. See {work}")
    print(
        f"{case} passed, {receipt['samples']} samples, "
        f"{receipt['test_process_count_including_guard']} processes, "
        f"session front unchanged={receipt['session_front_unchanged']}",
        flush=True,
    )


def main() -> None:
    selected = os.environ.get("CLIP_NATIVE_QA_CASE", "study")
    if sys.platform != "darwin" or selected not in (*CASES, "all"):
        raise SystemExit("Expected macOS and a known headless case.")
    work = Path(tempfile.mkdtemp(prefix="clip-offscreen-")).resolve()
    print(f"Offscreen evidence: {work}", flush=True)
    # Appearance verifies the dark preference persisted across a service restart.
    if selected == "appearance":
        run("limits", work)
    for case in CASES if selected == "all" else (selected,):
        run(case, work)


if __name__ == "__main__":
    main()
