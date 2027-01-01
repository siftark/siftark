"""Synthetic RSS to native intake, with a transport that cannot leave this process."""

from __future__ import annotations

import shlex
import sys
import tempfile
import time
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from siftark.application.workspace import Workspace
from siftark.desktop.bridge import serve
from siftark.policy import network
from siftark.service import ClipService, LibraryConfig

ARGS = ["-I", "-B", "-u", "-m", "siftark.desktop.bridge", "--root"]
MARKER = ".native-feed-fixture"
RSS = """<rss version="2.0"><channel><title>周末读本</title>
<item><title>桥下的潮汐，和一条回家的新路</title>
<description>同一条河在一天内有两张面孔。跟着水线走到石桥底下，能看到平时藏在河里的台阶。</description>
<pubDate>Fri, 25 Dec 2026 10:00:00 GMT</pubDate><link>/river</link></item>
<item><title>把还没想明白的问题留在书页间</title>
<description>怎样判断一本书值不值得再读一遍？我给自己留了一张写着问题的书签。</description>
<pubDate>Thu, 24 Dec 2026 10:00:00 GMT</pubDate><link>/books</link></item>
<item><title>城市步行地图 · 冬季刊</title>
<description>沿河漫步的路线、渡口和冬天还能看到日落的地方。</description>
<pubDate>Wed, 23 Dec 2026 10:00:00 GMT</pubDate><link>/map.pdf</link></item>
<item><title>订阅说明</title><link>/saved</link></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><title>纸页与装帧</title>
<entry><title>把街角的一盏灯装订成册</title>
<summary>纸张有自己的时间。试着把每天回家路上遇到的光记在同一本册子里。</summary>
<updated>2026-12-26T09:00:00Z</updated><link href="/binding"/></entry>
<entry><title>另一份桥下笔记</title>
<updated>2026-12-23T09:00:00Z</updated>
<link href="https://weekly.example/river?utm_source=paper"/></entry></feed>"""
OTHER = """<rss version="2.0"><channel><title>远处来信</title>
<item><title>为什么我们记得这条路</title><link>/letter</link></item>
</channel></rss>"""
TEXT = [
    "我们沿着水边慢慢走，绕过还没开门的咖啡馆。清晨经过石桥时，河水已经退到了桥墩下方。"
    "一排被水磨圆的台阶露出了边缘。我在高处站了几分钟，看一个牵狗的人沿着台阶走到对岸。",
    "那时我才意识到，熟悉的城市在不同的时刻有完全不同的走法。上班的时候我只关心红灯有多长，"
    "这个周末却有时间坐下来，沿着旧石墙分辨前一次涨潮留下的那道暗线。",
    "回家以后，我在地图上画出这条新路，旁边又添了一个时间。天气、水位、树荫、渡船开出的时刻，"
    "都在决定一条路是否真正存在。下次带朋友经过这里，我也想把这段发现的过程讲给他听。",
]


def prepare(root: Path) -> None:
    root.mkdir(mode=0o700)
    (root / MARKER).write_text("synthetic\n")
    service = ClipService(LibraryConfig(root))
    service.save_site("https://weekly.example/saved", title="订阅说明")
    command = shlex.join([sys.executable, "-I", "-B", "-u", str(Path(__file__).resolve())])
    launcher = root / "test-python"
    launcher.write_text("#!/bin/sh\nexec " + command + ' "$@"\n')
    launcher.chmod(0o700)


def run(root: Path) -> None:
    if (root / MARKER).read_text() != "synthetic\n":
        raise ValueError("missing test marker")
    network._default_resolver = lambda host: ["93.184.216.34"]  # type: ignore[assignment]

    requests = []

    def response(req):
        assert req.url.host in {"weekly.example", "paper.example", "studio.example"}
        requests.append(req.url.path)
        with (root / "requests.txt").open("a") as output:
            output.write(f"{req.method} {req.url.path}\n")
        path = req.url.path
        if path == "/atom":
            return httpx.Response(
                200, headers={"Content-Type": "application/atom+xml"}, content=ATOM.encode()
            )
        if path == "/history":
            if requests.count(path) == 1:
                return httpx.Response(503)
            return httpx.Response(
                200, headers={"Content-Type": "application/rss+xml"}, content=OTHER.encode()
            )
        if path == "/feed":
            if requests.count(path) == 3:
                time.sleep(2.5)
            return httpx.Response(
                200, headers={"Content-Type": "application/rss+xml"}, content=RSS.encode()
            )
        if path == "/map.pdf":
            assert req.method == "HEAD"
            return httpx.Response(200, headers={"Content-Type": "application/pdf"})
        if path not in ("/river", "/books", "/binding"):
            return httpx.Response(503)
        if path == "/river":
            time.sleep(1.35)  # enough time for the user to pause the remaining queue
        heading = "桥下的潮汐，和一条回家的新路" if path == "/river" else "重读的书页"
        if path == "/binding":
            heading = "把街角的一盏灯装订成册"
        article = f"<html><head><title>{heading}</title></head><body><article><h1>{heading}</h1>"
        article += "".join(f"<p>{p}</p>" for p in TEXT)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            content=(article + "</article></body></html>").encode(),
        )

    channel = sys.stdout
    with redirect_stdout(sys.stderr):
        service = ClipService(LibraryConfig(root), transport=httpx.MockTransport(response))
        workspace = Workspace(service)
        try:
            serve(workspace, sys.stdin, channel)
        finally:
            workspace.close()


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) != 1 and args[:-1] != ARGS:
        raise SystemExit("use a fresh temporary library")
    root = Path(args[-1]).resolve()
    if not any(
        root.is_relative_to(p.resolve()) for p in (Path("/tmp"), Path(tempfile.gettempdir()))
    ):
        raise SystemExit("only temporary libraries are supported")
    if len(args) == 1:
        prepare(root)
    else:
        run(root)
