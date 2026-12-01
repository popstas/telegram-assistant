"""Atomic management of configured account profiles and their local sessions."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path

import yaml
from filelock import FileLock

from telegram_assistant.config.loader import CWD_CONFIG_PATH, resolve_config_path
from telegram_assistant.config.models import AppConfig


def config_path(path: Path | None) -> Path:
    return Path(path or resolve_config_path() or CWD_CONFIG_PATH).expanduser().resolve()


def _read(path: Path) -> dict:
    if not path.exists():
        raise ValueError("Config file does not exist")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Config must be a mapping")
    AppConfig.model_validate(data)
    # YAML aliases must not link profile objects during edits.
    return {k: copy.deepcopy(v) for k, v in data.items()} | {
        "accounts": {k: copy.deepcopy(v) for k, v in data.get("accounts", {}).items()}
    }


def _write(path: Path, data: dict) -> None:
    AppConfig.model_validate(data)
    encoded = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode("utf-8")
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
    root = Path(accounts_dir or "accounts").expanduser().resolve()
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
            and not data["accounts"]
            and not data.get("account_registry_enabled", False)
        )
        if legacy and account_id == "default":
            raise ValueError("The default ID already belongs to the legacy account")
        if data and account_id in data["accounts"]:
            raise ValueError("Account already exists")
        if data and account_id in data.get("retired_account_ids", []):
            raise ValueError("Account ID was retired; choose a new ID")
        base = (
            copy.deepcopy(data["telegram"])
            if data
            else {
                "api_id": 0,
                "api_hash": "",
                "session_path": str(session),
                "default_chat_folder": {"folder_name": "Clients"},
            }
        )
        profile = copy.deepcopy(base)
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
        if legacy:
            data["accounts"]["default"] = copy.deepcopy(base)
            data["default_account"] = "default"
        data["account_registry_enabled"] = True
        data["accounts"][account_id] = profile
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
        try:
            if source is not None:
                _bundle(bundle_source, stage / "originals", metadata_path)
                await import_session(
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
        return {"status": "added", **result}

    if dry_run:
        return await perform()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(path) + ".lock", thread_local=False)
    acquiring = asyncio.create_task(asyncio.to_thread(lock.acquire))
    try:
        await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        await acquiring
        lock.release()
        raise
    try:
        return await perform()
    finally:
        lock.release()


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
        accounts = data["accounts"]
        if not accounts and not data.get("account_registry_enabled", False):
            accounts["default"] = copy.deepcopy(data["telegram"])
            data.setdefault("default_account", "default")
        if account_id not in accounts:
            raise ValueError("Unknown account")
        roles = data.get("roles", {})
        data["account_registry_enabled"] = True
        if action == "remove":
            if any(account_id in ids for ids in roles.values()):
                raise ValueError("Account is assigned to a role; unassign it first")
            del accounts[account_id]
            data.setdefault("retired_account_ids", []).append(account_id)
        elif action in ("enable", "disable"):
            accounts[account_id]["enabled"] = action == "enable"
        elif action == "set-default":
            if not accounts[account_id].get("enabled", True):
                raise ValueError("Cannot select a disabled account")
            data["default_account"] = account_id
        elif action in ("assign-role", "unassign-role"):
            if not role or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", role):
                raise ValueError("Invalid role")
            roles = data.setdefault("roles", {})
            ids = list(roles.get(role, []))
            roles[role] = ids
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
        telegram = data["accounts"][selected] if has_account_registry(model) else data["telegram"]
        access = telegram.get("access")
        if access is None:
            access = {"rules": []}
            telegram["access"] = access
        access.setdefault("rules", []).append(copy.deepcopy(rule))
        _write(path, data)
        return {"config_path": str(path), "rule_count": len(access["rules"])}
