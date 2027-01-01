"""siftark 命令行入口（任务卡 P1-T9）：argparse 子命令薄壳。

子命令全部只调 :class:`~siftark.service.ClipService`，本层零业务逻辑。
``main()`` 保持在包顶层可导入（pyproject 入口 ``siftark = siftark.cli:main``）。
"""

from siftark.cli.app import TRANSPORT, build_parser, main

__all__ = ["TRANSPORT", "build_parser", "main"]


if __name__ == "__main__":
    raise SystemExit(main())
