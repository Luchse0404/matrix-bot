"""User lifecycle (docs/DESIGN.md §5).

State-driven and idempotent: the root space's member list is compared with the
`users` table whenever the root space changes, and after every (re)start.

- joined, unknown          -> create the user and give them the default role
- joined, grace running    -> clear `left_root_at` (their roles are still there)
- left (not via the bot)   -> set `left_root_at`; the reconciler kicks them everywhere
- grace period over        -> delete the user and their roles (housekeeping)
- timed ban expired        -> delete the ban; the reconciler lifts it (housekeeping)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import AuditLog, Ban, Role, Setting, User, UserRole
from matrix_bot.matrix.state import StateCache
from matrix_bot.reconcile.snapshot import ROOT_SPACE_KEY

log = logging.getLogger(__name__)

DEFAULT_ROLE_NAME = "everyone"


@dataclass
class RootChanges:
    joined: list[str] = field(default_factory=list)
    returned: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.joined or self.returned or self.left)


@dataclass
class Housekeeping:
    expired_bans: list[str] = field(default_factory=list)
    removed_users: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.expired_bans or self.removed_users)


async def ensure_default_role(db: Database) -> Role:
    """Make sure exactly one default ("universal") role exists."""
    async with db.session() as s:
        role = (await s.scalars(select(Role).where(Role.is_default.is_(True)))).first()
        if role is not None:
            return role
        role = (await s.scalars(select(Role).where(Role.name == DEFAULT_ROLE_NAME))).first()
        if role is None:
            role = Role(name=DEFAULT_ROLE_NAME, description="Everyone in the community space")
            s.add(role)
        role.is_default = True
        s.add(AuditLog(actor="system", action="role.default", details={"role": role.name}))
        log.info("Default role is %r", role.name)
        return role


class Lifecycle:
    def __init__(
        self,
        db: Database,
        cache: StateCache,
        *,
        bot_id: str,
        grace: timedelta,
        on_dirty: Callable[[], None],
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.cache = cache
        self.bot_id = bot_id
        self.grace = grace
        self.on_dirty = on_dirty
        self.clock = clock

    async def on_rooms_changed(self, room_ids: set[str]) -> None:
        root_id = await self.root_space_id()
        if root_id and root_id in room_ids:
            await self.sync_root(root_id)

    async def root_space_id(self) -> str | None:
        async with self.db.session() as s:
            setting = await s.get(Setting, ROOT_SPACE_KEY)
        return setting.value if setting else None

    async def sync_root(self, root_id: str) -> RootChanges:
        changes = RootChanges()
        state = self.cache.get(root_id)
        if state is None or state.membership(self.bot_id) != "join":
            log.warning("Bot is not in the root space %s; lifecycle paused", root_id)
            return changes

        now = self.clock()
        async with self.db.session() as s:
            users = {u.user_id: u for u in (await s.scalars(select(User))).all()}
            default = (await s.scalars(select(Role).where(Role.is_default.is_(True)))).first()

            for user_id, member in sorted(state.members.items()):
                if user_id == self.bot_id:
                    continue
                user = users.get(user_id)
                if member.membership == "join":
                    if user is None:
                        user = User(user_id=user_id, first_seen=now)
                        s.add(user)
                        changes.joined.append(user_id)
                    elif user.left_root_at is not None:
                        user.left_root_at = None
                        changes.returned.append(user_id)
                    if member.display_name:
                        user.display_name = member.display_name
                elif (
                    # Left, rejected the invite or was kicked by someone else. A "leave" sent
                    # by the bot is an unban or a revoked invite, not a departure.
                    member.membership == "leave"
                    and member.sender != self.bot_id
                    and user is not None
                    and user.left_root_at is None
                ):
                    user.left_root_at = now
                    changes.left.append(user_id)

            if changes.joined and default is not None:
                # Users must be written before their role links (foreign key). SQLAlchemy
                # doesn't order inserts between models without a relationship between them.
                await s.flush()
                s.add_all(
                    UserRole(user_id=user_id, role_id=default.id, granted_by="system")
                    for user_id in changes.joined
                )

            for action, ids in (
                ("user.joined", changes.joined),
                ("user.returned", changes.returned),
                ("user.left", changes.left),
            ):
                for user_id in ids:
                    s.add(AuditLog(actor="system", action=action, details={"user_id": user_id}))

        if changes:
            log.info(
                "Root space: %d joined, %d returned, %d left",
                len(changes.joined),
                len(changes.returned),
                len(changes.left),
            )
            self.on_dirty()
        return changes

    async def housekeeping(self) -> Housekeeping:
        result = Housekeeping()
        now = self.clock()
        async with self.db.session() as s:
            expired = (
                await s.scalars(
                    select(Ban).where(Ban.expires_at.is_not(None), Ban.expires_at <= now)
                )
            ).all()
            for ban in expired:
                result.expired_bans.append(ban.user_id)
                await s.delete(ban)
                s.add(
                    AuditLog(actor="system", action="ban.expired", details={"user_id": ban.user_id})
                )

            cutoff = now - self.grace
            gone = (await s.scalars(select(User.user_id).where(User.left_root_at <= cutoff))).all()
            if gone:
                await s.execute(delete(User).where(User.user_id.in_(gone)))
                for user_id in gone:
                    result.removed_users.append(user_id)
                    s.add(
                        AuditLog(
                            actor="system",
                            action="user.removed",
                            details={"user_id": user_id, "reason": "grace period over"},
                        )
                    )
        if result:
            log.info(
                "Housekeeping: %d bans expired, %d users removed",
                len(result.expired_bans),
                len(result.removed_users),
            )
            self.on_dirty()
        return result

    async def run(self, interval: float = 60.0) -> None:
        while True:
            try:
                await self.housekeeping()
            except Exception:
                log.exception("Housekeeping failed")
            await asyncio.sleep(interval)
