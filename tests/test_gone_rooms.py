"""Rooms the bot was removed from, or that were deleted."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from matrix_bot.db.models import Hierarchy, Role, Room, RoomRole, Setting
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.services import ServiceError
from tests.fakes import BOT, OWNER, member, power_levels
from tests.test_commands import ADMIN, CMD, EVENTS, GENERAL, HELP, ROOT, chat  # noqa: F401


@pytest.fixture
def world(chat, db):  # noqa: F811
    chat.joined = {CMD, HELP, ROOT, GENERAL, EVENTS}
    chat.hs.on(
        "GET",
        r"/joined_rooms",
        lambda r, b: httpx.Response(200, json={"joined_rooms": sorted(chat.joined)}),
    )
    chat.sync = SyncLoop(chat.dispatcher.client, chat.cache, db)
    return chat


async def ids(db):
    async with db.session() as s:
        return set((await s.scalars(select(Room.room_id))).all())


async def set_up(db, room_id, *, managed=False):
    async with db.session() as s:
        role = (await s.scalars(select(Role))).first()
        s.add(RoomRole(room_id=room_id, role_id=role.id, power_level=5))
        s.add(Hierarchy(child_id=room_id, parent_id=ROOT, position=1))
        (await s.get(Room, room_id)).managed = managed


async def test_rooms_without_setup_disappear(world, db):
    world.joined.remove(EVENTS)
    assert await world.sync.check_joined_rooms() == [EVENTS]
    assert await ids(db) == {CMD, HELP, ROOT, GENERAL}
    assert world.cache.get(EVENTS) is None


@pytest.mark.parametrize("managed", [False, True])
async def test_rooms_with_setup_are_kept_and_listed_separately(world, db, managed):
    await set_up(db, GENERAL, managed=managed)
    world.joined.remove(GENERAL)
    assert await world.sync.check_joined_rooms() == []
    managed_rooms, unmanaged = await world.services.list_rooms()
    assert GENERAL not in [r.room_id for r in managed_rooms + unmanaged]
    assert [r.room_id for r in await world.services.gone_rooms()] == [GENERAL]
    assert "no longer in (1)" in await world.say(CMD, ADMIN, "!room list")
    assert ("no longer in this room" in await world.say(CMD, ADMIN, "!status")) is managed


async def test_command_and_help_room_are_kept(world, db):
    world.joined -= {CMD, HELP}
    assert await world.sync.check_joined_rooms() == []
    problems = (await world.services.status()).problems
    assert len([p for ps in problems.values() for p in ps if "no longer in" in p]) == 2


async def test_forgetting_removes_setup_and_space_link(world, db):
    await set_up(db, GENERAL, managed=True)
    world.cache.rooms[ROOT].apply(
        {
            "type": "m.space.child",
            "state_key": GENERAL,
            "sender": BOT,
            "content": {"via": ["example.org"]},
        }
    )
    await world.sync.check_joined_rooms()
    with pytest.raises(ServiceError, match="still in"):
        await world.services.forget_room(GENERAL, ADMIN)
    world.joined.remove(GENERAL)
    await world.sync.check_joined_rooms()
    assert "Removed General" in await world.say(CMD, ADMIN, "!room forget General")
    assert ("PUT", f"/rooms/{ROOT}/state/m.space.child/{GENERAL}", {}) in world.hs.writes()
    assert GENERAL not in await ids(db)
    async with db.session() as s:
        assert (await s.scalars(select(RoomRole))).all() == []
        assert (await s.scalars(select(Hierarchy))).all() == []


async def test_forgetting_a_special_room_clears_the_setting(world, db):
    world.joined.remove(HELP)
    await world.sync.check_joined_rooms()
    await world.services.forget_room(HELP, ADMIN)
    async with db.session() as s:
        assert await s.get(Setting, "help_room_id") is None
        assert await s.get(Setting, "command_room_id") is not None


async def test_joined_rooms_missing_from_a_stale_sync_are_not_dropped(world, db):
    world.cache.forget(EVENTS)  # e.g. a cached initial sync
    state = [power_levels({OWNER: 100, BOT: 90}), member(BOT, "join")]
    world.hs.on("GET", r"/rooms/.+/state", lambda r, b: httpx.Response(200, json=state))
    assert await world.sync.check_joined_rooms() == []
    assert EVENTS in await ids(db) and not world.services.is_gone(EVENTS)


async def test_nothing_looks_gone_before_the_first_check(world):
    world.cache.rooms.clear()  # the web UI is up before the initial sync
    assert await world.services.gone_rooms() == []
    with pytest.raises(ServiceError):
        await world.services.forget_room(GENERAL, ADMIN)


async def test_failed_request_drops_nothing(world, db):
    from matrix_bot.matrix.client import MatrixError

    world.hs.on("GET", r"/joined_rooms", lambda r, b: httpx.Response(500, json={}))
    with pytest.raises(MatrixError):
        await world.sync.check_joined_rooms()
    assert len(await ids(db)) == 5
