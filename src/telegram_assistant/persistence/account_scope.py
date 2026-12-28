"""Separate account-private caches while keeping operations in the shared DB."""

from hashlib import sha256
from pathlib import Path


def account_cache_path(database_path: Path, account_id: str) -> Path:
    if not account_id:
        raise ValueError("account_id must be non-empty")
    if account_id == "default":
        return Path(database_path)
    path = Path(database_path)
    digest = sha256(account_id.encode("utf-8")).hexdigest()[:24]
    return path.with_name(f"{path.stem}.account-{digest}{path.suffix}")
