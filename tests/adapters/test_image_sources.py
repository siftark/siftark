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
