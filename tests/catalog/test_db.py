"""connect / current_version / init_db 的连接层行为。"""

import sqlite3

from siftark.catalog import connect, current_version, init_db, migrate
from siftark.catalog.schema import MIGRATIONS

LATEST = max(MIGRATIONS)


def test_connect_enables_foreign_keys_every_time(db_path):
    # sqlite3 默认每连接关闭外键，必须每次 connect 都生效（开两个连接各断言一次）
    c1 = connect(db_path)
    c2 = connect(db_path)
    try:
        for conn in (c1, c2):
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        c1.close()
        c2.close()


def test_connect_row_factory_is_row(db_path):
    conn = connect(db_path)
    try:
        assert isinstance(conn.row_factory, type(sqlite3.Row))
        row = conn.execute("SELECT 1 AS one").fetchone()
        assert row["one"] == 1
    finally:
        conn.close()


def test_current_version_fresh_db_is_zero(db_path):
    conn = connect(db_path)
    try:
        assert current_version(conn) == 0
    finally:
        conn.close()


def test_init_db_creates_schema_and_returns_open_connection(db_path):
    conn = init_db(db_path)
    try:
        assert current_version(conn) == LATEST  # R03-T02 起 v5（知识结构与协作存储）
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        row = conn.execute("SELECT COUNT(*) AS n FROM resources").fetchone()
        assert row["n"] == 0
    finally:
        conn.close()


def test_init_db_equivalent_to_connect_then_migrate(db_path):
    conn1 = init_db(db_path)
    conn1.close()
    conn2 = connect(db_path)
    try:
        assert migrate(conn2) == LATEST
        assert current_version(conn2) == LATEST
    finally:
        conn2.close()


def test_connect_and_reading_index_pragmas_and_sqlite_vec(db_path):
    import sqlite_vec

    from siftark.service.backup import WriteCoordinator
    from siftark.service.reading_index import ReadingIndex

    conn = init_db(db_path)
    try:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -4096
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn._siftark_persistent_ro is False
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        assert conn.execute("SELECT vec_version()").fetchone()[0]
    finally:
        conn.close()

    ri = ReadingIndex(db_path, WriteCoordinator())
    try:
        with ri.snapshot() as (ro_conn, _pool):
            assert ro_conn._siftark_persistent_ro is True
            assert ro_conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY
            assert ro_conn.execute("PRAGMA cache_size").fetchone()[0] == -16384
            assert ro_conn.execute("PRAGMA mmap_size").fetchone()[0] == 134217728
    finally:
        ri.close()
    assert ri._db is None
