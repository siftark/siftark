"""Docker-only, offline replacement for the public X embed transport."""

import os
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from siftark.desktop.native_host import main
from siftark.policy import network
from siftark.service import browser_clips


def embed(request):
    assert request.url.host == "publish.x.com"
    assert not ({"cookie", "authorization"} & set(request.headers))
    url = parse_qs(request.url.query.decode())["url"][0]
    profile, number = url.split("/status/")
    if number == "999":
        return httpx.Response(403)
    return httpx.Response(
        200,
        json={
            "url": url,
            "author_url": profile,
            "type": "rich",
            "provider_name": "X",
            "html": f'<blockquote class="twitter-tweet"><p>公开正文 {number}</p>'
            f'<a href="{url}">Today</a></blockquote>',
        },
    )


if __name__ == "__main__":
    if not Path("/.dockerenv").is_file() or os.getenv("CLIP_LIBRARY_ROOT") not in (
        "/tmp/library",
        "/tmp/manual",
        "/tmp/enrolled",
    ):
        raise SystemExit("This test host requires the disposable clipper container.")
    network._default_resolver = lambda host: ["93.184.216.34"]
    fetch = browser_clips.fetch_public_post
    browser_clips.fetch_public_post = lambda url, canonical, *, guard, transport: fetch(
        url, canonical, guard=guard, transport=httpx.MockTransport(embed)
    )
    main()
