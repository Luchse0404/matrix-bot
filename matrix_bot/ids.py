"""Validation helpers for Matrix identifiers."""

from __future__ import annotations

import re

# Server name: hostname, IPv4 or [IPv6], optional port.
_SERVER = r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+)(?::\d{1,5})?"
# Historical user IDs may contain more characters than the strict grammar allows,
# so we accept any printable ASCII except ':' in the localpart.
_USER_RE = re.compile(rf"^@[\x21-\x39\x3B-\x7E]+:{_SERVER}$")
_ROOM_RE = re.compile(rf"^![\x21-\x7E]+(?::{_SERVER})?$")  # room v12 IDs have no server part


def is_user_id(value: str) -> bool:
    return len(value) <= 255 and bool(_USER_RE.match(value))


def is_room_id(value: str) -> bool:
    return len(value) <= 255 and bool(_ROOM_RE.match(value))
