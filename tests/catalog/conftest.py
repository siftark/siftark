"""tests/catalog 公共夹具：全部离线，只用 tmp_path 临时库，不触碰真实库根。"""

import pytest

from siftark.catalog import init_db


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "catalog.sqlite"


@pytest.fixture
def db(db_path):
    """已建到最新版本的 catalog 连接（用后关闭）。"""
    conn = init_db(db_path)
    yield conn
    conn.close()
