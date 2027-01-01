from contextlib import contextmanager

import pytest

from siftark.catalog import connect, init_db
from siftark.usage.ledger import UsageRecorder


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "catalog.sqlite"
    init_db(path).close()

    @contextmanager
    def connections():
        conn = connect(path)
        try:
            yield conn
        finally:
            conn.close()

    return path, connections, UsageRecorder(connections, purpose="chat", run_id="run")
