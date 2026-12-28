import json
import os
import sqlite3
from contextlib import closing

import pytest

from telegram_assistant.telegram_client.session_import import (
    import_session_pair,
    load_session_profile,
)


def make_session(path, key=b'x' * 256):
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    session = SQLiteSession(str(path))
    session.set_dc(2, '149.154.167.51', 443)
    session.auth_key = AuthKey(key)
    session.save()
    session.close()


def test_import_preserves_safe_profile_and_key(tmp_path):
    source = tmp_path / 'source.session'
    destination = tmp_path / 'out.session'
    make_session(source)
    source.with_suffix('.json').write_text(json.dumps({'app_id': 123, 'app_hash': 'hash', 'device': 'Desktop', 'password': 'secret', 'id': 42}))
    import_session_pair(source, destination)
    assert load_session_profile(destination) == {'api_id': 123, 'api_hash': 'hash', 'device_model': 'Desktop'}
    assert 'password' not in destination.with_suffix('.json').read_text()
    with closing(sqlite3.connect(destination)) as db:
        assert db.execute('SELECT auth_key FROM sessions').fetchone()[0] == b'x' * 256


def test_invalid_session_and_existing_destination_are_rejected(tmp_path):
    source = tmp_path / 'source.session'
    destination = tmp_path / 'out.session'
    make_session(source, b'bad')
    with pytest.raises(ValueError, match='auth'):
        import_session_pair(source, destination)
    assert not destination.exists()
    source.unlink()
    make_session(source)
    destination.write_bytes(b'existing')
    with pytest.raises(FileExistsError):
        import_session_pair(source, destination)
    assert destination.read_bytes() == b'existing'


def test_dry_run_does_not_create_files(tmp_path):
    source = tmp_path / 'source.session'
    make_session(source)
    destination = tmp_path / 'new' / 'out.session'
    import_session_pair(source, destination, dry_run=True)
    assert not destination.parent.exists()


def test_factory_preserves_tdata_profile_without_network(tmp_path):
    pytest.importorskip('opentele2')
    from telegram_assistant.telegram_client.session_import import create_session_client

    session = tmp_path / 'account.session'
    session.with_suffix('.json').write_text(json.dumps({
        'api_id': 2040, 'api_hash': 'abc', 'device_model': 'Desktop',
        'system_version': 'Windows', 'app_version': '7.3', 'lang_pack': 'tdesktop',
        'lang_code': 'en', 'system_lang_code': 'en-US',
    }))
    client = create_session_client(str(session), 100, 'fallback')
    assert client._init_request.api_id == 2040
    assert client._init_request.device_model == 'Desktop'
    assert client._init_request.lang_pack == 'tdesktop'
    client.session.close()


def test_import_includes_uncheckpointed_wal(tmp_path):
    source = tmp_path / 'source.session'
    make_session(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('UPDATE sessions SET auth_key = ?', (b'y' * 256,))
        db.commit()
        destination = tmp_path / 'target.session'
        import_session_pair(source, destination)
        with closing(sqlite3.connect(destination)) as imported:
            assert imported.execute('SELECT auth_key FROM sessions').fetchone()[0] == b'y' * 256


def test_failed_metadata_write_rolls_back_session(tmp_path, monkeypatch):
    source = tmp_path / 'source.session'
    make_session(source)
    destination = tmp_path / 'out.session'
    original_link = os.link

    def fail_session(source_path, target_path, *args, **kwargs):
        if target_path == destination:
            raise OSError('disk full')
        return original_link(source_path, target_path, *args, **kwargs)

    monkeypatch.setattr(os, 'link', fail_session)
    with pytest.raises(OSError, match='disk full'):
        import_session_pair(source, destination)
    assert not destination.exists()
    assert not destination.with_suffix('.json').exists()
    assert not destination.with_name(destination.name + '.import-lock').exists()


async def test_tdata_requires_selection_and_forwards_passcode(tmp_path, monkeypatch):
    pytest.importorskip('opentele2')
    from opentele2 import td

    from telegram_assistant.telegram_client.session_import import import_tdata

    observed = []

    class Desktop:
        def __init__(self, path, passcode=None):
            observed.append(passcode)
            self.accounts = [object(), object()]

    monkeypatch.setattr(td, 'TDesktop', Desktop)
    with pytest.raises(ValueError, match='multiple accounts'):
        await import_tdata(tmp_path, tmp_path / 'out', passcode='local-passcode')
    with pytest.raises(ValueError, match='Account index'):
        await import_tdata(tmp_path, tmp_path / 'out', account_index=2)
    assert observed == ['local-passcode', None]


def test_rejects_sqlite_database_that_only_imitates_session_table(tmp_path):
    source = tmp_path / 'fake.session'
    with closing(sqlite3.connect(source)) as db:
        db.execute('CREATE TABLE version (version integer)')
        db.execute('INSERT INTO version VALUES (8)')
        db.execute('CREATE TABLE sessions (dc_id integer, server_address text, port integer, auth_key blob)')
        db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?)', (2, '149.154.167.51', 443, b'x' * 256))
        db.commit()
    with pytest.raises(ValueError, match='schema'):
        import_session_pair(source, tmp_path / 'out.session')


