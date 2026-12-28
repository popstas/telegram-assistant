"""Version-safe builders for Telethon ``ChatAdminRights`` / ``ChatBannedRights``.

Even though the project targets ``telethon>=1.46,<2.0``, filtering constructor
kwargs against ``inspect.signature(...).parameters`` protects against older or
narrowed Telethon builds at runtime:

* Default/unset flags (``False``/``None``) absent from the installed Telethon
  class are omitted rather than raising ``TypeError``.
* Explicitly requested or non-default (truthy) flags absent from the installed
  Telethon class raise ``ValueError`` instead of crashing with ``TypeError`` or
  silently dropping a requested permission change.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from typing import Any


def build_rights(
    rights_cls: type[Any],
    kwargs: Mapping[str, Any],
    *,
    required_flags: Iterable[str] = (),
    optional_flags: Iterable[str] = (),
) -> Any:
    """Build a Telethon rights object safely against its runtime signature."""
    params = inspect.signature(rights_cls.__init__).parameters
    has_var_kw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if has_var_kw:
        return rights_cls(**dict(kwargs))

    supported = {name for name in params if name != "self"}
    required_set = set(required_flags)
    optional_set = set(optional_flags)

    unsupported: list[str] = []
    filtered: dict[str, Any] = {}
    for key, value in kwargs.items():
        if key in supported:
            filtered[key] = value
        elif key in required_set or (key not in optional_set and bool(value)):
            unsupported.append(key)

    for key in required_set:
        if key not in supported and key not in unsupported:
            unsupported.append(key)

    if unsupported:
        joined = ", ".join(sorted(unsupported))
        raise ValueError(
            f"installed Telethon {rights_cls.__name__} does not support rights flag(s): {joined}"
        )
    return rights_cls(**filtered)


__all__ = ["build_rights"]
