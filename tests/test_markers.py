"""验证 live 标记默认排除、显式 -m live 才会执行。

本文件自身的两个用例构成对 pytest 配置的契约测试：
默认跑 `pytest` 时 test_live_sample 被 deselected；`pytest -m live` 时才选中。
"""

import pytest


@pytest.mark.live
def test_live_sample():
    """带 live 标记：默认必须被排除（不触网）。"""


def test_default_sample():
    """无标记：默认必须被执行。"""
