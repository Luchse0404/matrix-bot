"""Load a reconciler Snapshot from the database in a handful of queries."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import (
    Ban,
    Hierarchy,
    Room,
    RoomRole,
    Setting,
    Template,
    User,
    UserRole,
)
from matrix_bot.reconcile.hierarchy import Tree
from matrix_bot.reconcile.plan import RoomSpec, Snapshot

ROOT_SPACE_KEY = "root_space_id"
MANAGEMENT_SPACE_KEY = "management_space_id"
COMMAND_ROOM_KEY = "command_room_id"
HELP_ROOM_KEY = "help_room_id"


async def load_snapshot(db: Database, bot_id: str, max_level: int) -> Snapshot:
    async with db.session() as s:
        root = await s.get(Setting, ROOT_SPACE_KEY)
        templates = {t.id: t.power_levels for t in (await s.scalars(select(Template))).all()}

        grants: dict[str, dict[int, int]] = defaultdict(dict)
        for rr in (await s.scalars(select(RoomRole))).all():
            grants[rr.room_id][rr.role_id] = rr.power_level

        rooms: dict[str, RoomSpec] = {}
        for room in (await s.scalars(select(Room).where(Room.managed.is_(True)))).all():
            template = templates.get(room.template_id) if room.template_id else None
            rooms[room.room_id] = RoomSpec(
                room_id=room.room_id,
                is_space=room.is_space,
                template={k: v for k, v in template.items() if k != "users"} if template else None,
                grants=dict(grants.get(room.room_id, {})),
            )

        roles_of: dict[str, set[int]] = defaultdict(set)
        for ur in (await s.scalars(select(UserRole))).all():
            roles_of[ur.user_id].add(ur.role_id)

        active: dict[str, frozenset[int]] = {}
        departed: set[str] = set()
        for user in (await s.scalars(select(User))).all():
            if user.left_root_at is None:
                active[user.user_id] = frozenset(roles_of.get(user.user_id, ()))
            else:
                departed.add(user.user_id)

        now = utcnow()
        bans = {
            b.user_id: b.reason
            for b in (await s.scalars(select(Ban))).all()
            if b.expires_at is None or b.expires_at > now  # housekeeping may lag a little
        }

    return Snapshot(
        bot_id=bot_id,
        max_level=max_level,
        root_space_id=root.value if root else None,
        rooms=rooms,
        user_roles=active,
        departed=frozenset(departed),
        bans=bans,
    )


async def load_tree(db: Database) -> Tree:
    async with db.session() as s:
        settings = {
            row.key: row.value
            for row in (
                await s.scalars(
                    select(Setting).where(Setting.key.in_([ROOT_SPACE_KEY, MANAGEMENT_SPACE_KEY]))
                )
            ).all()
        }
        rooms = (await s.scalars(select(Room))).all()
        rows = (await s.scalars(select(Hierarchy))).all()
    # The root and management spaces never have a place inside the tree.
    root, management = settings.get(ROOT_SPACE_KEY), settings.get(MANAGEMENT_SPACE_KEY)
    rows = [r for r in rows if r.child_id not in (root, management) and r.parent_id != management]
    return Tree(
        root=root,
        management=management,
        parent_of={r.child_id: r.parent_id for r in rows},
        position={r.child_id: r.position for r in rows},
        is_space={r.room_id: r.is_space for r in rooms},
        managed=frozenset(r.room_id for r in rooms if r.managed),
    )
