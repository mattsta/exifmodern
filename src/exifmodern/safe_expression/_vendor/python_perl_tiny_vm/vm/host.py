"""Account-name lookups behind ``getpwuid`` / ``getgrgid``.

This is the VM's only contact with the host, and :class:`ExecutionPolicy` can disable it.
Platforms without POSIX account databases behave as if every id were unknown.
"""

from __future__ import annotations

try:
    import grp
    import pwd
except ImportError:  # pragma: no cover - Windows
    HAS_ACCOUNT_DATABASE = False
else:
    HAS_ACCOUNT_DATABASE = True

_ID_MASK = 0xFFFF_FFFF  # uid_t and gid_t are unsigned, so -2 means "nobody".


def group_name_or_none(group_id: int) -> str | None:
    if not HAS_ACCOUNT_DATABASE:
        return None
    try:
        return grp.getgrgid(group_id & _ID_MASK).gr_name
    except KeyError, OverflowError:
        return None


def user_name_or_none(user_id: int) -> str | None:
    if not HAS_ACCOUNT_DATABASE:
        return None
    try:
        return pwd.getpwuid(user_id & _ID_MASK).pw_name
    except KeyError, OverflowError:
        return None
