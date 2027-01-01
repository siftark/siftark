"""Tests for lazy-loaded image extraction across web extract.py branches and chart counts."""

from __future__ import annotations

from siftark.adapters.web.extract import extract_article


def test_web_srcset_and_picture_source_preferred_over_fallback():
    html = """
    <html><head><title>Web Article</title></head><body>
      <article>
        <h1>Web Article</h1>
        <p>
          This is a detailed article with responsive images and an interactive chart
          canvas for regression testing.
        </p>
        <p>
          Second paragraph ensures readability-lxml selects the article cleanly with
          enough text content to pass scoring.
        </p>
        <picture>
          <source srcset="
            https://cdn.example.com/hero-400.jpg 400w,
            https://cdn.example.com/hero-1200.jpg 1200w
          " />
          <img src="/fallback.jpg" alt="Hero" />
        </picture>
        <canvas width="600" height="300"></canvas>
      </article>
    </body></html>
    """
    article = extract_article(html, "https://example.org/post/1")
    assert "https://cdn.example.com/hero-1200.jpg" in article.content_md
    assert article.unrasterized_charts >= 1


def test_srcset_preserves_commas_inside_urls():
    """ADAPT-BUG-08: CDN URLs containing commas (e.g. Cloudinary) are not split."""
    import lxml.html

    from siftark.adapters.web.image_sources import extract_image_url

    el = lxml.html.fromstring(
        '<img srcset="https://res.cloudinary.com/demo/image/upload/w_400,q_auto/sample.jpg 400w, '
        'https://res.cloudinary.com/demo/image/upload/w_800,q_auto/sample.jpg 800w" '
        'src="/fallback.jpg">'
    )
    assert (
        extract_image_url(el, "https://example.org/post/1")
        == "https://res.cloudinary.com/demo/image/upload/w_800,q_auto/sample.jpg"
    )


def test_tiny_gif_placeholder_skipped_for_data_srcset():
    """ADAPT-BUG-20: 1x1 GIF data URI placeholder yields to data-srcset."""
    import lxml.html

    from siftark.adapters.web.image_sources import extract_image_url

    pixel = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
    el = lxml.html.fromstring(
        f'<img src="{pixel}" data-srcset="https://cdn.example.com/real-400.jpg 400w, '
        'https://cdn.example.com/real-1000.jpg 1000w">'
    )
    assert (
        extract_image_url(el, "https://example.org/post/1")
        == "https://cdn.example.com/real-1000.jpg"
    )
