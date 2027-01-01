"""siftark 命令行入口（任务卡 P1-T9）：argparse 子命令薄壳。

子命令全部只调 :class:`~siftark.service.ClipService`，本层零业务逻辑。
``main()`` 保持在包顶层可导入（pyproject 入口 ``siftark = siftark.cli:main``）。
"""

from __future__ import annotations

__all__ = ["TRANSPORT", "build_parser", "main"]


def __getattr__(name: str):
    if name in __all__:
        from siftark.cli import app

        return getattr(app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


if __name__ == "__main__":
    raise SystemExit(__getattr__("main")())
