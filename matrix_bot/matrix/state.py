"""In-memory cache of the state of every room the bot is in, fed by /sync."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

JSON = dict[str, Any]

# Defaults from the Matrix spec for keys missing from m.room.power_levels.
PL_DEFAULTS: dict[str, int] = {
    "ban": 50,
    "kick": 50,
    "redact": 50,
    "invite": 0,
    "events_default": 0,
    "state_default": 50,
    "users_default": 0,
}


# Stand-in for the infinite power level of room creators in room v12+.
CREATOR_LEVEL = 2**53


def creators_are_privileged(room_version: str) -> bool:
    """Room versions where creators have infinite power (MSC4289): v12 and later."""
    if room_version.startswith("org.matrix.hydra"):
        return True
    try:
        return int(room_version) >= 12
    except ValueError:
        return False


@dataclass(slots=True)
class Member:
    membership: str  # join | invite | leave | ban | knock
    sender: str
    prev_membership: str | None = None
    display_name: str | None = None

    def declined_invite(self, user_id: str) -> bool:
        """True if the user rejected an invite (as opposed to leaving the room)."""
        return (
            self.membership == "leave"
            and self.sender == user_id
            and self.prev_membership == "invite"
        )


@dataclass
class RoomState:
    room_id: str
    members: dict[str, Member] = field(default_factory=dict)
    power_levels: JSON = field(default_factory=dict)
    name: str | None = None
    is_space: bool = False
    join_rule: str | None = None
    creator: str | None = None
    # Room v12+ ("hydra"): creators have infinite power and must not appear in `users`.
    creators: frozenset[str] = frozenset()
    # m.space.child / m.space.parent by state key; only events with a non-empty "via".
    children: dict[str, JSON] = field(default_factory=dict)
    parents: dict[str, JSON] = field(default_factory=dict)

    def apply(self, event: JSON) -> str | None:
        """Apply one state event. Returns the event type if it changed anything we track."""
        etype = event.get("type")
        state_key = event.get("state_key")
        if state_key is None or not isinstance(etype, str):
            return None
        content = event.get("content") or {}

        if etype == "m.room.member":
            membership = content.get("membership")
            if not isinstance(membership, str):
                return None
            old = self.members.get(state_key)
            prev = old.membership if old else None
            if prev is None:
                prev_content = (event.get("unsigned") or {}).get("prev_content") or {}
                prev = prev_content.get("membership")
            self.members[state_key] = Member(
                membership=membership,
                sender=str(event.get("sender", "")),
                prev_membership=prev,
                display_name=content.get("displayname"),
            )
            return etype
        if etype in ("m.space.child", "m.space.parent"):
            target = self.children if etype == "m.space.child" else self.parents
            if content.get("via"):
                target[state_key] = copy.deepcopy(content)
            else:  # an empty event (no via) removes the link
                target.pop(state_key, None)
            return etype
        if state_key != "":
            return None
        if etype == "m.room.power_levels":
            self.power_levels = copy.deepcopy(content)
            return etype
        if etype == "m.room.name":
            self.name = content.get("name") or None
            return etype
        if etype == "m.room.create":
            self.is_space = content.get("type") == "m.space"
            self.creator = str(event.get("sender", ""))
            if creators_are_privileged(str(content.get("room_version", "1"))):
                extra = content.get("additional_creators") or []
                self.creators = frozenset(
                    {str(event.get("sender", ""))} | {u for u in extra if isinstance(u, str)}
                )
            else:
                self.creators = frozenset()
            return etype
        if etype == "m.room.join_rules":
            self.join_rule = content.get("join_rule")
            return etype
        return None

    # ---------------------------------------------------------------- power levels

    def pl_value(self, key: str) -> int:
        return _as_int(self.power_levels.get(key), PL_DEFAULTS.get(key, 0))

    def user_level(self, user_id: str) -> int:
        if user_id in self.creators:
            return CREATOR_LEVEL
        users = self.power_levels.get("users") or {}
        if user_id in users:
            return _as_int(users[user_id], 0)
        return self.pl_value("users_default")

    def required_for_state(self, event_type: str) -> int:
        events = self.power_levels.get("events") or {}
        if event_type in events:
            return _as_int(events[event_type], 0)
        return self.pl_value("state_default")

    def membership(self, user_id: str) -> str | None:
        m = self.members.get(user_id)
        return m.membership if m else None


def _as_int(value: Any, default: int) -> int:
    # Power levels may legally be strings in old room versions.
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class StateCache:
    def __init__(self) -> None:
        self.rooms: dict[str, RoomState] = {}
        # True once the cache is known to hold every room the bot is in.
        self.complete = False

    def get(self, room_id: str) -> RoomState | None:
        return self.rooms.get(room_id)

    def room(self, room_id: str) -> RoomState:
        if room_id not in self.rooms:
            self.rooms[room_id] = RoomState(room_id)
        return self.rooms[room_id]

    def forget(self, room_id: str) -> None:
        self.rooms.pop(room_id, None)

    def replace(self, room_id: str, events: list[JSON]) -> RoomState:
        """Replace a room's state with a full state snapshot (e.g. from GET /state)."""
        state = RoomState(room_id)
        for event in events:
            state.apply(event)
        self.rooms[room_id] = state
        return state
