"""Business logic shared by the chat commands and (later) the web UI.

Every change goes through here: it is written to the database, recorded in the audit
log, and the affected rooms are marked dirty so the reconciler applies it in batches.
Errors meant for the user are raised as ServiceError with a readable message.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import (
    AuditLog,
    Ban,
    Controller,
    Hierarchy,
    ObservedLevel,
    Role,
    Room,
    RoomRole,
    Setting,
    Template,
    User,
    UserRole,
    WebSession,
)
from matrix_bot.ids import is_room_id, is_user_id
from matrix_bot.matrix.client import MatrixError
from matrix_bot.matrix.state import StateCache
from matrix_bot.reconcile.health import room_problems
from matrix_bot.reconcile.hierarchy import Tree
from matrix_bot.reconcile.snapshot import (
    COMMAND_ROOM_KEY,
    HELP_ROOM_KEY,
    MANAGEMENT_SPACE_KEY,
    ROOT_SPACE_KEY,
    load_snapshot,
    load_tree,
)

ALL_ROOMS = "*"
ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DURATION_RE = re.compile(r"(\d+)([smhdw])")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
HELP_DELETE_KEY = "help_delete_after"
HELP_DELETE_DEFAULT = "1h"
TIMEZONE_KEY = "timezone"
TIMEZONE_DEFAULT = "Europe/Berlin"
REINVITE_COOLDOWN = timedelta(minutes=10)
TEMPLATE_INT_KEYS = (
    "ban",
    "kick",
    "redact",
    "invite",
    "events_default",
    "state_default",
    "users_default",
)
TEMPLATE_DICT_KEYS = ("events", "notifications")


class ServiceError(Exception):
    """A problem the user can fix; the message is shown to them as-is."""


class DirtyMarker(Protocol):
    def mark_dirty(self, room_ids: Iterable[str] | str) -> None: ...
    def force_invite(self, user_id: str, room_ids: Iterable[str] | None = None) -> None: ...
    @property
    def pending(self) -> set[str]: ...


class AliasResolver(Protocol):
    async def resolve_alias(self, alias: str) -> str: ...


class RoomCreator(Protocol):
    async def create_room(self, body: dict[str, Any]) -> str: ...
    async def send_state(
        self, room_id: str, event_type: str, content: dict[str, Any], state_key: str = ""
    ) -> str: ...


# --------------------------------------------------------------------------- result types


@dataclass
class Change:
    """What a command did, for the reply."""

    message: str
    rooms: set[str] = field(default_factory=set)  # rooms that will be updated ("*" = all)

    @property
    def room_count(self) -> str:
        if ALL_ROOMS in self.rooms:
            return "all managed rooms"
        n = len(self.rooms)
        return f"{n} room{'s' if n != 1 else ''}"


@dataclass
class RoleSummary:
    role: Role
    members: int
    rooms: int


@dataclass
class RoomGrant:
    room_id: str
    room_name: str | None
    level: int


@dataclass
class RoleInfo:
    role: Role
    members: list[str]
    grants: list[RoomGrant]


@dataclass
class UserRoomAccess:
    room_id: str
    room_name: str | None
    level: int  # what the roles give
    actual_level: int | None  # what the room currently says (observed)
    membership: str | None


@dataclass
class UserInfo:
    user_id: str
    user: User | None
    roles: list[str]
    rooms: list[UserRoomAccess]
    ban: Ban | None
    removal_at: datetime | None  # end of the grace period, if they left


@dataclass
class RoomInfo:
    room: Room
    grants: list[tuple[str, int]]  # (role name, level)
    template: str | None
    problems: list[str]
    members: int | None
    is_root: bool


@dataclass
class Grid:
    rooms: list[Room]
    roles: list[Role]
    levels: dict[tuple[str, int], int]  # (room_id, role_id) -> level


@dataclass
class TreeNode:
    room_id: str
    name: str | None
    is_space: bool
    managed: bool
    depth: int
    position: int
    parent_id: str | None
    siblings: int  # rooms in the same space, itself included


@dataclass
class TreeView:
    root: str | None
    nodes: list[TreeNode]  # depth-first from the root
    detached: list[Room]  # explicitly taken out of the tree
    outside: list[Room]  # known rooms without a place in the tree
    spaces: list[Room]  # every known space (possible parents)


@dataclass
class Status:
    managed: int
    unmanaged: int
    pending: str
    problems: dict[str, list[str]]  # room label -> problems
    root: str | None
    command_room: str | None
    help_room: str | None
    management: str | None = None


# --------------------------------------------------------------------------- helpers


def parse_duration(text: str) -> timedelta:
    """'30m', '12h', '7d', '2w', '1d12h' -> timedelta."""
    text = text.strip().lower()
    if not text or DURATION_RE.sub("", text):
        raise ServiceError(f"'{text}' is not a duration. Use e.g. 30m, 12h, 7d, 2w or 1d12h.")
    seconds = sum(int(n) * DURATION_UNITS[unit] for n, unit in DURATION_RE.findall(text))
    if seconds <= 0:
        raise ServiceError("The duration must be longer than zero.")
    return timedelta(seconds=seconds)


def looks_like_duration(text: str) -> bool:
    return bool(text) and not DURATION_RE.sub("", text.lower())


def format_timedelta(delta: timedelta) -> str:
    seconds = max(int(delta.total_seconds()), 0)
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return " ".join(parts[:2]) or "<1m"


def describe_duration(delta: timedelta) -> str:
    """For messages to users: '7 days', '1 day 12 hours', '30 seconds'."""
    seconds = int(delta.total_seconds())
    parts = []
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {unit}{'' if count == 1 else 's'}")
    return " ".join(parts)


def require_user_id(value: str) -> str:
    if not is_user_id(value):
        raise ServiceError(f"'{value}' is not a Matrix user ID (like @alice:example.org).")
    return value


# --------------------------------------------------------------------------- services


class Services:
    def __init__(
        self,
        db: Database,
        cache: StateCache,
        marker: DirtyMarker,
        resolver: AliasResolver,
        *,
        bot_id: str,
        max_level: int,
        grace: timedelta,
        creator: RoomCreator | None = None,
        new_room_version: str = "11",
        on_root_set: Callable[[str], Awaitable[Any]] | None = None,
        notify: Callable[[str, str], None] | None = None,
        clock=utcnow,  # type: ignore[no-untyped-def]
    ) -> None:
        self.db = db
        self.cache = cache
        self.marker = marker
        self.resolver = resolver
        self.bot_id = bot_id
        self.max_level = max_level
        self.grace = grace
        self.clock = clock
        self.creator = creator
        self.new_room_version = new_room_version
        self.notify = notify  # best-effort direct message (user ID, text)
        self.on_root_set = on_root_set  # registers the members of a new root space
        self._last_reinvite: dict[str, datetime] = {}

    # ------------------------------------------------------------------ plumbing

    def _apply(self, change: Change) -> Change:
        if change.rooms:
            self.marker.mark_dirty(change.rooms)
        return change

    @staticmethod
    def _audit(s: Any, actor: str, action: str, **details: Any) -> None:
        s.add(AuditLog(actor=actor, action=action, details=details))

    def room_label(self, room_id: str, name: str | None = None) -> str:
        if name is None and (state := self.cache.get(room_id)) is not None:
            name = state.name
        return f"{name} ({room_id})" if name else room_id

    # ------------------------------------------------------------------ settings / admins

    async def get_setting(self, key: str) -> str | None:
        async with self.db.session() as s:
            row = await s.get(Setting, key)
            return row.value if row else None

    async def help_delete_text(self) -> str:
        return await self.get_setting(HELP_DELETE_KEY) or HELP_DELETE_DEFAULT

    async def help_delete_after(self) -> timedelta:
        """How long commands stay in the help room; zero means they're never deleted."""
        text = await self.help_delete_text()
        return timedelta(0) if text == "0" else parse_duration(text)

    async def set_help_delete_after(self, text: str, actor: str) -> Change:
        text = "".join(text.split()).lower()
        if text != "0" and parse_duration(text) < timedelta(minutes=1):
            raise ServiceError("Use at least 1m, or 0 to never delete.")
        async with self.db.session() as s:
            await s.merge(Setting(key=HELP_DELETE_KEY, value=text))
            self._audit(s, actor, "settings.help_delete_after", value=text)
        if text == "0":
            return Change("Commands in the help room are no longer deleted.")
        return Change(f"Commands in the help room are now deleted after {text}.")

    async def timezone(self) -> str:
        return await self.get_setting(TIMEZONE_KEY) or TIMEZONE_DEFAULT

    async def set_timezone(self, name: str, actor: str) -> Change:
        name = name.strip()
        try:
            ZoneInfo(name)
        except (KeyError, ValueError, OSError) as e:
            raise ServiceError(f"'{name}' is not a time zone. Use e.g. Europe/Berlin.") from e
        async with self.db.session() as s:
            await s.merge(Setting(key=TIMEZONE_KEY, value=name))
            self._audit(s, actor, "settings.timezone", value=name)
        return Change(f"Times in messages now use {name}.")

    async def log_command(self, actor: str, room_id: str, text: str, result: str) -> None:
        async with self.db.session() as s:
            self._audit(s, actor, "command", text=text[:300], room_id=room_id, result=result)

    async def is_admin(self, user_id: str) -> bool:
        async with self.db.session() as s:
            return await s.get(Controller, user_id) is not None

    async def list_admins(self) -> list[Controller]:
        async with self.db.session() as s:
            return list((await s.scalars(select(Controller).order_by(Controller.user_id))).all())

    async def setup_room(self, kind: str, room_id: str, actor: str) -> Change:
        keys = {
            "command": COMMAND_ROOM_KEY,
            "help": HELP_ROOM_KEY,
            "root": ROOT_SPACE_KEY,
            "management": MANAGEMENT_SPACE_KEY,
        }
        if kind not in keys:
            raise ServiceError("Use: setup command | help | root | management")
        state = self.cache.get(room_id)
        other = {"root": MANAGEMENT_SPACE_KEY, "management": ROOT_SPACE_KEY}.get(kind)
        if other and await self.get_setting(other) == room_id:
            raise ServiceError("The root space and the management space must be different.")
        previous = await self.get_setting(keys[kind])
        async with self.db.session() as s:
            await s.merge(Setting(key=keys[kind], value=room_id))
            rooms: set[str] = set()
            if other and (row := await s.get(Hierarchy, room_id)) is not None:
                await s.delete(row)  # neither space has a place inside the tree
            if kind == "root":
                if previous and previous != room_id:
                    # As an ordinary managed space without roles, everyone would be kicked.
                    old = await s.get(Room, previous)
                    if old is not None:
                        old.managed = False
                room = await s.get(Room, room_id)
                if room is None:
                    room = Room(room_id=room_id)
                    s.add(room)
                room.managed = True
                rooms = {ALL_ROOMS}  # registered users get invited, departures re-evaluated
            if kind == "management":
                rooms = {ALL_ROOMS}  # fills the flat child list
            self._audit(s, actor, f"setup.{kind}", room_id=room_id)
        label = self.room_label(room_id)
        messages = {
            "command": f"This is now the command room: {label}",
            "help": f"This is now the help room, where everyone can use !help: {label}",
            "root": f"This space is now the root space and is managed: {label}\n"
            "Rooms already in it (and in its subspaces) are imported into the tree.",
            "management": f"This is now the management space: {label}\n"
            "Every managed room and subspace is added to it, except the root space.",
        }
        message = messages[kind]
        if kind in ("root", "management") and state is not None and not state.is_space:
            message += "\nNote: this room is not a space."
        if kind == "root" and previous and previous != room_id:
            message += f"\nStopped managing the previous one: {self.room_label(previous)}"
        if kind == "root" and self.on_root_set is not None:
            await self.on_root_set(room_id)
        return self._apply(Change(message, rooms))

    # ------------------------------------------------------------------ lookups

    async def _role(self, s: Any, name: str) -> Role:
        role = (await s.scalars(select(Role).where(func.lower(Role.name) == name.lower()))).first()
        if role is None:
            raise ServiceError(f"There is no role called '{name}'. See !role list.")
        return role

    async def resolve_room(self, ref: str) -> Room:
        """Room ID, alias or a unique part of the name."""
        async with self.db.session() as s:
            if ref.startswith("#"):
                try:
                    ref = await self.resolver.resolve_alias(ref)
                except MatrixError as e:
                    raise ServiceError(f"Can't resolve the alias {ref}: {e.error}") from e
            if is_room_id(ref):
                room = await s.get(Room, ref)
                if room is None:
                    raise ServiceError(f"The bot doesn't know the room {ref}. Invite it first.")
                return room
            rooms = (await s.scalars(select(Room))).all()
            exact = [r for r in rooms if (r.name or "").lower() == ref.lower()]
            matches = exact or [r for r in rooms if ref.lower() in (r.name or "").lower()]
            if not matches:
                raise ServiceError(f"No room matches '{ref}'. See !room list.")
            if len(matches) > 1:
                names = ", ".join(self.room_label(r.room_id, r.name) for r in matches[:5])
                raise ServiceError(f"'{ref}' matches several rooms: {names}. Be more specific.")
            return matches[0]

    async def _rooms_of_roles(self, s: Any, role_ids: Iterable[int]) -> set[str]:
        ids = list(role_ids)
        if not ids:
            return set()
        rows = await s.scalars(select(RoomRole.room_id).where(RoomRole.role_id.in_(ids)))
        rooms = set(rows.all())
        root = await s.get(Setting, ROOT_SPACE_KEY)
        if root:
            rooms.add(root.value)
        return rooms

    # ------------------------------------------------------------------ roles

    async def list_roles(self) -> list[RoleSummary]:
        async with self.db.session() as s:
            roles = (await s.scalars(select(Role).order_by(func.lower(Role.name)))).all()
            members = dict(
                (
                    await s.execute(
                        select(UserRole.role_id, func.count()).group_by(UserRole.role_id)
                    )
                ).all()
            )
            rooms = dict(
                (
                    await s.execute(
                        select(RoomRole.role_id, func.count()).group_by(RoomRole.role_id)
                    )
                ).all()
            )
        return [RoleSummary(r, members.get(r.id, 0), rooms.get(r.id, 0)) for r in roles]

    async def role_info(self, name: str) -> RoleInfo:
        async with self.db.session() as s:
            role = await self._role(s, name)
            members = sorted(
                (await s.scalars(select(UserRole.user_id).where(UserRole.role_id == role.id))).all()
            )
            rows = (
                await s.execute(
                    select(RoomRole.room_id, Room.name, RoomRole.power_level)
                    .join(Room, Room.room_id == RoomRole.room_id)
                    .where(RoomRole.role_id == role.id)
                )
            ).all()
        grants = sorted(
            (RoomGrant(r[0], r[1], r[2]) for r in rows), key=lambda g: (g.room_name or "").lower()
        )
        return RoleInfo(role, members, grants)

    async def create_role(self, name: str, description: str, actor: str) -> Change:
        if not ROLE_NAME_RE.match(name):
            raise ServiceError(
                "Role names use letters, digits, '-', '_' and '.', start with a letter or "
                "digit and are at most 64 characters."
            )
        async with self.db.session() as s:
            existing = (
                await s.scalars(select(Role).where(func.lower(Role.name) == name.lower()))
            ).first()
            if existing is not None:
                raise ServiceError(f"The role '{existing.name}' already exists.")
            s.add(Role(name=name, description=description))
            self._audit(s, actor, "role.create", role=name)
        return Change(f"Created role '{name}'. Give it rooms with !room grant.")

    async def rename_role(self, old: str, new: str, actor: str) -> Change:
        if not ROLE_NAME_RE.match(new):
            raise ServiceError(f"'{new}' is not a valid role name.")
        async with self.db.session() as s:
            role = await self._role(s, old)
            clash = (
                await s.scalars(
                    select(Role).where(func.lower(Role.name) == new.lower(), Role.id != role.id)
                )
            ).first()
            if clash is not None:
                raise ServiceError(f"The role '{clash.name}' already exists.")
            previous, role.name = role.name, new
            self._audit(s, actor, "role.rename", role=new, previous=previous)
        return Change(f"Renamed '{previous}' to '{new}'.")

    async def delete_role(self, name: str, actor: str) -> Change:
        async with self.db.session() as s:
            role = await self._role(s, name)
            if role.is_default:
                raise ServiceError("That is the default role. Make another role the default first.")
            rooms = await self._rooms_of_roles(s, [role.id])
            members = (await s.scalar(select(func.count()).where(UserRole.role_id == role.id))) or 0
            await s.delete(role)
            self._audit(s, actor, "role.delete", role=role.name, members=members)
        return self._apply(
            Change(f"Deleted role '{role.name}' ({members} members lost it).", rooms)
        )

    async def set_default_role(self, name: str, actor: str) -> Change:
        async with self.db.session() as s:
            role = await self._role(s, name)
            if role.is_default:
                return Change(f"'{role.name}' is already the default role.")
            for other in (await s.scalars(select(Role).where(Role.is_default.is_(True)))).all():
                other.is_default = False
            await s.flush()  # the single-default index must not see two at once
            role.is_default = True
            self._audit(s, actor, "role.default", role=role.name)
        return Change(
            f"'{role.name}' is now the default role for new users. "
            "Existing users keep the roles they have."
        )

    # ------------------------------------------------------------------ users

    async def give_roles(self, user_id: str, names: list[str], actor: str) -> Change:
        require_user_id(user_id)
        async with self.db.session() as s:
            roles = [await self._role(s, n) for n in names]
            user = await s.get(User, user_id)
            if user is None:
                user = User(user_id=user_id)
                s.add(user)
            have = set(
                (await s.scalars(select(UserRole.role_id).where(UserRole.user_id == user_id))).all()
            )
            added = [r for r in roles if r.id not in have]
            s.add_all(UserRole(user_id=user_id, role_id=r.id, granted_by=actor) for r in added)
            rooms = await self._rooms_of_roles(s, [r.id for r in added])
            if added:
                self._audit(s, actor, "user.give", user_id=user_id, roles=[r.name for r in added])
        parts = []
        if added:
            parts.append(f"Gave {user_id}: {', '.join(r.name for r in added)}.")
        skipped = [r.name for r in roles if r not in added]
        if skipped:
            parts.append(f"Already had: {', '.join(skipped)}.")
        if user.left_root_at is not None:
            parts.append("Note: this user has left the root space, so the roles have no effect.")
        return self._apply(Change(" ".join(parts), rooms))

    async def take_roles(self, user_id: str, names: list[str], actor: str) -> Change:
        require_user_id(user_id)
        async with self.db.session() as s:
            roles = [await self._role(s, n) for n in names]
            links = {
                link.role_id: link
                for link in (
                    await s.scalars(select(UserRole).where(UserRole.user_id == user_id))
                ).all()
            }
            removed = [r for r in roles if r.id in links]
            for role in removed:
                await s.delete(links[role.id])
            rooms = await self._rooms_of_roles(s, [r.id for r in removed])
            if removed:
                self._audit(s, actor, "user.take", user_id=user_id, roles=[r.name for r in removed])
        parts = []
        if removed:
            parts.append(f"Took from {user_id}: {', '.join(r.name for r in removed)}.")
        missing = [r.name for r in roles if r not in removed]
        if missing:
            parts.append(f"Didn't have: {', '.join(missing)}.")
        return self._apply(Change(" ".join(parts), rooms))

    async def user_info(self, user_id: str) -> UserInfo:
        require_user_id(user_id)
        snap = await load_snapshot(self.db, self.bot_id, self.max_level)
        async with self.db.session() as s:
            user = await s.get(User, user_id)
            roles = [r.name for r in user.roles] if user else []
            ban = await s.get(Ban, user_id)
            observed = dict(
                (
                    await s.execute(
                        select(ObservedLevel.room_id, ObservedLevel.power_level).where(
                            ObservedLevel.user_id == user_id
                        )
                    )
                ).all()
            )
            names = dict((await s.execute(select(Room.room_id, Room.name))).all())
        rooms = []
        for room_id, spec in snap.rooms.items():
            level = snap.level_in(spec, user_id)
            if level is None and not (room_id == snap.root_space_id and user_id in snap.user_roles):
                continue
            state = self.cache.get(room_id)
            rooms.append(
                UserRoomAccess(
                    room_id=room_id,
                    room_name=names.get(room_id),
                    level=level or 0,
                    actual_level=observed.get(room_id),
                    membership=state.membership(user_id) if state else None,
                )
            )
        rooms.sort(key=lambda r: (r.room_name or r.room_id).lower())
        removal = user.left_root_at + self.grace if user and user.left_root_at else None
        return UserInfo(user_id, user, roles, rooms, ban, removal)

    async def reinvite(self, user_id: str) -> Change:
        now = self.clock()
        last = self._last_reinvite.get(user_id)
        if last is not None and now - last < REINVITE_COOLDOWN:
            wait = format_timedelta(REINVITE_COOLDOWN - (now - last))
            raise ServiceError(f"You can use !reinvite again in {wait}.")
        info = await self.user_info(user_id)
        if info.user is None:
            raise ServiceError("You're not registered yet. Join the community space first.")
        if info.user.left_root_at is not None:
            raise ServiceError("You left the community space. Join it again first.")
        missing = [r.room_id for r in info.rooms if r.membership not in ("join", "invite")]
        self._last_reinvite[user_id] = now
        if not missing:
            return Change("You're already in (or invited to) every room your roles allow.")
        self.marker.force_invite(user_id, missing)
        n = len(missing)
        return Change(f"OK, you'll be invited to {n} room{'s' if n != 1 else ''} shortly.")

    # ------------------------------------------------------------------ rooms

    def is_gone(self, room_id: str) -> bool:
        """The bot knows this room but is no longer in it."""
        state = self.cache.get(room_id)
        joined = state is not None and state.membership(self.bot_id) == "join"
        return self.cache.complete and not joined

    async def _all_rooms(self) -> list[Room]:
        async with self.db.session() as s:
            rooms = (await s.scalars(select(Room))).all()
        return sorted(rooms, key=lambda r: (r.name or r.room_id).lower())

    async def list_rooms(self) -> tuple[list[Room], list[Room]]:
        """Managed and unmanaged rooms the bot is in."""
        rooms = [r for r in await self._all_rooms() if not self.is_gone(r.room_id)]
        return [r for r in rooms if r.managed], [r for r in rooms if not r.managed]

    async def gone_rooms(self) -> list[Room]:
        return [r for r in await self._all_rooms() if self.is_gone(r.room_id)]

    async def forget_room(self, ref: str, actor: str) -> Change:
        """Delete everything stored about a room the bot is no longer in."""
        room = await self.resolve_room(ref)
        label = self.room_label(room.room_id, room.name)
        if not self.is_gone(room.room_id):
            raise ServiceError(
                f"The bot is still in {label}. Remove it from the room first, "
                "or just stop managing it."
            )
        tree = await load_tree(self.db)
        async with self.db.session() as s:
            await s.execute(
                delete(Setting).where(
                    Setting.value == room.room_id,
                    Setting.key.in_(
                        [ROOT_SPACE_KEY, MANAGEMENT_SPACE_KEY, COMMAND_ROOM_KEY, HELP_ROOM_KEY]
                    ),
                )
            )
            await s.execute(delete(Room).where(Room.room_id == room.room_id))
            self._audit(s, actor, "room.forget", room_id=room.room_id, name=room.name)
        # Clients would keep showing a dead entry in the spaces.
        failed = []
        for space in sorted(tree.spaces() | {tree.management or ""}):
            state = self.cache.get(space)
            if state is None or room.room_id not in state.children or self.creator is None:
                continue
            try:
                await self.creator.send_state(space, "m.space.child", {}, room.room_id)
                state.children.pop(room.room_id, None)
            except MatrixError:
                failed.append(self.room_label(space))
        message = f"Removed {label} from the bot, with its role access and place in the spaces."
        if failed:
            message += "\nCouldn't take it out of: " + ", ".join(failed)
        return self._apply(Change(message, {p for p in tree.spaces() if p != room.room_id}))

    async def room_info(self, ref: str) -> RoomInfo:
        room = await self.resolve_room(ref)
        root = await self.get_setting(ROOT_SPACE_KEY)
        async with self.db.session() as s:
            room = await s.get(Room, room.room_id)
            grants = sorted(
                ((g.role.name, g.power_level) for g in room.role_grants),
                key=lambda g: (-g[1], g[0].lower()),
            )
            template = room.template.name if room.template else None
        state = self.cache.get(room.room_id)
        members = (
            sum(1 for m in state.members.values() if m.membership == "join") if state else None
        )
        return RoomInfo(
            room=room,
            grants=grants,
            template=template,
            problems=room_problems(state, self.bot_id),
            members=members,
            is_root=room.room_id == root,
        )

    async def set_managed(self, ref: str, managed: bool, actor: str) -> Change:
        room = await self.resolve_room(ref)
        async with self.db.session() as s:
            row = await s.get(Room, room.room_id)
            if row.managed == managed:
                state = "managed" if managed else "not managed"
                return Change(f"{self.room_label(row.room_id, row.name)} is already {state}.")
            row.managed = managed
            self._audit(
                s, actor, "room.manage" if managed else "room.unmanage", room_id=row.room_id
            )
        label = self.room_label(room.room_id, room.name)
        if not managed:
            return Change(f"Stopped managing {label}. Nothing in the room is changed.")
        message = f"Now managing {label}."
        problems = room_problems(self.cache.get(room.room_id), self.bot_id)
        if problems:
            message += "\nProblems:\n" + "\n".join(f"- {p}" for p in problems)
        if not room.role_grants:
            message += (
                "\nNo role has access yet, so the bot will kick everyone below level 90 "
                "once you grant a role or on the next check. Use !room grant first."
            )
        return self._apply(Change(message, {room.room_id}))

    async def grant(self, refs: list[str], role_name: str, level: int, actor: str) -> Change:
        if not 0 <= level <= self.max_level:
            raise ServiceError(f"The level must be between 0 and {self.max_level}.")
        rooms = [await self.resolve_room(ref) for ref in refs]
        async with self.db.session() as s:
            role = await self._role(s, role_name)
            lines = []
            for room in rooms:
                grant = await s.get(RoomRole, (room.room_id, role.id))
                label = self.room_label(room.room_id, room.name)
                if grant is None:
                    s.add(RoomRole(room_id=room.room_id, role_id=role.id, power_level=level))
                    lines.append(f"{label}: '{role.name}' gets access at level {level}")
                else:
                    lines.append(f"{label}: '{role.name}' level {grant.power_level} → {level}")
                    grant.power_level = level
                if not room.managed:
                    lines.append("  (not managed yet: use !room manage)")
            self._audit(
                s,
                actor,
                "room.grant",
                role=role.name,
                level=level,
                rooms=[r.room_id for r in rooms],
            )
        return self._apply(Change("\n".join(lines), {r.room_id for r in rooms}))

    async def revoke(self, refs: list[str], role_name: str, actor: str) -> Change:
        rooms = [await self.resolve_room(ref) for ref in refs]
        async with self.db.session() as s:
            role = await self._role(s, role_name)
            lines = []
            for room in rooms:
                grant = await s.get(RoomRole, (room.room_id, role.id))
                label = self.room_label(room.room_id, room.name)
                if grant is None:
                    lines.append(f"{label}: '{role.name}' had no access")
                else:
                    await s.delete(grant)
                    lines.append(f"{label}: '{role.name}' no longer has access")
            self._audit(s, actor, "room.revoke", role=role.name, rooms=[r.room_id for r in rooms])
        return self._apply(Change("\n".join(lines), {r.room_id for r in rooms}))

    async def set_template(self, ref: str, template_name: str, actor: str) -> Change:
        room = await self.resolve_room(ref)
        async with self.db.session() as s:
            row = await s.get(Room, room.room_id)
            if template_name.lower() == "none":
                row.template_id = None
                name = None
            else:
                template = (
                    await s.scalars(
                        select(Template).where(func.lower(Template.name) == template_name.lower())
                    )
                ).first()
                if template is None:
                    raise ServiceError(f"There is no template called '{template_name}'.")
                row.template_id = template.id
                name = template.name
            self._audit(s, actor, "room.template", room_id=row.room_id, template=name)
        label = self.room_label(room.room_id, room.name)
        message = f"{label} now uses template '{name}'." if name else f"{label} has no template."
        return self._apply(Change(message, {room.room_id}))

    async def list_templates(self) -> list[Template]:
        async with self.db.session() as s:
            return list((await s.scalars(select(Template).order_by(Template.name))).all())

    # ------------------------------------------------------------------ bans

    async def ban(
        self, user_id: str, duration: timedelta | None, reason: str, actor: str
    ) -> Change:
        require_user_id(user_id)
        if user_id == self.bot_id:
            raise ServiceError("The bot can't ban itself.")
        if await self.is_admin(user_id):
            raise ServiceError(f"{user_id} is an admin. Remove them as admin first.")
        now = self.clock()
        expires = now + duration if duration else None
        async with self.db.session() as s:
            ban = await s.get(Ban, user_id)
            if ban is None:
                ban = Ban(user_id=user_id)
                s.add(ban)
            ban.reason = reason
            ban.banned_by = actor
            ban.created_at = now
            ban.expires_at = expires
            # Only tell people from the community, not strangers banned as a precaution.
            # Someone who joined a moment ago may not be registered yet.
            root = await s.get(Setting, ROOT_SPACE_KEY)
            state = self.cache.get(root.value) if root else None
            known = await s.get(User, user_id) is not None or (
                state is not None and state.membership(user_id) == "join"
            )
            self._audit(
                s,
                actor,
                "ban",
                user_id=user_id,
                reason=reason,
                expires_at=expires.isoformat() if expires else None,
            )
        if known and self.notify is not None:
            self.notify(user_id, await self._ban_message(duration, expires, reason))
        how_long = f"for {format_timedelta(duration)}" if duration else "permanently"
        return self._apply(
            Change(f"Banned {user_id} {how_long} in every managed room.", {ALL_ROOMS})
        )

    async def _ban_message(
        self, duration: timedelta | None, expires: datetime | None, reason: str
    ) -> str:
        root = await self.get_setting(ROOT_SPACE_KEY)
        state = self.cache.get(root) if root else None
        community = (state.name if state else None) or "the community"
        lines = [f"You have been banned from {community}.", f"Reason: {reason or 'none given'}"]
        if duration is None or expires is None:
            lines.append("Duration: permanent")
        else:
            zone = await self.timezone()
            until = expires.astimezone(ZoneInfo(zone))
            lines += [
                f"Duration: {describe_duration(duration)}",
                f"Until: {until.day} {until:%B %Y, %H:%M} ({zone})",
                "You'll be invited back automatically when the ban ends.",
            ]
        return "\n".join(lines)

    async def unban(self, user_id: str, actor: str) -> Change:
        require_user_id(user_id)
        async with self.db.session() as s:
            ban = await s.get(Ban, user_id)
            if ban is None:
                raise ServiceError(f"{user_id} is not on the ban list.")
            await s.delete(ban)
            self._audit(s, actor, "unban", user_id=user_id)
        return self._apply(
            Change(
                f"Unbanned {user_id}. They'll be invited back where their roles allow.", {ALL_ROOMS}
            )
        )

    async def list_bans(self) -> list[Ban]:
        now = self.clock()
        async with self.db.session() as s:
            bans = (await s.scalars(select(Ban).order_by(Ban.created_at))).all()
        return [b for b in bans if b.expires_at is None or b.expires_at > now]

    # ------------------------------------------------------------------ web UI helpers

    async def list_users(self, query: str = "") -> list[tuple[User, list[str]]]:
        async with self.db.session() as s:
            stmt = select(User).order_by(User.user_id)
            if query:
                like = f"%{query.lower()}%"
                stmt = stmt.where(
                    func.lower(User.user_id).like(like)
                    | func.lower(func.coalesce(User.display_name, "")).like(like)
                )
            users = (await s.scalars(stmt)).all()
            return [(u, [r.name for r in u.roles]) for u in users]

    async def set_role_description(self, name: str, description: str, actor: str) -> Change:
        async with self.db.session() as s:
            role = await self._role(s, name)
            role.description = description
            self._audit(s, actor, "role.describe", role=role.name)
        return Change(f"Updated the description of '{role.name}'.")

    async def add_admin(self, user_id: str, actor: str) -> Change:
        require_user_id(user_id)
        async with self.db.session() as s:
            if await s.get(Controller, user_id) is not None:
                raise ServiceError(f"{user_id} is already an admin.")
            s.add(Controller(user_id=user_id, added_by=actor))
            self._audit(s, actor, "controller.add", user_id=user_id)
        return Change(f"{user_id} is now an admin.")

    async def remove_admin(self, user_id: str, actor: str) -> Change:
        async with self.db.session() as s:
            row = await s.get(Controller, user_id)
            if row is None:
                raise ServiceError(f"{user_id} is not an admin.")
            count = await s.scalar(select(func.count()).select_from(Controller)) or 0
            if count <= 1:
                raise ServiceError("You can't remove the last admin.")
            await s.delete(row)
            await s.execute(delete(WebSession).where(WebSession.user_id == user_id))
            self._audit(s, actor, "controller.remove", user_id=user_id)
        return Change(f"{user_id} is no longer an admin and has been logged out.")

    async def grid(self) -> Grid:
        """Managed rooms × roles with the power level of every grant."""
        async with self.db.session() as s:
            rooms = (await s.scalars(select(Room).where(Room.managed.is_(True)))).all()
            roles = (await s.scalars(select(Role).order_by(func.lower(Role.name)))).all()
            levels = {
                (g.room_id, g.role_id): g.power_level
                for g in (await s.scalars(select(RoomRole))).all()
            }
        rooms = sorted(rooms, key=lambda r: (not r.is_space, (r.name or r.room_id).lower()))
        return Grid(list(rooms), list(roles), levels)

    async def set_grid(self, wanted: dict[tuple[str, int], int | None], actor: str) -> Change:
        """Apply many grant changes at once. None removes the grant."""
        for level in wanted.values():
            if level is not None and not 0 <= level <= self.max_level:
                raise ServiceError(f"Levels must be between 0 and {self.max_level}.")
        changed_rooms: set[str] = set()
        added = updated = removed = 0
        async with self.db.session() as s:
            rooms = set((await s.scalars(select(Room.room_id))).all())
            roles = set((await s.scalars(select(Role.id))).all())
            current = {(g.room_id, g.role_id): g for g in (await s.scalars(select(RoomRole))).all()}
            for (room_id, role_id), level in wanted.items():
                if room_id not in rooms or role_id not in roles:
                    continue  # deleted meanwhile
                grant = current.get((room_id, role_id))
                if level is None and grant is not None:
                    await s.delete(grant)
                    removed += 1
                elif level is not None and grant is None:
                    s.add(RoomRole(room_id=room_id, role_id=role_id, power_level=level))
                    added += 1
                elif level is not None and grant is not None and grant.power_level != level:
                    grant.power_level = level
                    updated += 1
                else:
                    continue
                changed_rooms.add(room_id)
            if changed_rooms:
                self._audit(
                    s,
                    actor,
                    "grid.update",
                    added=added,
                    updated=updated,
                    removed=removed,
                    rooms=sorted(changed_rooms),
                )
        if not changed_rooms:
            return Change("Nothing changed.")
        return self._apply(
            Change(f"Saved: {added} added, {updated} changed, {removed} removed.", changed_rooms)
        )

    @staticmethod
    def parse_template(text: str) -> dict[str, Any]:
        try:
            data = json.loads(text or "{}")
        except json.JSONDecodeError as e:
            raise ServiceError(f"That isn't valid JSON: {e.msg} (line {e.lineno}).") from e
        if not isinstance(data, dict):
            raise ServiceError("A template must be a JSON object.")
        for key, value in data.items():
            if key in TEMPLATE_INT_KEYS:
                values = {key: value}
            elif key in TEMPLATE_DICT_KEYS:
                if not isinstance(value, dict):
                    raise ServiceError(f"'{key}' must be an object of name → level.")
                values = {f"{key}.{k}": v for k, v in value.items()}
            elif key == "users":
                raise ServiceError("Templates can't contain 'users'; levels come from roles.")
            else:
                raise ServiceError(f"Unknown key '{key}'.")
            for name, v in values.items():
                if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100:
                    raise ServiceError(f"'{name}' must be a whole number from 0 to 100.")
        return data

    async def save_template(
        self, name: str, text: str, actor: str, template_id: int | None = None
    ) -> Change:
        name = name.strip()
        if not ROLE_NAME_RE.match(name):
            raise ServiceError("Template names use letters, digits, '-', '_' and '.'.")
        data = self.parse_template(text)
        async with self.db.session() as s:
            clash = (
                await s.scalars(select(Template).where(func.lower(Template.name) == name.lower()))
            ).first()
            if clash is not None and clash.id != template_id:
                raise ServiceError(f"A template called '{clash.name}' already exists.")
            if template_id is None:
                template = Template(name=name, power_levels=data)
                s.add(template)
                await s.flush()
            else:
                template = await s.get(Template, template_id)
                if template is None:
                    raise ServiceError("That template no longer exists.")
                template.name, template.power_levels = name, data
            rooms = set(
                (await s.scalars(select(Room.room_id).where(Room.template_id == template.id))).all()
            )
            self._audit(s, actor, "template.save", template=name)
        note = (
            " Values above 90 can't be changed by the bot and are skipped."
            if any(v > 90 for v in _template_values(data))
            else ""
        )
        return self._apply(Change(f"Saved template '{name}'.{note}", rooms))

    async def delete_template(self, template_id: int, actor: str) -> Change:
        async with self.db.session() as s:
            template = await s.get(Template, template_id)
            if template is None:
                raise ServiceError("That template no longer exists.")
            rooms = set(
                (await s.scalars(select(Room.room_id).where(Room.template_id == template.id))).all()
            )
            await s.delete(template)
            self._audit(s, actor, "template.delete", template=template.name)
        return self._apply(
            Change(
                f"Deleted template '{template.name}'. Its rooms keep their current settings.", rooms
            )
        )

    async def get_template(self, template_id: int) -> Template:
        async with self.db.session() as s:
            template = await s.get(Template, template_id)
        if template is None:
            raise ServiceError("That template no longer exists.")
        return template

    async def audit_log(
        self, limit: int = 200, action: str = "", actor: str = ""
    ) -> list[AuditLog]:
        async with self.db.session() as s:
            stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
            if action:
                stmt = stmt.where(AuditLog.action.like(f"{action}%"))
            if actor:
                stmt = stmt.where(AuditLog.actor == actor)
            return list((await s.scalars(stmt)).all())

    # ------------------------------------------------------------------ space tree

    async def tree(self) -> TreeView:
        tree = await load_tree(self.db)
        async with self.db.session() as s:
            rooms = {r.room_id: r for r in (await s.scalars(select(Room))).all()}
        nodes: list[TreeNode] = []

        def walk(room_id: str, depth: int) -> None:
            children = tree.children_of(room_id)
            for position, child in enumerate(children, start=1):
                room = rooms.get(child)
                nodes.append(
                    TreeNode(
                        child,
                        room.name if room else None,
                        bool(room and room.is_space),
                        bool(room and room.managed),
                        depth,
                        position,
                        room_id,
                        len(children),
                    )
                )
                if room and room.is_space and depth < 20:
                    walk(child, depth + 1)

        if tree.root:
            walk(tree.root, 1)
        placed = {n.room_id for n in nodes} | ({tree.root} if tree.root else set())
        excluded = placed | {tree.management}
        ordered = sorted(rooms.values(), key=lambda r: (r.name or r.room_id).lower())
        return TreeView(
            root=tree.root,
            nodes=nodes,
            detached=[r for r in ordered if tree.parent_of.get(r.room_id, "") is None],
            outside=[
                r
                for r in ordered
                if r.room_id not in excluded and tree.parent_of.get(r.room_id, "") is not None
            ],
            spaces=[r for r in ordered if r.is_space and r.room_id != tree.management],
        )

    async def _tree_and_space(self, space_ref: str) -> tuple[Tree, Room]:
        space = await self.resolve_room(space_ref)
        if not space.is_space:
            raise ServiceError(f"{self.room_label(space.room_id, space.name)} is not a space.")
        tree = await load_tree(self.db)
        if space.room_id == tree.management:
            raise ServiceError("The management space is filled automatically.")
        return tree, space

    @staticmethod
    async def _number(s: Any, children: list[str]) -> None:
        """Store positions 1, 2, 3, … in the given order."""
        for position, child in enumerate(children, start=1):
            row = await s.get(Hierarchy, child)
            if row is not None:
                row.position = position

    async def space_add(self, space_ref: str, room_refs: list[str], actor: str) -> Change:
        tree, space = await self._tree_and_space(space_ref)
        rooms = [await self.resolve_room(ref) for ref in room_refs]
        async with self.db.session() as s:
            order = tree.children_of(space.room_id)
            old_parents: set[str] = set()
            lines = []
            for room in rooms:
                if room.room_id == space.room_id or space.room_id in tree.descendants(room.room_id):
                    raise ServiceError(
                        f"Can't put {self.room_label(space.room_id, space.name)} inside "
                        f"{self.room_label(room.room_id, room.name)}: that would be a loop."
                    )
                if room.room_id == tree.root:
                    raise ServiceError("The root space can't be put inside another space.")
                if room.room_id == tree.management:
                    raise ServiceError("The management space can't be part of the tree.")
                row = await s.get(Hierarchy, room.room_id)
                if row is None:
                    row = Hierarchy(child_id=room.room_id)
                    s.add(row)
                if row.parent_id and row.parent_id != space.room_id:
                    old_parents.add(row.parent_id)
                row.parent_id = space.room_id
                if room.room_id not in order:
                    order.append(room.room_id)
                lines.append(
                    f"{self.room_label(room.room_id, room.name)} → "
                    f"{self.room_label(space.room_id, space.name)}"
                )
            moved = {r.room_id for r in rooms}
            await self._number(s, order)
            for parent in old_parents:  # close the gaps
                await self._number(s, [c for c in tree.children_of(parent) if c not in moved])
            self._audit(s, actor, "tree.add", space=space.room_id, rooms=[r.room_id for r in rooms])
        message = "\n".join(lines)
        if space.room_id != tree.root and space.room_id not in tree.spaces():
            message += "\nNote: that space isn't part of the root space's tree yet."
        return self._apply(Change(message, {space.room_id} | old_parents | moved))

    async def space_remove(self, room_refs: list[str], actor: str) -> Change:
        tree = await load_tree(self.db)
        rooms = [await self.resolve_room(ref) for ref in room_refs]
        removed = {r.room_id for r in rooms}
        old_parents = {p for r in removed if (p := tree.parent_of.get(r))}
        async with self.db.session() as s:
            for room in rooms:
                if room.room_id == tree.root:
                    raise ServiceError("The root space is the top of the tree.")
                if room.room_id == tree.management:
                    raise ServiceError("The management space is never part of the tree.")
                row = await s.get(Hierarchy, room.room_id)
                if row is None:
                    row = Hierarchy(child_id=room.room_id)
                    s.add(row)
                row.parent_id = None
            for parent in old_parents:  # close the gaps
                await self._number(s, [c for c in tree.children_of(parent) if c not in removed])
            self._audit(s, actor, "tree.remove", rooms=[r.room_id for r in rooms])
        names = ", ".join(self.room_label(r.room_id, r.name) for r in rooms)
        return self._apply(Change(f"Taken out of the tree: {names}", old_parents | removed))

    async def space_order(self, room_ref: str, position: int, actor: str) -> Change:
        """Move a room to `position` (from 1) in its space; the others make room."""
        if position < 1:
            raise ServiceError("Positions start at 1.")
        room = await self.resolve_room(room_ref)
        tree = await load_tree(self.db)
        parent = tree.parent_of.get(room.room_id)
        if not parent:
            raise ServiceError("That room isn't in the tree. Use !space add first.")
        order = [c for c in tree.children_of(parent) if c != room.room_id]
        position = min(position, len(order) + 1)  # too high means last
        order.insert(position - 1, room.room_id)
        async with self.db.session() as s:
            await self._number(s, order)
            self._audit(s, actor, "tree.order", room_id=room.room_id, position=position)
        return self._apply(
            Change(
                f"{self.room_label(room.room_id, room.name)} is now at position {position}.",
                {parent},
            )
        )

    async def create_room(
        self, name: str, parent_ref: str | None, is_space: bool, actor: str
    ) -> Change:
        if self.creator is None:
            raise ServiceError("Creating rooms isn't available.")
        name = name.strip()
        if not name:
            raise ServiceError("Give the room a name.")
        parent = None
        if parent_ref:
            _, parent = await self._tree_and_space(parent_ref)
        admins = [a.user_id for a in await self.list_admins() if a.user_id != self.bot_id]
        body: dict[str, Any] = {
            "name": name,
            "preset": "private_chat",
            "room_version": self.new_room_version,
            "invite": admins,
            "creation_content": {"type": "m.space"} if is_space else {},
        }
        power: dict[str, Any] = {"events": {"m.room.power_levels": 90}}
        if _creators_privileged(self.new_room_version):
            # Room v12+: creators have unlimited power and can't be listed in "users".
            body["creation_content"]["additional_creators"] = admins
        else:
            power["users"] = {self.bot_id: 90, **{a: 100 for a in admins}}
        body["power_level_content_override"] = power
        try:
            room_id = await self.creator.create_room(body)
        except MatrixError as e:
            raise ServiceError(f"The homeserver refused to create the room: {e.error}") from e
        async with self.db.session() as s:
            room = await s.get(Room, room_id)
            if room is None:
                room = Room(room_id=room_id)
                s.add(room)
            room.name, room.is_space, room.managed = name, is_space, True
            await s.flush()  # the hierarchy row points at this room
            if parent is not None:
                tree = await load_tree(self.db)
                s.add(
                    Hierarchy(
                        child_id=room_id,
                        parent_id=parent.room_id,
                        position=len(tree.children_of(parent.room_id)) + 1,
                    )
                )
            self._audit(
                s,
                actor,
                "room.create",
                room_id=room_id,
                name=name,
                space=is_space,
                parent=parent.room_id if parent else None,
            )
        kind = "space" if is_space else "room"
        where = f" inside {self.room_label(parent.room_id, parent.name)}" if parent else ""
        message = (
            f"Created the {kind} {self.room_label(room_id, name)}{where}. It's managed; "
            "give roles access with !room grant."
        )
        return self._apply(Change(message, {room_id} | ({parent.room_id} if parent else set())))

    # ------------------------------------------------------------------ status

    async def status(self) -> Status:
        managed, unmanaged = await self.list_rooms()
        problems = {}
        for room in managed:
            found = room_problems(self.cache.get(room.room_id), self.bot_id)
            if found:
                problems[self.room_label(room.room_id, room.name)] = found
        special = {
            await self.get_setting(key)
            for key in (ROOT_SPACE_KEY, MANAGEMENT_SPACE_KEY, COMMAND_ROOM_KEY, HELP_ROOM_KEY)
        }
        for room in await self.gone_rooms():
            if room.managed or room.room_id in special:
                problems[self.room_label(room.room_id, room.name)] = [
                    "the bot is no longer in this room: invite it again, or remove the room"
                ]
        help_id = await self.get_setting(HELP_ROOM_KEY)
        state = self.cache.get(help_id) if help_id else None
        if help_id and state is not None and await self.help_delete_after():
            level, needed = state.user_level(self.bot_id), state.pl_value("redact")
            if level < needed:
                problems.setdefault(self.room_label(help_id), []).append(
                    f"the bot (level {level}) can't delete commands: needs {needed}"
                )
        pending = self.marker.pending
        pending_text = "all rooms" if ALL_ROOMS in pending else f"{len(pending)} rooms"

        async def label(key: str) -> str | None:
            value = await self.get_setting(key)
            return self.room_label(value) if value else None

        return Status(
            managed=len(managed),
            unmanaged=len(unmanaged),
            pending=pending_text,
            problems=problems,
            root=await label(ROOT_SPACE_KEY),
            command_room=await label(COMMAND_ROOM_KEY),
            help_room=await label(HELP_ROOM_KEY),
            management=await label(MANAGEMENT_SPACE_KEY),
        )

    def sync(self, room_id: str | None = None) -> Change:
        rooms = {room_id} if room_id else {ALL_ROOMS}
        what = self.room_label(room_id) if room_id else "all managed rooms"
        return self._apply(Change(f"Checking {what} now.", rooms))


def _template_values(data: dict[str, Any]) -> list[int]:
    values: list[int] = []
    for value in data.values():
        values.extend(value.values() if isinstance(value, dict) else [value])
    return values


def _creators_privileged(room_version: str) -> bool:
    from matrix_bot.matrix.state import creators_are_privileged

    return creators_are_privileged(room_version)
