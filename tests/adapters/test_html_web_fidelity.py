"""HTML/Markdown fidelity & syndication Accept-Encoding regressions."""

from __future__ import annotations

import gzip

import httpx

from siftark.adapters.web.extract import extract_article
from siftark.adapters.web.syndication import read_index
from siftark.extract.html import extract_content_html


def test_sibling_code_elements_and_data_lang_in_markdown_and_blocks() -> None:
    html = (
        "<html><body><article>"
        "<h1>Code Fidelity Demo</h1>"
        "<p>Lead paragraph explaining the code snippet thoroughly for readability.</p>"
        '<ul class="code-snippet__line-index"><li></li><li>   </li><li><span></span></li></ul>'
        '<pre data-lang="python"><code>import os</code><code>print(os.name)</code>'
        "<code></code><code>done()</code></pre>"
        '<pre><code data-language="bash">echo hi</code>\n'
        '<code data-language="bash">echo bye</code></pre>'
        "<ul><li></li><li>Real item one</li><li>  </li><li>Real item two</li></ul>"
        "<ol><li></li><li>First step</li><li></li><li>Second step</li></ol>"
        "<p>Before<strong> bold text </strong>and<em> italic text </em>after.</p>"
        "<p>Closing paragraph with enough content to guarantee full extraction.</p>"
        "</article></body></html>"
    )
    article = extract_article(html, "https://example.com/post")
    md = article.content_md

    # Sibling <code> inside <pre> joined with \n and data-lang honored; blank line kept
    assert "```python\nimport os\nprint(os.name)\n\ndone()\n```" in md
    # Existing \n tail between sibling <code> not doubled, data-language honored
    assert "```bash\necho hi\necho bye\n```" in md
    # Empty <li> phantom bullets eliminated; real items numbered cleanly
    assert "\n-\n" not in md
    assert not md.startswith("-\n")
    assert "- Real item one\n- Real item two" in md
    assert "1. First step\n2. Second step" in md
    # Trimmed inner spaces outside **...** and *...* for valid CommonMark
    assert "Before **bold text** and *italic text* after." in md
    assert "** bold" not in md and "text **" not in md

    # Structured ContentBlocks in extract/html.py also separate sibling <code> & honor data-lang
    body_html = (
        '<article>'
        '<pre data-lang="python"><code>a = 1</code><code>b = 2</code></pre>'
        '<pre><code data-language="rust">fn main() {}</code>\n<code>// end</code></pre>'
        '</article>'
    )
    res = extract_content_html(body_html)
    code_blocks = [b for b in res.blocks if b.kind == "code_block"]
    assert len(code_blocks) == 2
    assert code_blocks[0].text == "a = 1\nb = 2"
    assert code_blocks[0].meta.get("language") == "python"
    assert code_blocks[1].text == "fn main() {}\n// end"
    assert code_blocks[1].meta.get("language") == "rust"


def test_syndication_sends_gzip_accept_encoding(public_guard) -> None:
    seen_headers: list[str] = []
    rss = (
        b'<rss version="2.0"><channel><title>Compressed Feed</title>'
        b"<item><title>Post</title><link>https://blog.example/post</link></item>"
        b"</channel></rss>"
    )
    compressed = gzip.compress(rss)

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("accept-encoding", ""))
        return httpx.Response(
            200,
            stream=httpx.ByteStream(compressed),
            headers={"Content-Type": "application/rss+xml", "Content-Encoding": "gzip"},
        )

    feed = read_index("https://blog.example/rss.xml", public_guard, httpx.MockTransport(handler))
    assert seen_headers == ["gzip, identity"]
    assert feed["title"] == "Compressed Feed"
    assert len(feed["items"]) == 1
