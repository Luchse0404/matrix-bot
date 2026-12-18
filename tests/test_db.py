from __future__ import annotations

from datetime import UTC, datetime

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError

from matrix_bot.bootstrap import seed_controllers
from matrix_bot.db.base import Base
from matrix_bot.db.models import (
    Controller,
    Hierarchy,
    Role,
    Room,
    RoomRole,
    User,
    UserRole,
)


def test_migrations_match_models(db):
    """The migration chain must produce exactly the schema the models describe."""
    engine = create_engine(db.sync_url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


async def test_roles_and_grants(db):
    async with db.session() as s:
        role = Role(name="member", is_default=True)
        s.add_all([User(user_id="@alice:example.org"), Room(room_id="!a:example.org"), role])
        await s.flush()
        s.add(UserRole(user_id="@alice:example.org", role_id=role.id))
        s.add(RoomRole(room_id="!a:example.org", role_id=role.id, power_level=50))

    async with db.session() as s:
        user = await s.get(User, "@alice:example.org")
        assert [r.name for r in user.roles] == ["member"]
        room = await s.get(Room, "!a:example.org")
        assert [(g.role.name, g.power_level) for g in room.role_grants] == [("member", 50)]


async def test_power_level_capped_below_bot(db):
    async with db.session() as s:
        s.add_all([Room(room_id="!a:example.org"), Role(id=1, name="mod")])
    with pytest.raises(IntegrityError):
        async with db.session() as s:
            s.add(RoomRole(room_id="!a:example.org", role_id=1, power_level=90))


async def test_only_one_default_role(db):
    async with db.session() as s:
        s.add(Role(name="everyone", is_default=True))
    with pytest.raises(IntegrityError):
        async with db.session() as s:
            s.add(Role(name="everyone2", is_default=True))
    async with db.session() as s:  # non-default roles are unrestricted
        s.add_all([Role(name="a"), Role(name="b")])


async def test_deleting_role_cascades(db):
    async with db.session() as s:
        s.add_all(
            [
                User(user_id="@bob:example.org"),
                Room(room_id="!a:example.org"),
                Role(id=1, name="mod"),
            ]
        )
        await s.flush()
        s.add_all(
            [
                UserRole(user_id="@bob:example.org", role_id=1),
                RoomRole(room_id="!a:example.org", role_id=1, power_level=50),
            ]
        )
    async with db.session() as s:
        await s.delete(await s.get(Role, 1))
    async with db.session() as s:
        assert (await s.execute(select(UserRole))).all() == []
        assert (await s.execute(select(RoomRole))).all() == []


async def test_hierarchy_rejects_self_parent(db):
    async with db.session() as s:
        s.add(Room(room_id="!a:example.org", is_space=True))
    with pytest.raises(IntegrityError):
        async with db.session() as s:
            s.add(Hierarchy(parent_id="!a:example.org", child_id="!a:example.org"))


async def test_datetimes_are_utc_aware(db):
    when = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    async with db.session() as s:
        s.add(User(user_id="@c:example.org", left_root_at=when))
    async with db.session() as s:
        user = await s.get(User, "@c:example.org")
        assert user.left_root_at == when and user.left_root_at.tzinfo is not None
        assert user.first_seen.tzinfo is not None


async def test_seed_controllers_only_on_first_start(db):
    ids = ["@owner:example.org", "@friend:example.org"]
    assert await seed_controllers(db, ids) == ids
    assert await seed_controllers(db, ids) == []
    async with db.session() as s:
        rows = (await s.execute(select(Controller.user_id))).scalars().all()
        assert sorted(rows) == sorted(ids)
        # An admin removed in the web UI must not come back on the next restart.
        await s.delete(await s.get(Controller, "@friend:example.org"))
    assert await seed_controllers(db, ids) == []
    async with db.session() as s:
        assert (await s.execute(select(Controller.user_id))).scalars().all() == [
            "@owner:example.org"
        ]
