"""DDL baseline verification: required core tables and FTS5 trigram index."""

import re

from siftark.catalog import DDL_VERSION_1


def test_ddl_has_eight_tables():
    tables = {
        "resources",
        "captures",
        "artifacts",
        "jobs",
        "documents",
        "relations",
        "user_notes",
    }
    for name in tables:
        assert re.search(rf"CREATE TABLE {name} \(", DDL_VERSION_1), name
    assert "CREATE VIRTUAL TABLE docs_fts USING fts5(" in DDL_VERSION_1
    # FTS5 外部内容表参数逐项在位
    assert "content='documents'" in DDL_VERSION_1
    assert "content_rowid='rowid'" in DDL_VERSION_1
    assert "tokenize='trigram'" in DDL_VERSION_1
