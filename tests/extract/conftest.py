"""tests/extract 公共夹具：全部离线，只读 tests/fixtures/r03/ 冻结文件（零网络）。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

R03_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "r03"


@pytest.fixture
def r03_fixture() -> Callable[[str], str]:
    """按相对名读 r03 冻结 fixture（utf-8 文本），如 "article-structured.html"。"""

    def _load(name: str) -> str:
        return (R03_FIXTURES / name).read_text(encoding="utf-8")

    return _load


@pytest.fixture
def article_html(r03_fixture) -> str:
    return r03_fixture("article-structured.html")


@pytest.fixture
def goat_http_html(r03_fixture) -> str:
    """GOAT 冻结 HTTP 版（V05 反例基线）：readability 只得附录、静态表被丢。"""
    return r03_fixture("goat/http-source.html")
