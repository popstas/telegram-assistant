import json
import sqlite3
import zipfile
from contextlib import closing

import pytest

from telegram_assistant.telegram_client.session_import import import_session


def make_pyrogram(path, *, test_mode=0):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, api_id INTEGER, test_mode INTEGER,
          auth_key BLOB, date INTEGER NOT NULL, user_id INTEGER, is_bot INTEGER);
        CREATE TABLE peers (id INTEGER PRIMARY KEY, access_hash INTEGER, type INTEGER NOT NULL,
          username TEXT, phone_number TEXT, last_update_on INTEGER NOT NULL);
        CREATE TABLE version (number INTEGER PRIMARY KEY);
        INSERT INTO version VALUES (3);
        """)
        db.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (2, 123, test_mode, b"x" * 256, 0, 42, 0),
        )
        db.commit()


async def test_pyrogram_auto_converts_without_changing_source(tmp_path):
    source = tmp_path / "input.session"
    make_pyrogram(source)
    original = source.read_bytes()
    metadata = tmp_path / "profile.json"
    metadata.write_text(json.dumps({"api_id": 123, "api_hash": "hash", "device": "Laptop"}))
    destination = tmp_path / "output.session"
    result = await import_session(source, destination, metadata_path=metadata)
    assert result["id"] == 42
    assert source.read_bytes() == original
    with closing(sqlite3.connect(destination)) as db:
        row = db.execute("SELECT dc_id, server_address, auth_key FROM sessions").fetchone()
    assert row == (2, "149.154.167.51", b"x" * 256)
    assert json.loads(destination.with_suffix(".json").read_text())["device_model"] == "Laptop"


async def test_auth_key_json_and_raw_metadata(tmp_path):
    data = {"auth_key": (b"z" * 256).hex(), "dc_id": 5, "user_id": 99}
    source = tmp_path / "key.json"
    source.write_text(json.dumps(data))
    result = await import_session(source, tmp_path / "out.session")
    assert result["id"] == 99
    with closing(sqlite3.connect(tmp_path / "out.session")) as db:
        assert db.execute("SELECT dc_id, auth_key FROM sessions").fetchone() == (5, b"z" * 256)
    raw = tmp_path / "key.txt"
    raw.write_text(data["auth_key"])
    meta = tmp_path / "metadata.json"
    meta.write_text(json.dumps({"dc_id": 5, "user_id": 99}))
    await import_session(raw, tmp_path / "raw.session", format="auth-key", metadata_path=meta)
    assert (tmp_path / "raw.session").exists()


async def test_test_mode_requires_explicit_address(tmp_path):
    source = tmp_path / "input.session"
    make_pyrogram(source, test_mode=1)
    with pytest.raises(ValueError, match="server_address"):
        await import_session(source, tmp_path / "out.session")
    assert not (tmp_path / "out.session").exists()


@pytest.mark.parametrize("name", ["../escape", "/absolute", "C:/escape", "tdata/../../escape"])
async def test_tdata_zip_rejects_unsafe_paths(tmp_path, name):
    source = tmp_path / "input.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(name, "bad")
    with pytest.raises(ValueError, match="ZIP"):
        await import_session(source, tmp_path / "out.session")
    assert not (tmp_path / "escape").exists()


async def test_invalid_key_does_not_disclose_contents(tmp_path):
    source = tmp_path / "key.json"
    source.write_text(json.dumps({"auth_key": "SECRET", "dc_id": 2, "user_id": 1}))
    with pytest.raises(ValueError) as error:
        await import_session(source, tmp_path / "out.session")
    assert "SECRET" not in str(error.value)


async def test_pyrogram_uses_wal_snapshot_and_dry_run(tmp_path):
    source = tmp_path / "input.session"
    make_pyrogram(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("UPDATE sessions SET user_id = 43")
        db.commit()
        dest = tmp_path / "new" / "out.session"
        result = await import_session(source, dest, dry_run=True)
        assert result["id"] == 43
        assert not dest.parent.exists()


async def test_pyrogram_rejects_unknown_version_and_api_mismatch(tmp_path):
    source = tmp_path / "input.session"
    make_pyrogram(source)
    with closing(sqlite3.connect(source)) as db:
        db.execute("UPDATE version SET number = 4")
        db.commit()
    with pytest.raises(ValueError, match="version"):
        await import_session(source, tmp_path / "out.session")
    with closing(sqlite3.connect(source)) as db:
        db.execute("UPDATE version SET number = 3")
        db.commit()
    meta = tmp_path / "profile.json"
    meta.write_text(json.dumps({"api_id": 999, "api_hash": "hash"}))
    with pytest.raises(ValueError, match="api_id"):
        await import_session(source, tmp_path / "out.session", metadata_path=meta)


async def test_zip_rejects_symlink_and_multiple_tdata(tmp_path):
    source = tmp_path / "input.zip"
    info = zipfile.ZipInfo("tdata/link")
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(info, "target")
    with pytest.raises(ValueError, match="ZIP"):
        await import_session(source, tmp_path / "out.session")
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("one/tdata/key_datas", "a")
        archive.writestr("two/tdata/key_datas", "b")
    with pytest.raises(ValueError, match="exactly one"):
        await import_session(source, tmp_path / "out.session")


async def test_zip_tdata_roundtrip(tmp_path):
    pytest.importorskip("opentele2")
    from opentele2.api import API, UseCurrentSession
    from opentele2.tl import TelegramClient
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    source = tmp_path / "source.session"
    session = SQLiteSession(str(source))
    session.set_dc(2, "149.154.167.51", 443)
    session.auth_key = AuthKey(b"x" * 256)
    session.save()
    session.close()
    client = TelegramClient(str(source), api=API.TelegramDesktop)
    client.UserId = 12345
    desktop = await client.ToTDesktop(UseCurrentSession)
    client.session.close()
    folder = tmp_path / "tdata"
    assert desktop.SaveTData(str(folder), passcode="pass")
    archive_path = tmp_path / "input.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for path in folder.rglob("*"):
            if path.is_file():
                archive.write(path, "nested/tdata/" + path.relative_to(folder).as_posix())
    destination = tmp_path / "out.session"
    result = await import_session(archive_path, destination, passcode="pass")
    assert result["id"] == 12345
    with closing(sqlite3.connect(destination)) as db:
        assert db.execute("SELECT auth_key FROM sessions").fetchone()[0] == b"x" * 256


async def test_zip_rejects_windows_alternate_stream(tmp_path):
    source = tmp_path / "input.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("tdata/key_datas:secret", "bad")
    with pytest.raises(ValueError, match="ZIP"):
        await import_session(source, tmp_path / "out.session")


async def test_legacy_pyrogram_v2_uses_supplied_profile(tmp_path):
    import json
    import sqlite3

    source = tmp_path / "old.session"
    make_pyrogram(source)
    with sqlite3.connect(source) as db:
        db.execute("ALTER TABLE sessions DROP COLUMN api_id")
        db.execute("UPDATE version SET number=2")
    metadata = tmp_path / "profile.json"
    metadata.write_text(json.dumps({"app_id": 123, "app_hash": "test-hash"}))
    result = await import_session(source, tmp_path / "out.session", metadata_path=metadata)
    assert result["dry_run"] is False


async def test_auth_key_without_user_id_retains_embedded_profile(tmp_path):
    import json

    from telegram_assistant.telegram_client.session_import import load_session_profile
    source=tmp_path/'key.json'
    source.write_text(json.dumps({'auth_key':'78'*256,'dc_id':4,'app_id':123,'app_hash':'test-hash','device':'Desktop'}))
    destination=tmp_path/'out.session'
    result=await import_session(source,destination)
    assert result['id'] is None
    assert load_session_profile(destination)['api_id']==123
    assert load_session_profile(destination)['device_model']=='Desktop'
