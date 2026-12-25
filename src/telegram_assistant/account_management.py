"""Atomic management of configured account profiles and their local sessions."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml as pyyaml
from filelock import AsyncFileLock, FileLock
from ruamel.yaml import YAML
from ruamel.yaml.representer import RoundTripRepresenter
from yaml.nodes import ScalarNode

from telegram_assistant.config.loader import (
    CWD_CONFIG_PATH,
    load_config_from_text,
    resolve_config_path,
)
from telegram_assistant.config.models import AppConfig

_YAML11_STR_TAG = "tag:yaml.org,2002:str"


def _needs_yaml11_quote(value: str) -> bool:
    if not value or "\n" in value or "\r" in value:
        return False
    return pyyaml.SafeLoader("").resolve(ScalarNode, value, (True, False)) != _YAML11_STR_TAG


class _Yaml11SafeRepresenter(RoundTripRepresenter):
    """Quote plain scalars that PyYAML (YAML 1.1) would parse as non-strings."""

    def represent_scalar(self, tag, value, style=None, anchor=None):
        if tag == _YAML11_STR_TAG and style is None and _needs_yaml11_quote(value):
            style = "'"
        return super().represent_scalar(tag, value, style=style, anchor=anchor)


def config_path(path: Path | None) -> Path:
    return Path(path or resolve_config_path() or CWD_CONFIG_PATH).expanduser().resolve()


def _yaml() -> YAML:
    yaml = YAML(typ="rt")
    yaml.Representer = _Yaml11SafeRepresenter
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.width = 4096
    return yaml


def _plain_copy(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _plain_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain_copy(item) for item in value]
    return copy.deepcopy(value)


def _iter_merged_mappings(container: Any) -> list[Mapping[Any, Any]]:
    result: list[Mapping[Any, Any]] = []
    for entry in getattr(container, "merge", None) or ():
        merged = entry[1] if isinstance(entry, tuple) and len(entry) == 2 else entry
        if isinstance(merged, Mapping):
            result.append(merged)
    return result


def _count_object_refs(root: Any, target: Any, _seen_containers: set[int] | None = None) -> int:
    if _seen_containers is None:
        _seen_containers = set()
    count = 1 if root is target else 0
    if not isinstance(root, (Mapping, list)):
        return count
    rid = id(root)
    if rid in _seen_containers:
        return count
    _seen_containers.add(rid)
    if isinstance(root, Mapping):
        for v in root.values():
            count += _count_object_refs(v, target, _seen_containers)
        for merged in _iter_merged_mappings(root):
            count += _count_object_refs(merged, target, _seen_containers)
    else:
        for item in root:
            count += _count_object_refs(item, target, _seen_containers)
    return count


def _is_shared_or_merged(root: Any, container: Any, key: str, value: Any) -> bool:
    for merged in _iter_merged_mappings(container):
        if key in merged and merged[key] is value:
            return True
    return _count_object_refs(root, value) > 1


def _read(path: Path) -> Any:
    if not path.exists():
        raise ValueError("Config file does not exist")
    data = _yaml().load(path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise ValueError("Config must be a mapping")
    AppConfig.model_validate(data)
    return data


def _write(path: Path, data: Any) -> None:
    AppConfig.model_validate(data)
    buf = io.StringIO()
    _yaml().dump(data, buf)
    text = buf.getvalue()
    # Re-parse with the live YAML 1.1 loader before replacing the file on disk.
    load_config_from_text(text, source=str(path))
    encoded = text.encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    try:
        os.chmod(name, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _validate_id(account_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", account_id):
        raise ValueError("Invalid account ID")


def _metadata(path: Path | None) -> dict:
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("Metadata must be a JSON object")
    from telegram_assistant.telegram_client.session_import import _profile

    return {**value, **_profile(value)}


def _check_source(source: Path) -> None:
    if source.is_symlink() or not source.exists():
        raise ValueError("Source must exist and must not be a symbolic link")
    if source.is_dir():
        for item in source.rglob("*"):
            if item.is_symlink():
                raise ValueError("Source bundle contains a symbolic link")
            if not (item.is_dir() or item.is_file()):
                raise ValueError("Source bundle contains an unsupported file")
    elif not source.is_file():
        raise ValueError("Source must be a regular file or directory")


def _select_source(source: Path, fmt: str) -> Path:
    if not source.is_dir() or fmt not in ("auto", "session", "telethon", "pyrogram", "auth-key"):
        return source
    from telegram_assistant.telegram_client.session_import import _sqlite_format

    sessions = sorted(source.glob("*.session"))
    groups = {"telethon": [], "pyrogram": []}
    for session in sessions:
        groups[_sqlite_format(session)].append(session)
    order = [fmt] if fmt in groups else ["telethon", "pyrogram"]
    if fmt != "auth-key":
        for kind in order:
            if len(groups[kind]) > 1:
                raise ValueError(
                    "Multiple matching session files found; select a source file explicitly"
                )
            if groups[kind]:
                return groups[kind][0]
    if fmt in ("auto", "auth-key"):
        if fmt == "auto" and ((source / "key_datas").exists() or (source / "tdata").is_dir()):
            return source / "tdata" if (source / "tdata").is_dir() else source
        archives = sorted(source.glob("*.zip")) if fmt == "auto" else []
        if len(archives) > 1:
            raise ValueError("Multiple archives found; select a source file explicitly")
        if archives:
            return archives[0]
        candidates = []
        for item in sorted(source.glob("*.json")):
            value = _metadata(item)
            if "auth_key" in value:
                candidates.append(item)
        if len(candidates) > 1:
            raise ValueError("Multiple credential files found; select a source file explicitly")
        if candidates:
            return candidates[0]
    return source


def _bundle(source: Path, target: Path, metadata: Path | None) -> None:
    target.mkdir(mode=0o700)
    if source.is_dir():
        for item in source.iterdir():
            if item.is_dir():
                shutil.copytree(item, target / item.name, symlinks=False)
            else:
                shutil.copy2(item, target / item.name)
    else:
        shutil.copy2(source, target / source.name)
        sidecar = source.with_suffix(".json")
        if sidecar.exists() and sidecar != source:
            _check_source(sidecar)
            shutil.copy2(sidecar, target / sidecar.name)
    if metadata is not None:
        _check_source(metadata)
        copied = target / metadata.name
        if copied.exists() and (
            not copied.is_file() or copied.read_bytes() != metadata.read_bytes()
        ):
            raise ValueError("Metadata filename conflicts with the source bundle")
        if not copied.exists():
            shutil.copy2(metadata, copied)
    for item in target.rglob("*"):
        os.chmod(item, 0o700 if item.is_dir() else 0o600)


async def add_account(
    account_id: str,
    *,
    config: Path | None = None,
    source: Path | None = None,
    format: str = "auto",
    metadata_path: Path | None = None,
    account_index: int | None = None,
    passcode: str | None = None,
    api_id: int | None = None,
    api_hash_file: Path | None = None,
    accounts_dir: Path | None = None,
    dry_run: bool = False,
) -> dict:
    _validate_id(account_id)
    path = config_path(config)
    root = (
        Path(accounts_dir).expanduser().resolve()
        if accounts_dir is not None
        else (path.parent / "accounts").resolve()
    )
    destination = root / account_id
    session = destination / "session.session"
    bundle_source = source
    if source is not None:
        source = Path(source).expanduser().absolute()
        _check_source(source)
        bundle_source = source
        if source.is_dir() and root.is_relative_to(source.resolve()):
            raise ValueError("Account storage must be outside the source bundle directory")
        source = _select_source(source, format)
    if metadata_path is None and source is not None and source.is_file():
        candidate = source.with_suffix(".json")
        if candidate.exists() and candidate != source:
            metadata_path = candidate
        elif source.suffix.lower() == ".json":
            metadata_path = source
    if metadata_path is not None:
        _check_source(metadata_path)
    metadata = _metadata(metadata_path)
    supplied_hash = api_hash_file.read_text(encoding="utf-8").strip() if api_hash_file else None
    if api_hash_file is not None and not supplied_hash:
        raise ValueError("API hash file is empty")

    async def perform() -> dict:
        data = _read(path) if path.exists() else None
        if destination.exists():
            raise FileExistsError("Account storage already exists")
        legacy = bool(
            data is not None
            and not data.get("accounts")
            and not data.get("account_registry_enabled", False)
        )
        if legacy and account_id == "default":
            raise ValueError("The default ID already belongs to the legacy account")
        if data and account_id in (data.get("accounts") or {}):
            raise ValueError("Account already exists")
        if data and account_id in data.get("retired_account_ids", []):
            raise ValueError("Account ID was retired; choose a new ID")
        base = (
            _plain_copy(data["telegram"])
            if data
            else {
                "api_id": 0,
                "api_hash": "",
                "session_path": str(session),
                "default_chat_folder": {"folder_name": "Clients"},
            }
        )
        profile = _plain_copy(base)
        profile.update(
            {
                "api_id": api_id or metadata.get("api_id") or base.get("api_id"),
                "api_hash": supplied_hash or metadata.get("api_hash") or base.get("api_hash"),
                "session_path": str(session),
                "enabled": True,
            }
        )
        if not profile["api_id"] or not profile["api_hash"]:
            raise ValueError("API ID and API hash are required from metadata, config, or options")
        if data is None:
            base.update({"api_id": profile["api_id"], "api_hash": profile["api_hash"]})
            data = {
                "telegram": base,
                "http": {"bearer_token": secrets.token_urlsafe(32)},
                "accounts": {},
            }
        accounts_map = data.get("accounts")
        if accounts_map is None:
            accounts_map = {}
            data["accounts"] = accounts_map
        elif _count_object_refs(data, accounts_map) > 1:
            accounts_map = _plain_copy(accounts_map)
            data["accounts"] = accounts_map
        if legacy:
            accounts_map["default"] = _plain_copy(data["telegram"])
            data["default_account"] = "default"
        data["account_registry_enabled"] = True
        accounts_map[account_id] = profile
        if not data.get("default_account") and len(data["accounts"]) == 1:
            data["default_account"] = account_id
        AppConfig.model_validate(data)
        result = {
            "account_id": account_id,
            "storage_path": str(destination),
            "session_path": str(session),
        }
        if source is not None:
            from telegram_assistant.telegram_client.session_import import import_session

            if dry_run:
                await import_session(
                    source,
                    session,
                    format=format,
                    metadata_path=metadata_path,
                    account_index=account_index,
                    passcode=passcode,
                    dry_run=True,
                )
        if dry_run:
            return {
                "status": "dry_run",
                "dry_run": True,
                "command": "accounts.add",
                "would": "Add account",
                "resolved": result,
                "planned_actions": ["Create account storage", "Register account"],
                "warnings": [],
            }
        root.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".account-", dir=root))
        moved = False
        import_result: dict[str, Any] = {}
        try:
            if source is not None:
                _bundle(bundle_source, stage / "originals", metadata_path)
                import_result = await import_session(
                    source,
                    stage / "session.session",
                    format=format,
                    metadata_path=metadata_path,
                    account_index=account_index,
                    passcode=passcode,
                    dry_run=False,
                )
            os.rename(stage, destination)
            moved = True
            _write(path, data)
        except BaseException as original:
            cleanup_target = destination if moved else stage
            try:
                resolved = cleanup_target.resolve()
                if resolved == root or not resolved.is_relative_to(root):
                    raise RuntimeError("Account rollback target is outside its storage root")
                shutil.rmtree(cleanup_target)
            except Exception as cleanup_error:
                raise BaseExceptionGroup("Account import and rollback failed", [original, cleanup_error]) from None
            raise
        if source is not None:
            try:
                from telegram_assistant.health import default_database_path
                from telegram_assistant.persistence.rate_gate import RateGateStore
                from telegram_assistant.telegram_client.accounts import (
                    AUTO_CLEAR_QUARANTINE_REASONS,
                    AccountRegistry,
                )
                from telegram_assistant.telegram_client.session_import import (
                    read_session_identity,
                )

                saved_config = AppConfig.model_validate(data)
                db_path = default_database_path(saved_config)
                AccountRegistry(saved_config).clear_quarantine(
                    account_id,
                    database_path=db_path,
                    only_reasons=AUTO_CLEAR_QUARANTINE_REASONS,
                )
                uid, uname = read_session_identity(session)
                if uid is None and isinstance(import_result, dict):
                    raw_id = import_result.get("id")
                    if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
                        uid = raw_id
                if uname is None and isinstance(metadata.get("username"), str):
                    uname = metadata["username"].strip().lstrip("@") or None
                if uid is not None or uname is not None:
                    RateGateStore(db_path).record_account_identity(
                        account_id, user_id=uid, username=uname
                    )
            except Exception:
                pass
        return {"status": "added", **result}

    if dry_run:
        return await perform()
    path.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncFileLock(str(path) + ".lock"):
        return await perform()


def modify_account(
    action: str,
    account_id: str,
    *,
    config: Path | None = None,
    role: str | None = None,
    dry_run: bool = False,
) -> dict:
    _validate_id(account_id)
    path = config_path(config)

    def perform() -> dict:
        data = _read(path)
        accounts = data.get("accounts")
        if accounts is None:
            accounts = {}
            data["accounts"] = accounts
        elif _count_object_refs(data, accounts) > 1:
            accounts = _plain_copy(accounts)
            data["accounts"] = accounts
        if not accounts and not data.get("account_registry_enabled", False):
            accounts["default"] = _plain_copy(data["telegram"])
            data.setdefault("default_account", "default")
        if account_id not in accounts:
            raise ValueError("Unknown account")
        roles = data.get("roles", {})
        data["account_registry_enabled"] = True
        if action == "remove":
            if any(account_id in ids for ids in roles.values()):
                raise ValueError("Account is assigned to a role; unassign it first")
            del accounts[account_id]
            retired = data.get("retired_account_ids")
            if retired is None:
                data["retired_account_ids"] = [account_id]
            elif _count_object_refs(data, retired) > 1:
                data["retired_account_ids"] = [*retired, account_id]
            else:
                retired.append(account_id)
        elif action in ("enable", "disable"):
            if _count_object_refs(data, accounts[account_id]) > 1:
                accounts[account_id] = _plain_copy(accounts[account_id])
            accounts[account_id]["enabled"] = action == "enable"
        elif action == "set-default":
            if not accounts[account_id].get("enabled", True):
                raise ValueError("Cannot select a disabled account")
            data["default_account"] = account_id
        elif action in ("assign-role", "unassign-role"):
            if not role or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", role):
                raise ValueError("Invalid role")
            roles = data.get("roles")
            if roles is None:
                roles = {}
                data["roles"] = roles
            elif _count_object_refs(data, roles) > 1:
                roles = _plain_copy(roles)
                data["roles"] = roles
            existing = roles.get(role)
            if existing is None:
                ids: list[str] = []
                roles[role] = ids
            elif _count_object_refs(data, existing) > 1:
                ids = list(existing)
                roles[role] = ids
            else:
                ids = existing
            if action == "assign-role" and account_id not in ids:
                ids.append(account_id)
            elif action == "unassign-role" and account_id in ids:
                ids.remove(account_id)
            if not ids:
                roles.pop(role, None)
        else:
            raise ValueError("Unknown action")
        if action in ("disable", "remove") and data.get("default_account") == account_id:
            enabled = [key for key, value in accounts.items() if value.get("enabled", True)]
            data["default_account"] = enabled[0] if len(enabled) == 1 else None
        AppConfig.model_validate(data)
        if not dry_run:
            _write(path, data)
            return {"status": action, "account_id": account_id}
        return {
            "status": "dry_run",
            "dry_run": True,
            "command": f"accounts.{action}",
            "would": action,
            "resolved": {"account_id": account_id, "role": role},
            "planned_actions": [action],
            "warnings": [],
        }

    if dry_run:
        return perform()
    with FileLock(str(path) + ".lock"):
        return perform()


def append_access_rule(
    rule: dict, *, account_id: str | None = None, config: Path | None = None
) -> dict:
    """Append a rule under the same lock used by account lifecycle updates."""
    from telegram_assistant.config.models import AccessRule
    from telegram_assistant.telegram_client.accounts import has_account_registry, resolve_account

    AccessRule.model_validate(rule)
    path = config_path(config)
    with FileLock(str(path) + ".lock"):
        data = _read(path)
        model = AppConfig.model_validate(data)
        selected, _ = resolve_account(model, account_id)
        use_registry = has_account_registry(model)
        telegram = data["accounts"][selected] if use_registry else data["telegram"]
        if _count_object_refs(data, telegram) > 1:
            telegram = _plain_copy(telegram)
            if use_registry:
                data["accounts"][selected] = telegram
            else:
                data["telegram"] = telegram
        access = telegram.get("access")
        if access is None:
            access = {"rules": []}
            telegram["access"] = access
        elif _is_shared_or_merged(data, telegram, "access", access):
            access = _plain_copy(access)
            telegram["access"] = access
        rules = access.get("rules")
        if rules is None:
            rules = []
            access["rules"] = rules
        elif _is_shared_or_merged(data, access, "rules", rules):
            rules = _plain_copy(rules)
            access["rules"] = rules
        rules.append(_plain_copy(rule))
        _write(path, data)
        return {"config_path": str(path), "rule_count": len(access["rules"])}
