"""Offline import of authenticated Telethon and Telegram Desktop sessions."""

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

_PROFILE_FIELDS = {
    'api_id': ('api_id', 'app_id'),
    'api_hash': ('api_hash', 'app_hash'),
    'device_model': ('device_model', 'device'),
    'system_version': ('system_version', 'sdk'),
    'app_version': ('app_version',),
    'lang_code': ('lang_code',),
    'system_lang_code': ('system_lang_code',),
    'use_ipv6': ('use_ipv6', 'ipv6'),
    'lang_pack': ('lang_pack',),
    'tz_offset': ('tz_offset',),
}

_REALISTIC_DESKTOP_MODELS = (
    'ThinkPad X1 Carbon',
    'Dell XPS 15',
    'HP EliteBook 840',
    'ASUS ZenBook 14',
    'Lenovo ThinkBook 14',
    'Surface Laptop 5',
    'Acer Swift 3',
    'MSI Prestige 14',
)

DEFAULT_CODE_LOGIN_SYSTEM_VERSION = 'Windows 11'
DEFAULT_CODE_LOGIN_APP_VERSION = '5.10.3'


def generate_device_model(seed: str | int) -> str:
    """Return a deterministic realistic desktop device model for *seed*."""
    digest = hashlib.sha256(str(seed).encode('utf-8')).hexdigest()
    base = _REALISTIC_DESKTOP_MODELS[int(digest[:8], 16) % len(_REALISTIC_DESKTOP_MODELS)]
    suffix = digest[8:12].upper()
    return f'{base} {suffix}'


def _profile(data: object) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError('Session metadata must be a JSON object')
    result = {}
    for target, aliases in _PROFILE_FIELDS.items():
        values = [data[name] for name in aliases if name in data and data[name] is not None]
        if target == 'system_lang_code' and not values and data.get('system_lang_pack'):
            values = [data['system_lang_pack']]
        if not values:
            continue
        if any(value != values[0] for value in values):
            raise ValueError(f'Conflicting metadata fields for {target}')
        value = values[0]
        if target == 'api_id':
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError('Invalid api_id in session metadata')
        elif target == 'tz_offset':
            if isinstance(value, bool) or not isinstance(value, int) or not -50400 <= value <= 50400:
                raise ValueError('Invalid tz_offset in session metadata')
        elif target == 'use_ipv6':
            if not isinstance(value, bool):
                raise ValueError('Invalid use_ipv6 in session metadata')
        elif not isinstance(value, str) or (target != 'lang_pack' and not value.strip()):
            raise ValueError(f'Invalid {target} in session metadata')
        result[target] = value
    if ('api_id' in result) != ('api_hash' in result):
        raise ValueError('Session metadata must include both api_id and api_hash')
    return result


