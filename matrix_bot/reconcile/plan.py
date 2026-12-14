"""Pure planning: desired state (from the DB snapshot) vs. actual state (from the cache).

No I/O here, so every rule from docs/DESIGN.md §5 and §7 can be unit-tested directly.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any

from matrix_bot.matrix.state import PL_DEFAULTS, RoomState

log = logging.getLogger(__name__)

JSON = dict[str, Any]

# Keys of m.room.power_levels that are dicts of name -> level.
_NESTED_KEYS = ("events", "notifications")


@dataclass(frozen=True)
class RoomSpec:
    room_id: str
    is_space: bool = False
    template: JSON | None = None  # power_levels without "users"
    grants: dict[int, int] = field(default_factory=dict)  # role_id -> power level


@dataclass(frozen=True)
class Snapshot:
    """Everything the reconciler needs from the database, loaded once per batch."""

    bot_id: str
    max_level: int
    root_space_id: str | None
    rooms: dict[str, RoomSpec]  # managed rooms only (the root space included, if managed)
    user_roles: dict[str, frozenset[int]]  # active users (still in the root space)
    departed: frozenset[str]  # users who left the root space (grace period running)
    bans: dict[str, str]  # user_id -> reason

    def level_in(self, spec: RoomSpec, user_id: str) -> int | None:
        """The power level `user_id` should have in the room, or None if they don't belong."""
        if user_id in self.bans or user_id in self.departed:
            return None
        roles = self.user_roles.get(user_id)
        if roles is None:
            return None
        levels = [pl for role_id, pl in spec.grants.items() if role_id in roles]
        if not levels:
            return None
        return min(max(levels), self.max_level)


@dataclass
class RoomPlan:
    room_id: str
    power_levels: JSON | None = None  # full new content, or None if unchanged
    unbans: list[str] = field(default_factory=list)
    bans: list[tuple[str, str]] = field(default_factory=list)  # (user_id, reason)
    kicks: list[tuple[str, str]] = field(default_factory=list)
    invites: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (
            self.power_levels is not None or self.unbans or self.bans or self.kicks or self.invites
        )


def plan_room(
    spec: RoomSpec,
    snap: Snapshot,
    state: RoomState,
    *,
    force_invite: frozenset[str] = frozenset(),
) -> RoomPlan:
    plan = RoomPlan(spec.room_id)
    bot = snap.bot_id
    bot_level = state.user_level(bot)
    is_root = spec.room_id == snap.root_space_id

    def manageable(user_id: str) -> bool:
        return user_id != bot and state.user_level(user_id) < bot_level

    # ---------------------------------------------------------------- who belongs
    desired: dict[str, int] = {}
    if is_root:
        # Open to everyone; grants only add power levels. Registered users are invited.
        for user_id in snap.user_roles:
            if user_id not in snap.bans:
                desired[user_id] = snap.level_in(spec, user_id) or 0
    else:
        for user_id in snap.user_roles:
            level = snap.level_in(spec, user_id)
            if level is not None:
                desired[user_id] = level

    # ---------------------------------------------------------------- power levels
    pl = build_power_levels(state, spec.template, desired, bot, bot_level)
    if pl != state.power_levels:
        if bot_level < state.required_for_state("m.room.power_levels"):
            plan.warnings.append("bot lacks the power level to change m.room.power_levels")
        else:
            plan.power_levels = pl

    # ---------------------------------------------------------------- bans
    ban_level = state.pl_value("ban")
    for user_id, reason in snap.bans.items():
        if state.membership(user_id) != "ban" and manageable(user_id):
            if bot_level >= ban_level:
                plan.bans.append((user_id, reason or "Banned"))
            else:
                plan.warnings.append(f"bot can't ban {user_id} (ban level {ban_level})")
    for user_id, member in state.members.items():
        # Only lift bans the bot placed itself; manual bans by moderators are left alone.
        if member.membership == "ban" and user_id not in snap.bans and member.sender == bot:
            plan.unbans.append(user_id)

    # ---------------------------------------------------------------- kicks
    kick_level = state.pl_value("kick")
    if not is_root:
        for user_id, member in state.members.items():
            if member.membership not in ("join", "invite") or user_id in desired:
                continue
            if user_id in snap.bans or not manageable(user_id):
                continue
            if bot_level >= kick_level:
                plan.kicks.append((user_id, _kick_reason(snap, user_id)))
            else:
                plan.warnings.append(f"bot can't kick {user_id} (kick level {kick_level})")

    # ---------------------------------------------------------------- invites
    invite_level = state.pl_value("invite")
    for user_id in desired:
        member = state.members.get(user_id)
        if member is not None:
            if member.membership in ("join", "invite"):
                continue
            if member.membership == "ban" and user_id not in plan.unbans:
                continue  # banned by a moderator in this room
            if member.declined_invite(user_id) and user_id not in force_invite:
                continue  # rejected our invite; they can ask with !reinvite
        if bot_level >= invite_level:
            plan.invites.append(user_id)
        else:
            plan.warnings.append(f"bot can't invite {user_id} (invite level {invite_level})")

    plan.invites.sort()
    plan.kicks.sort()
    plan.bans.sort()
    plan.unbans.sort()
    return plan


def _kick_reason(snap: Snapshot, user_id: str) -> str:
    if user_id in snap.departed:
        return "Left the community space"
    return "No role grants access to this room"


def build_power_levels(
    state: RoomState,
    template: JSON | None,
    desired: dict[str, int],
    bot: str,
    bot_level: int,
) -> JSON:
    """The m.room.power_levels content the room should have.

    The template replaces everything except `users`. Values the bot isn't allowed to
    change (anything above its own level, before or after) keep their current value.
    """
    current = state.power_levels
    new: JSON = copy.deepcopy(current)

    if template:
        for key, value in template.items():
            if key == "users":
                continue
            if key in _NESTED_KEYS and isinstance(value, dict):
                new[key] = _merge_nested(current.get(key) or {}, value, bot_level)
            elif _changeable(current.get(key, PL_DEFAULTS.get(key)), value, bot_level):
                new[key] = copy.deepcopy(value)

    users_default = _int(new.get("users_default"), 0)
    old_users: dict[str, Any] = current.get("users") or {}
    users: dict[str, int] = {}
    for user_id, level in old_users.items():
        lvl = _int(level, 0)
        if user_id == bot or lvl >= bot_level:
            users[user_id] = lvl  # can't (or mustn't) touch these
    for user_id, level in desired.items():
        if user_id in users or user_id in state.creators:
            continue  # creators must not appear in `users` (room v12+)
        if level != users_default:
            users[user_id] = level
    # If the bot's level only came from users_default and the template lowers that
    # default, pin the bot's level explicitly so it doesn't demote itself.
    if bot not in users and bot not in state.creators and users_default < bot_level:
        users[bot] = bot_level
    new["users"] = users
    return new


def _merge_nested(current: JSON, wanted: JSON, bot_level: int) -> JSON:
    result: JSON = {}
    for key in set(current) | set(wanted):
        if key in wanted:
            old = current.get(key)
            if old is None:
                if _int(wanted[key], 0) <= bot_level:
                    result[key] = wanted[key]
            elif _changeable(old, wanted[key], bot_level):
                result[key] = wanted[key]
            else:
                result[key] = old
        elif _int(current[key], 0) > bot_level:
            result[key] = current[key]  # can't remove an entry above our level
    return result


def _changeable(old: Any, new: Any, bot_level: int) -> bool:
    if old == new:
        return True
    return (old is None or _int(old, 0) <= bot_level) and _int(new, 0) <= bot_level


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
