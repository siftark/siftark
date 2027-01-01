"""包骨架冒烟测试。"""

import siftark
from siftark.cli import main


def test_version_defined():
    assert isinstance(siftark.__version__, str)
    assert siftark.__version__


def test_cli_entrypoint_ok():
    assert main([]) == 0