def _read_metadata(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('Cannot read session metadata JSON') from exc
    profile = _profile(data)
    if isinstance(data.get('id'), int) and not isinstance(data['id'], bool) and data['id'] > 0:
        profile['id'] = data['id']
    return profile


def session_file_path(path: str | Path) -> Path:
    path = Path(path).expanduser()
    return path if str(path).endswith('.session') else Path(str(path) + '.session')


def load_session_profile(session_path: str | Path) -> dict[str, object]:
    sidecar = session_file_path(session_path).with_suffix('.json')
    if not sidecar.exists():
        return {}
    result = _read_metadata(sidecar)
    result.pop('id', None)
    return result


def read_session_identity(session_path: str | Path) -> tuple[int | None, str | None]:
    """Read optional ``(user_id, username)`` from a session's JSON sidecar."""
    sidecar = session_file_path(session_path).with_suffix('.json')
    if not sidecar.exists():
        return None, None
    try:
        data = json.loads(sidecar.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    raw_id = data.get('id') if data.get('id') is not None else data.get('user_id')
    user_id = (
        int(raw_id)
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0
        else None
    )
    raw_username = data.get('username')
    username = (
        raw_username.strip().lstrip('@') or None
        if isinstance(raw_username, str)
        else None
    )
    return user_id, username



def ensure_code_login_profile(
    session_path: str | Path,
    api_id: int,
    api_hash: str,
    *,
    device_model: str | None = None,
    system_version: str | None = None,
    app_version: str | None = None,
    lang_code: str = 'en',
    system_lang_code: str = 'en-US',
    tz_offset: int | None = None,
) -> dict[str, object]:
    """Persist a stable realistic device profile sidecar ``.json`` if absent.

    Prevents interactive code logins from falling back to Telethon's default
    fingerprint (``arm64`` / Telethon version) while preserving any existing
    profile sidecar untouched.
    """
    session_file = session_file_path(session_path)
    sidecar = session_file.with_suffix('.json')
    if sidecar.exists():
        return load_session_profile(session_file)
    profile: dict[str, Any] = {
        'api_id': int(api_id),
        'api_hash': str(api_hash),
        'device_model': device_model or generate_device_model(str(session_file)),
        'system_version': system_version or DEFAULT_CODE_LOGIN_SYSTEM_VERSION,
        'app_version': app_version or DEFAULT_CODE_LOGIN_APP_VERSION,
        'lang_code': lang_code,
        'system_lang_code': system_lang_code,
    }
    if tz_offset is not None:
        profile['tz_offset'] = int(tz_offset)
    validated = _profile(profile)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(validated, ensure_ascii=False, indent=2).encode('utf-8')
    try:
        _write_private(sidecar, payload)
    except FileExistsError:
        return load_session_profile(session_file)
    return validated


def _apply_tz_offset(client: Any, tz_offset: int | None) -> None:
    if tz_offset is None:
        return
    init_request = getattr(client, '_init_request', None)
    if init_request is None:
        return
    try:
        from telethon.tl import types

        init_request.params = types.JsonObject(
            [types.JsonObjectValue('tz_offset', types.JsonNumber(int(tz_offset)))]
        )
    except Exception:
        pass


def create_session_client(
    session_path: str,
    api_id: int,
    api_hash: str,
    *,
    proxy: dict | None = None,
    catch_up: bool = False,
    flood_sleep_threshold: int = 10,
    auto_post_login: bool = True,
    tz_offset: int | None = None,
) -> Any:
    """Create a client with the imported profile; lang_pack requires opentele2.

    Defaults ``flood_sleep_threshold=10`` so short Telegram ``FLOOD_WAIT``
    pauses are absorbed automatically by Telethon while longer waits surface
    immediately to :class:`~telegram_assistant.messages.pacing.Pacer`,
    :class:`~telegram_assistant.persistence.rate_gate.RateGateStore`, and alerts.
    """
    profile = load_session_profile(session_path)
    options: dict[str, Any] = {'flood_sleep_threshold': flood_sleep_threshold}
    if catch_up:
        options['catch_up'] = True
    profile.setdefault('api_id', api_id)
    profile.setdefault('api_hash', api_hash)
    profile_tz_offset = profile.pop('tz_offset', None)
    effective_tz_offset = tz_offset if tz_offset is not None else profile_tz_offset
    lang_pack = profile.pop('lang_pack', None)
    if lang_pack:
        try:
            from opentele2.api import APIData
            from opentele2.tl import TelegramClient
        except ImportError as exc:
            raise ValueError('This session requires the optional tdata dependency') from exc
        use_ipv6 = profile.pop('use_ipv6', False)
        api = APIData(**profile, lang_pack=lang_pack)
        client = TelegramClient(
            session_path,
            api=api,
            proxy=proxy,
            use_ipv6=use_ipv6,
            auto_post_login=auto_post_login,
            **options,
        )
        _apply_tz_offset(client, effective_tz_offset)
        return client
    from telethon import TelegramClient

    client = TelegramClient(session_path, proxy=proxy, **profile, **options)
    _apply_tz_offset(client, effective_tz_offset)
    return client


def _snapshot(source: Path, target: Path) -> int:
    if not source.is_file():
        raise ValueError('Source session file does not exist')
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
        with closing(sqlite3.connect(target)) as db:
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Session database failed integrity check')
            versions = db.execute('SELECT version FROM version').fetchall()
            if len(versions) != 1 or not isinstance(versions[0][0], int) or not 1 <= versions[0][0] <= 8:
                raise ValueError('Unsupported Telethon session version')
            version = versions[0][0]
            required = {'version', 'sessions', 'entities'}
            if version >= 2:
                required.add('sent_files')
            if version >= 4:
                required.add('update_state')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not required <= tables:
                raise ValueError('Invalid Telethon session schema')
            columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
            required_columns = {'dc_id', 'server_address', 'port', 'auth_key'}
            if version >= 5:
                required_columns.add('takeout_id')
            if version >= 8:
                required_columns.add('tmp_auth_key')
            if columns != required_columns:
                raise ValueError('Invalid Telethon session schema')
            rows = db.execute('SELECT dc_id, server_address, port, auth_key FROM sessions').fetchall()
        if len(rows) != 1:
            raise ValueError('Session must contain exactly one authorized account')
        dc, address, port, key = rows[0]
        if not isinstance(dc, int) or not 1 <= dc <= 1000:
            raise ValueError('Invalid session data center')
        if not isinstance(address, str) or not address.strip():
            raise ValueError('Invalid session server address')
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError('Invalid session server port')
        if not isinstance(key, bytes) or len(key) != 256:
            raise ValueError('Invalid session auth key; expected an authorized Telethon session')
    except sqlite3.Error as exc:
        raise ValueError('Invalid or corrupt Telethon SQLite session') from exc
    try:
        from telethon.sessions import SQLiteSession

        session = SQLiteSession(str(target))
        session.close()
        with closing(sqlite3.connect(target)) as db:
            expected = {
                'entities': {'id', 'hash', 'username', 'phone', 'name', 'date'},
                'sent_files': {'md5_digest', 'file_size', 'type', 'id', 'hash'},
                'update_state': {'id', 'pts', 'qts', 'date', 'seq'},
            }
            for table, required_columns in expected.items():
                columns = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
                if not required_columns <= columns:
                    raise ValueError('Invalid Telethon session schema')
    except (sqlite3.Error, ValueError, TypeError) as exc:
        raise ValueError('Invalid Telethon session schema') from exc
    return dc


def _write_private(path: Path, content: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(content)


def _record_imported_identity(
    *,
    account_id: str | None,
    database_path: Path | None,
    user_id: int | None,
    username: str | None,
) -> None:
    if not account_id or database_path is None:
        return
    if user_id is None and username is None:
        return
    try:
        from telegram_assistant.persistence.rate_gate import RateGateStore

        RateGateStore(database_path).record_account_identity(
            account_id, user_id=user_id, username=username
        )
    except Exception:
        pass


def import_session_pair(
    source: Path,
    destination: Path,
    *,
    metadata_path: Path | None = None,
    dry_run: bool = False,
    account_id: str | None = None,
    database_path: Path | None = None,
) -> dict[str, object]:
    source, destination = session_file_path(source), session_file_path(destination)
    explicit_metadata = metadata_path is not None
    sidecar = Path(metadata_path).expanduser() if explicit_metadata else source.with_suffix('.json')
    if explicit_metadata and not sidecar.exists():
        raise ValueError('Session metadata file does not exist')
    metadata = _read_metadata(sidecar) if sidecar.exists() else {}
    _, sidecar_username = read_session_identity(sidecar) if sidecar.exists() else (None, None)
    destination_metadata = destination.with_suffix('.json')
    if destination.exists() or destination_metadata.exists():
        raise FileExistsError('Destination session or metadata already exists')
    with tempfile.TemporaryDirectory() as temporary:
        snapshot = Path(temporary) / 'snapshot.session'
        dc = _snapshot(source, snapshot)
        if not dry_run:
            destination.parent.mkdir(parents=True, exist_ok=True)
            lock = destination.with_name(destination.name + '.import-lock')
            try:
                lock.mkdir()
            except FileExistsError as exc:
                raise FileExistsError('Another session import is in progress') from exc
            created: list[Path] = []
            try:
                with tempfile.TemporaryDirectory(dir=lock) as staging:
                    staged_session = Path(staging) / 'session'
                    staged_metadata = Path(staging) / 'metadata'
                    _write_private(staged_session, snapshot.read_bytes())
                    _write_private(
                        staged_metadata,
                        json.dumps(metadata, ensure_ascii=False, indent=2).encode('utf-8'),
                    )
                    for staged, target in (
                        (staged_metadata, destination_metadata),
                        (staged_session, destination),
                    ):
                        os.link(staged, target)
                        created.append(target)
            except BaseException:
                for path in reversed(created):
                    path.unlink(missing_ok=True)
                raise
            finally:
                lock.rmdir()
            uid = metadata.get('id')
            _record_imported_identity(
                account_id=account_id,
                database_path=database_path,
                user_id=uid if isinstance(uid, int) and not isinstance(uid, bool) else None,
                username=sidecar_username,
            )
    return {'dc_id': dc, 'id': metadata.get('id'), 'dry_run': dry_run}


async def import_tdata(
    source: Path,
    destination: Path,
    *,
    account_index: int | None = None,
    passcode: str | None = None,
    dry_run: bool = False,
    device_model: str | None = None,
) -> dict[str, object]:
    try:
        from opentele2.api import API, UseCurrentSession
        from opentele2.exception import OpenTeleException
        from opentele2.td import TDesktop
    except ImportError as exc:
        raise ValueError('TData import requires the optional tdata dependency') from exc
    if not Path(source).expanduser().is_dir():
        raise ValueError('TData directory does not exist')
    try:
        desktop = TDesktop(str(Path(source).expanduser()), passcode=passcode)
    except (Exception, OpenTeleException) as exc:
        raise ValueError('Cannot read TData; check the directory and local passcode') from exc
    accounts = desktop.accounts
    if not accounts:
        raise ValueError('TData contains no accounts')
    if account_index is None:
        if len(accounts) != 1:
            raise ValueError('TData contains multiple accounts; select an account index')
        account_index = 0
    if (
        isinstance(account_index, bool)
        or not isinstance(account_index, int)
        or not 0 <= account_index < len(accounts)
    ):
        raise ValueError(f'Account index must be between 0 and {len(accounts) - 1}')
    account = accounts[account_index]
    with tempfile.TemporaryDirectory() as temporary:
        session = Path(temporary) / 'converted.session'
        try:
            client = await account.ToTelethon(str(session), UseCurrentSession)
            try:
                client.session.save()
            finally:
                client.session.close()
        except OSError:
            raise
        except (Exception, OpenTeleException) as exc:
            raise ValueError('Cannot convert the selected TData account') from exc
        api = API.TelegramDesktop
        metadata = {name: getattr(api, name) for name in _PROFILE_FIELDS if hasattr(api, name)}
        account_api = getattr(account, 'api', None)
        existing_model = device_model or (
            getattr(account_api, 'device_model', None) if account_api is not None else None
        )
        if existing_model and existing_model.strip() and existing_model.strip() != 'Desktop':
            metadata['device_model'] = existing_model.strip()
        elif not metadata.get('device_model') or metadata.get('device_model') == 'Desktop':
            seed = getattr(account, 'UserId', None) or str(destination)
            metadata['device_model'] = generate_device_model(seed)
        metadata['id'] = account.UserId
        session.with_suffix('.json').write_text(json.dumps(metadata), encoding='utf-8')
        return import_session_pair(session, destination, dry_run=dry_run)

# Production endpoints published by Pyrogram's DataCenter implementation:
# https://github.com/pyrogram/pyrogram/blob/master/pyrogram/session/internals/data_center.py
_PRODUCTION_DC = {
    1: '149.154.175.53', 2: '149.154.167.51', 3: '149.154.175.100',
    4: '149.154.167.91', 5: '91.108.56.130',
}


def _input_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError('Cannot read input JSON') from None
    if not isinstance(value, dict):
        raise ValueError('Input JSON must be an object')
    return value


def _positive_integer(value: object, field: str, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise ValueError(f'Invalid {field}')
    return value


def _convert_key(data: dict, profile_data: dict, destination: Path, dry_run: bool) -> dict[str, object]:
    from telethon.crypto import AuthKey
    from telethon.sessions import SQLiteSession

    dc = _positive_integer(data.get('dc_id'), 'dc_id', 1000)
    user_id = data.get('user_id')
    if user_id is not None:
        _positive_integer(user_id, 'user_id', 2**63 - 1)
    encoded = data.get('auth_key')
    if not isinstance(encoded, str) or len(encoded) != 512:
        raise ValueError('Invalid auth key; expected 256 bytes in hexadecimal')
    try:
        key = bytes.fromhex(encoded)
    except ValueError:
        raise ValueError('Invalid auth key; expected 256 bytes in hexadecimal') from None
    if len(key) != 256:
        raise ValueError('Invalid auth key; expected 256 bytes in hexadecimal')
    test_mode = data.get('test_mode', False)
    if not isinstance(test_mode, bool):
        raise ValueError('Invalid test_mode')
    address = data.get('server_address')
    if address is None and not test_mode:
        address = _PRODUCTION_DC.get(dc)
    if not isinstance(address, str) or not address.strip():
        raise ValueError('Explicit server_address is required for test or unknown data centers')
    port = _positive_integer(data.get('port', 443), 'port', 65535)
    profile = _profile(profile_data)
    if user_id is not None:
        profile['id'] = user_id
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / 'converted.session'
        session = SQLiteSession(str(path))
        try:
            session.set_dc(dc, address, port)
            session.auth_key = AuthKey(key)
            session.save()
        finally:
            session.close()
        path.with_suffix('.json').write_text(json.dumps(profile), encoding='utf-8')
        return import_session_pair(path, destination, dry_run=dry_run)


def _sqlite_snapshot(source: Path, target: Path) -> None:
    if not source.is_file():
        raise ValueError('Source session file does not exist')
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True)) as src:
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst)
        with closing(sqlite3.connect(target)) as db:
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Session database failed integrity check')
    except sqlite3.Error:
        raise ValueError('Invalid or corrupt SQLite session') from None


def _sqlite_format(path: Path) -> str:
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
        if 'test_mode' in columns:
            return 'pyrogram'
        return 'telethon'
    except sqlite3.Error:
        raise ValueError('Invalid or corrupt SQLite session') from None


def _pyrogram_data(path: Path, metadata: dict) -> tuple[dict, dict]:
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
            versions = db.execute('SELECT number FROM version').fetchall()
            if versions not in ([(2,)], [(3,)]):
                raise ValueError('Unsupported Pyrogram session version')
            version = versions[0][0]
            expected = {'dc_id', 'test_mode', 'auth_key', 'date', 'user_id', 'is_bot'}
            if version == 3:
                expected.add('api_id')
            if not {'sessions', 'version', 'peers'} <= tables or columns != expected:
                raise ValueError('Invalid Pyrogram session schema')
            api_column = 'api_id' if version == 3 else 'NULL'
            rows = db.execute(f'SELECT dc_id, {api_column}, test_mode, auth_key, user_id, is_bot FROM sessions').fetchall()
    except sqlite3.Error:
        raise ValueError('Invalid Pyrogram session schema') from None
    if len(rows) != 1:
        raise ValueError('Pyrogram session must contain exactly one account')
    dc, api_id, test_mode, key, user_id, is_bot = rows[0]
    if api_id is not None:
        _positive_integer(api_id, 'api_id', 2**31 - 1)
    if test_mode not in (0, 1) or is_bot not in (0, 1):
        raise ValueError('Invalid Pyrogram session flags')
    if not isinstance(key, bytes) or len(key) != 256:
        raise ValueError('Invalid Pyrogram auth key')
    profile = dict(metadata)
    supplied_api_id = profile.get('api_id', profile.get('app_id'))
    if api_id is not None and supplied_api_id is not None and supplied_api_id != api_id:
        raise ValueError('Pyrogram api_id does not match metadata')
    if api_id is not None and ('api_hash' in profile or 'app_hash' in profile) and supplied_api_id is None:
        profile['api_id'] = api_id
    data = {'dc_id': dc, 'user_id': user_id, 'auth_key': key.hex(), 'test_mode': bool(test_mode)}
    for field in ('server_address', 'port'):
        if field in metadata:
            data[field] = metadata[field]
    return data, profile


def _extract_tdata_zip(source: Path, target: Path) -> Path:
    import stat
    import zipfile
    from pathlib import PurePosixPath, PureWindowsPath

    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > 10000 or sum(item.file_size for item in entries) > 512 * 1024 * 1024:
                raise ValueError('TData ZIP exceeds extraction limits')
            seen = set()
            for item in entries:
                name = item.filename.replace('\\', '/')
                path = PurePosixPath(name)
                mode = item.external_attr >> 16
                if (not name or path.is_absolute() or PureWindowsPath(name).drive
                        or '..' in path.parts or any(':' in part for part in path.parts)
                        or stat.S_ISLNK(mode)
                        or (item.file_size > 1024 * 1024 and item.file_size > 1000 * max(item.compress_size, 1))):
                    raise ValueError('Unsafe TData ZIP entry')
                key = str(path).casefold()
                if key in seen:
                    raise ValueError('Duplicate TData ZIP entry')
                seen.add(key)
            archive.extractall(target)
    except (OSError, zipfile.BadZipFile, RuntimeError):
        raise ValueError('Cannot extract TData ZIP') from None
    candidates = [p for p in target.rglob('*') if p.is_dir() and p.name.lower() == 'tdata']
    if (target / 'key_datas').is_file():
        candidates.append(target)
    if len(candidates) != 1:
        raise ValueError('TData ZIP must contain exactly one tdata directory')
    return candidates[0]


async def import_session(
    source: Path, destination: Path, *, format: str = 'auto', metadata_path: Path | None = None,
    account_index: int | None = None, passcode: str | None = None, dry_run: bool = False,
    account_id: str | None = None, database_path: Path | None = None,
) -> dict[str, object]:
    """Import a session offline; key validity and revocation cannot be checked offline."""
    import zipfile

    source = Path(source).expanduser()
    if format not in {'auto', 'session', 'telethon', 'pyrogram', 'tdata', 'auth-key'}:
        raise ValueError('Unsupported session import format')
    metadata = _input_json(Path(metadata_path).expanduser()) if metadata_path is not None else {}
    if format == 'auto':
        if source.is_dir() or zipfile.is_zipfile(source):
            format = 'tdata'
        elif source.suffix.lower() == '.json':
            format = 'auth-key'
        else:
            format = 'session'
    if format == 'tdata':
        override_model = metadata.get('device_model') or metadata.get('device')
        if source.is_dir():
            result = await import_tdata(
                source,
                destination,
                account_index=account_index,
                passcode=passcode,
                dry_run=dry_run,
                device_model=override_model if isinstance(override_model, str) else None,
            )
        else:
            with tempfile.TemporaryDirectory() as temporary:
                extracted = _extract_tdata_zip(source, Path(temporary))
                result = await import_tdata(
                    extracted,
                    destination,
                    account_index=account_index,
                    passcode=passcode,
                    dry_run=dry_run,
                    device_model=override_model if isinstance(override_model, str) else None,
                )
        if not dry_run:
            uid = result.get('id')
            _record_imported_identity(
                account_id=account_id,
                database_path=database_path,
                user_id=uid if isinstance(uid, int) and not isinstance(uid, bool) else None,
                username=metadata.get('username') if isinstance(metadata.get('username'), str) else None,
            )
        return result
    if format == 'auth-key':
        if source.suffix.lower() == '.json':
            data = _input_json(source)
        else:
            try:
                raw = source.read_text(encoding='ascii').strip()
            except (OSError, UnicodeError):
                raise ValueError('Cannot read auth key file') from None
            data = dict(metadata)
            data['auth_key'] = raw
        for field in ('dc_id', 'user_id', 'server_address', 'port', 'test_mode'):
            if field not in data and field in metadata:
                data[field] = metadata[field]
        result = _convert_key(data, {**data, **metadata}, destination, dry_run)
        if not dry_run:
            uid = result.get('id')
            raw_uname = data.get('username') or metadata.get('username')
            _record_imported_identity(
                account_id=account_id,
                database_path=database_path,
                user_id=uid if isinstance(uid, int) and not isinstance(uid, bool) else None,
                username=raw_uname if isinstance(raw_uname, str) else None,
            )
        return result
    source = session_file_path(source)
    with tempfile.TemporaryDirectory() as temporary:
        snapshot = Path(temporary) / 'source.session'
        _sqlite_snapshot(source, snapshot)
        detected = _sqlite_format(snapshot)
        selected = detected if format == 'session' else format
        if selected == 'telethon':
            return import_session_pair(
                source,
                destination,
                metadata_path=metadata_path,
                dry_run=dry_run,
                account_id=account_id,
                database_path=database_path,
            )
        if detected != 'pyrogram':
            raise ValueError('Invalid Pyrogram session schema')
        if metadata_path is None and source.with_suffix('.json').exists():
            metadata = _input_json(source.with_suffix('.json'))
        data, profile = _pyrogram_data(snapshot, metadata)
        result = _convert_key(data, profile, destination, dry_run)
        if not dry_run:
            uid = result.get('id')
            _record_imported_identity(
                account_id=account_id,
                database_path=database_path,
                user_id=uid if isinstance(uid, int) and not isinstance(uid, bool) else None,
                username=metadata.get('username') if isinstance(metadata.get('username'), str) else None,
            )
        return result
