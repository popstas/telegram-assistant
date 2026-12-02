import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from telegram_assistant.persistence.schema import SCHEMA_VERSION, bootstrap


@pytest.mark.parametrize('state', ['new', 'empty_wal', 'legacy'])
def test_parallel_bootstrap_of_fresh_and_legacy_wal_databases(tmp_path, state):
    path = tmp_path / 'state.db'
    if state == 'legacy':
        bootstrap(path)
        with sqlite3.connect(path) as db:
            db.execute('ALTER TABLE operations DROP COLUMN account_id')
            db.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
            db.execute("INSERT INTO operations VALUES ('old', 'kind', 'pending', 'key', '{}', NULL, NULL, 'now', 'now')")
    elif state == 'empty_wal':
        with sqlite3.connect(path) as db:
            db.execute('PRAGMA journal_mode=WAL')
    barrier = Barrier(10)

    def open_database(_):
        barrier.wait(timeout=10)
        bootstrap(path)

    with ThreadPoolExecutor(max_workers=10) as executor:
        list(executor.map(open_database, range(10)))
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        assert 'account_id' in {row[1] for row in db.execute('PRAGMA table_info(operations)')}
        if state == 'legacy':
            assert db.execute("SELECT account_id FROM operations WHERE id='old'").fetchone()[0] == 'default'


@pytest.mark.parametrize('legacy', [False, True])
def test_parallel_process_bootstrap(tmp_path, legacy):
    import subprocess
    import sys
    import time

    path = tmp_path / 'shared.db'
    if legacy:
        bootstrap(path)
        with sqlite3.connect(path) as db:
            db.execute('ALTER TABLE operations DROP COLUMN account_id')
            db.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
    script = '''
import sys
import time
from pathlib import Path
from telegram_assistant.persistence.schema import bootstrap
path, ready, start = map(Path, sys.argv[1:])
ready.touch()
deadline = time.monotonic() + 15
while not start.exists():
    if time.monotonic() > deadline:
        raise TimeoutError('start signal not received')
    time.sleep(0.01)
bootstrap(path)
'''
    start = tmp_path / 'start'
    ready = [tmp_path / f'ready-{index}' for index in range(2)]
    processes = [
        subprocess.Popen(
            [sys.executable, '-c', script, str(path), str(marker), str(start)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for marker in ready
    ]
    try:
        deadline = time.monotonic() + 15
        while not all(marker.exists() for marker in ready):
            if time.monotonic() > deadline:
                raise TimeoutError('workers did not start')
            time.sleep(0.01)
        start.touch()
        for process in processes:
            stdout, stderr = process.communicate(timeout=40)
            assert process.returncode == 0, (stdout, stderr)
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate()
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        assert 'account_id' in {row[1] for row in db.execute('PRAGMA table_info(operations)')}
    assert path.with_name(path.name + '.bootstrap.lock').exists()
