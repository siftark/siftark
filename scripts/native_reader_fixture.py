"""Local bilingual reading fixture, accepted only in a fresh temp directory."""

from __future__ import annotations

import argparse
import io
import json
import tempfile
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image, ImageDraw

from siftark.jobs.worker import StageWorker
from siftark.policy import NetworkGuard
from siftark.service import ClipService, LibraryConfig, translation
from siftark.summarize.llm import LlmCaps

PAIRS = {
    "Listening to a street": "听见一条街",
    "A street sounds different before the shops open. Stand still for a minute. "
    "Can you hear the wheels of a bicycle before you see it?": (
        "商店还没开门，街道的声音就和平时不一样。"
        "站定一分钟，看看能不能先听见车轮声，再看见那辆自行车。"
    ),
    "Return at noon": "正午再来",
    "Start at the same corner and follow the same route. "
    "Mark each sound on the map where you first noticed it, not where it came from.": (
        "从同一个街角出发，再走一遍。每听到一种声音，就把你第一次注意到它时站的位置标在图上。"
    ),
    "Compare the two walks over coffee. The same small square can feel like a different place.": (
        "喝杯咖啡，对照两次散步的记录。同一个小广场，早晚听来像是两个地方。"
    ),
}


class LocalCopy:
    def complete(self, system, user, **kwargs):
        units = json.loads(user)["待翻译"]
        return json.dumps({key: PAIRS[value] for key, value in units.items()}, ensure_ascii=False)

    def caps(self):
        return LlmCaps("fixture", "fixture://local", "bilingual-reading-example")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--pictures", action="store_true")
    parser.add_argument("--long-read", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    if not any(
        root.is_relative_to(base.resolve()) for base in (Path("/tmp"), Path(tempfile.gettempdir()))
    ):
        parser.error("Choose a fresh path in the system temporary directory.")
    root.mkdir(mode=0o700)
    if args.long_read:
        path = root / "码头上的旧钟.md"
        passages = [
            "我们从渡船下来时，码头上的钟还差两分钟才走到整点。"
            "候船室的窗开着，一位老人正在桌边摊开一张旧时刻表。"
        ]
        for n in range(1, 46):
            passages.append(
                f"第 {n} 次靠岸。水面上浮着两三片叶子，和岸边湿漉漉的缆绳一起慢慢晃。"
                "我等到那条船绕过弯道，才沿着石阶向上走，回到街角那座钟楼底下。"
            )
        path.write_text("# 码头上的旧钟\n\n" + "\n\n".join(passages))
        ClipService(LibraryConfig(root)).import_manual_file(path, "https://field.example/pier")
        (root / ".native-reader-fixture").write_text("synthetic\n")
        return
    title, one, heading, two, three = PAIRS
    html = (
        f"<html><head><title>{title}</title></head><body><article>"
        f"<h1>{title}</h1><p>{one}</p><h2>{heading}</h2><p>{two}</p><p>{three}</p>"
        "</article></body></html>"
    )
    if args.pictures:
        html = html.replace(
            "<h2>",
            (
                '<figure><img src="https://field.example/map.png" alt="步行记录" '
                'title="从河边到广场的清晨路线"></figure><h2>'
            ),
        )

    def response(req: httpx.Request) -> httpx.Response:
        if req.url.path != "/map.png":
            return httpx.Response(
                200, text=html, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        pixels = Image.new("RGB", (1440, 620), "#f0eee7")
        draw = ImageDraw.Draw(pixels)
        draw.rounded_rectangle((400, 201, 809, 441), radius=12, fill="#c6dabb")
        for x in range(20, 1451, 200):
            draw.line([(x, 0), (x - 140, 620)], width=17, fill="white")
        for y in range(30, 630, 131):
            draw.line([(0, y), (1440, y + 105)], width=15, fill="white")
        draw.line(
            [(-50, 125), (220, 160), (500, 10), (650, -75)],
            width=170,
            fill="#adcfd8",
            joint="curve",
        )
        walk = [(363, 276), (550, 306), (587, 164), (943, 193), (879, 488), (1220, 511)]
        draw.line(walk, width=12, fill="#b24c2e", joint="curve")
        for x, y in walk:
            draw.ellipse((x - 13, y - 13, x + 13, y + 13), fill="white", outline="#a8452b", width=7)
        data = io.BytesIO()
        pixels.save(data, format="PNG")
        return httpx.Response(200, content=data.getvalue(), headers={"Content-Type": "image/png"})

    mock = httpx.MockTransport(response)
    service = ClipService(LibraryConfig(root), transport=mock)
    assert service.policy.llm is None
    offline = partial(NetworkGuard, resolver=lambda host: ["93.184.216.34"])
    with (
        patch("siftark.service.orchestrator.NetworkGuard", offline),
        patch("siftark.adapters.web.pipeline.NetworkGuard", offline),
    ):
        saved = service.capture_url("https://field.example/notes/sound")
    with service.catalog_connection() as db:
        cid = db.execute(
            "SELECT capture_id FROM captures WHERE resource_id=?", (saved.resource_id,)
        ).fetchone()[0]
        assert translation.request(db, root, cid)["queued"]
    # The worker runs against the in-memory table above. Policy on disk stays unchanged.
    service.policy = replace(
        service.policy,
        permissions_default=replace(service.policy.permissions_default, cloud_processing=True),
    )
    with patch.object(translation, "generate", partial(translation.generate, provider=LocalCopy())):
        event = StageWorker(service, kinds=("translate",)).run_once()[0]
        assert event.outcome == "completed", event.detail
    with service.catalog_connection() as db:
        copy = translation.reading_copy(db, root, saved.resource_id, cid, title)
        assert copy["ready"] and copy["title"] == PAIRS[title]
        assert db.execute("SELECT count(*) FROM llm_requests").fetchone()[0] == 0
    (root / ".native-reader-fixture").write_text("synthetic\n")


if __name__ == "__main__":
    main()