def test_explicit_missing_inferred_metadata_is_error(tmp_path):
    source = tmp_path / 'source.session'
    make_session(source)
    with pytest.raises(ValueError, match='metadata'):
        import_session_pair(source, tmp_path / 'out.session', metadata_path=source.with_suffix('.json'))


def test_empty_lang_pack_and_ipv6_alias(tmp_path):
    source = tmp_path / 'source.session'
    make_session(source)
    source.with_suffix('.json').write_text(json.dumps({'lang_pack': '', 'ipv6': True}))
    dest = tmp_path / 'out.session'
    import_session_pair(source, dest)
    assert load_session_profile(dest) == {'lang_pack': '', 'use_ipv6': True}


def test_published_files_are_private_on_posix(tmp_path):
    if os.name == 'nt':
        pytest.skip('POSIX file modes are not applicable on Windows')
    source = tmp_path / 'source.session'
    make_session(source)
    dest = tmp_path / 'out.session'
    import_session_pair(source, dest)
    assert dest.stat().st_mode & 0o777 == 0o600
    assert dest.with_suffix('.json').stat().st_mode & 0o777 == 0o600


def test_concurrent_destination_creation_is_not_removed(tmp_path, monkeypatch):
    source = tmp_path / 'source.session'
    make_session(source)
    dest = tmp_path / 'out.session'
    original_link = os.link

    def competing_link(source_path, target_path, *args, **kwargs):
        if target_path == dest:
            dest.write_bytes(b'other importer')
        return original_link(source_path, target_path, *args, **kwargs)

    monkeypatch.setattr(os, 'link', competing_link)
    with pytest.raises(FileExistsError):
        import_session_pair(source, dest)
    assert dest.read_bytes() == b'other importer'
    assert not dest.with_suffix('.json').exists()


async def test_offline_tdata_roundtrip_with_passcode(tmp_path):
    pytest.importorskip('opentele2')
    from opentele2.api import API, UseCurrentSession
    from opentele2.tl import TelegramClient

    from telegram_assistant.telegram_client.session_import import import_tdata

    source = tmp_path / 'source.session'
    make_session(source)
    client = TelegramClient(str(source), api=API.TelegramDesktop)
    client.UserId = 12345
    desktop = await client.ToTDesktop(UseCurrentSession)
    client.session.close()
    tdata = tmp_path / 'tdata'
    assert desktop.SaveTData(str(tdata), passcode='local-passcode')
    destination = tmp_path / 'out.session'
    with pytest.raises(ValueError, match='passcode'):
        await import_tdata(tdata, destination, passcode='wrong')
    result = await import_tdata(tdata, destination, passcode='local-passcode')
    assert result['id'] == 12345
    with closing(sqlite3.connect(destination)) as db:
        assert db.execute('SELECT auth_key FROM sessions').fetchone()[0] == b'x' * 256
    assert load_session_profile(destination)['lang_pack'] == 'tdesktop'


def test_rejects_incomplete_session_columns(tmp_path):
    source = tmp_path / 'broken.session'
    make_session(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute('ALTER TABLE sessions DROP COLUMN tmp_auth_key')
        db.commit()
    with pytest.raises(ValueError, match='schema'):
        import_session_pair(source, tmp_path / 'out.session')


def test_import_migrates_legacy_copy_without_changing_source(tmp_path):
    source = tmp_path / 'old.session'
    make_session(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute('ALTER TABLE sessions DROP COLUMN tmp_auth_key')
        db.execute('UPDATE version SET version = 7')
        db.commit()
    original = source.read_bytes()
    dest = tmp_path / 'out.session'
    import_session_pair(source, dest)
    assert source.read_bytes() == original
    with closing(sqlite3.connect(dest)) as db:
        assert db.execute('SELECT version FROM version').fetchone()[0] == 8
        assert 'tmp_auth_key' in {row[1] for row in db.execute('PRAGMA table_info(sessions)')}


def test_opentele_json_profile_uses_system_lang_fallback(tmp_path):
    pytest.importorskip('opentele2')
    from opentele2.api import API

    source = tmp_path / 'source.session'
    make_session(source)
    data = API.TelegramDesktop().to_json()
    data['system_lang_pack'] = 'legacy'
    source.with_suffix('.json').write_text(json.dumps(data))
    dest = tmp_path / 'out.session'
    import_session_pair(source, dest)
    assert load_session_profile(dest)['system_lang_code'] == data['system_lang_code']
    del data['system_lang_code']
    source.with_suffix('.json').write_text(json.dumps(data))
    dest = tmp_path / 'second.session'
    import_session_pair(source, dest)
    assert load_session_profile(dest)['system_lang_code'] == 'legacy'
