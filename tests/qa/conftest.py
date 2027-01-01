"""tests/qa 公共夹具：离线 tmp 库（catalog v2，FTS 触发器活），零网络。

语料 seeding 与 Fake LLM 在同目录 qa_support.py（模块名唯一——顶层
`helpers` 名已被 tests/asr 占用，prepend 导入模式下会串）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from qa_support import QaCorpus, seed_qa_corpus

from siftark.catalog import init_db


@pytest.fixture
def corpus(tmp_path: Path) -> QaCorpus:
    """三资源语料（文章 ord 定位 + 转写时间码定位 + 仅元数据对照）。"""
    conn = init_db(tmp_path / "catalog.sqlite")
    obj = seed_qa_corpus(conn)
    yield obj
    conn.close()
