"""The protected monitor needs both sources to retain their WAL across restart."""
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

from tools.deploy_monitor import retain_sources


def test_retain_both_source_wals(tmp_path):
    sources = [tmp_path / name for name in ('scheduler.sqlite3', 'history.sqlite3')]
    with ExitStack() as keepers:
        with ExitStack() as writers:
            for path in sources:
                writer = writers.enter_context(closing(sqlite3.connect(path)))
                writer.execute('PRAGMA journal_mode=WAL')
                writer.execute('CREATE TABLE sample(value)')
            retain_sources(keepers, sources[0])
        for path in sources:
            assert Path(str(path) + '-wal').exists()
            with closing(sqlite3.connect(path, timeout=.1)) as db:
                assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
