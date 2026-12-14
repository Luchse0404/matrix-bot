from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from matrix_bot.db.models import AuditLog, Ban, Role, Room, RoomRole, Setting, User, UserRole
from matrix_bot.lifecycle import Lifecycle, ensure_default_role
from matrix_bot.matrix.state import StateCache
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.reconcile.reconciler import Reconciler
from matrix_bot.reconcile.snapshot import ROOT_SPACE_KEY, load_snapshot
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client, member, power_levels

ROOT = "!root:example.org"
ROOM = "!room:example.org"
ALICE, BOB, EVE = "@alice:example.org", "@bob:example.org", "@eve:example.org"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def env(db):
    await ensure_default_role(db)
    async with db.session() as s:
        s.add(Setting(key=ROOT_SPACE_KEY, value=ROOT))
    cache = StateCache()
    root = cache.room(ROOT)
    for e in (power_levels({OWNER: 100, BOT: 90}), member(OWNER, "join"), member(BOT, "join")):
        root.apply(e)
    dirty: list[bool] = []
    clock = Clock()
    lc = Lifecycle(
        db,
        cache,
        bot_id=BOT,
        grace=timedelta(days=7),
        on_dirty=lambda: dirty.append(True),
        clock=clock,
    )
    return lc, root, dirty, clock


async def roles_of(db, user_id):
    async with db.session() as s:
        user = await s.get(User, user_id)
        return None if user is None else sorted(r.name for r in user.roles)


async def test_default_role_created_once(db):
    role = await ensure_default_role(db)
    assert (role.name, role.is_default) == ("everyone", True)
    again = await ensure_default_role(db)
    assert again.id == role.id
    async with db.session() as s:
        assert len((await s.scalars(select(Role))).all()) == 1


async def test_existing_everyone_role_becomes_default(db):
    async with db.session() as s:
        s.add(Role(name="everyone"))
    role = await ensure_default_role(db)
    assert role.is_default


async def test_new_member_gets_default_role(db, env):
    lc, root, dirty, _ = env
    root.apply({**member(ALICE, "join"), "content": {"membership": "join", "displayname": "Al"}})
    changes = await lc.sync_root(ROOT)
    assert changes.joined == sorted([OWNER, ALICE])  # the owner is a member too
    assert await roles_of(db, ALICE) == ["everyone"]
    async with db.session() as s:
        assert (await s.get(User, ALICE)).display_name == "Al"
    assert dirty == [True]

    # Idempotent: nothing changes the second time, and nothing is marked dirty.
    assert not await lc.sync_root(ROOT)
    assert dirty == [True]


async def test_leaving_starts_grace_and_returning_restores(db, env):
    lc, root, _, clock = env
    root.apply(member(ALICE, "join"))
    await lc.sync_root(ROOT)
    async with db.session() as s:
        mod = Role(name="mod")
        s.add(mod)
        await s.flush()
        s.add(UserRole(user_id=ALICE, role_id=mod.id))

    root.apply(member(ALICE, "leave"))
    clock.now = T0 + timedelta(hours=1)
    assert (await lc.sync_root(ROOT)).left == [ALICE]
    async with db.session() as s:
        assert (await s.get(User, ALICE)).left_root_at == clock.now

    clock.now = T0 + timedelta(days=3)
    root.apply(member(ALICE, "join"))
    assert (await lc.sync_root(ROOT)).returned == [ALICE]
    assert await roles_of(db, ALICE) == ["everyone", "mod"]  # roles kept within grace


async def test_rejecting_root_invite_counts_as_leaving(db, env):
    lc, root, _, _ = env
    async with db.session() as s:
        s.add(User(user_id=BOB))
    await lc.sync_root(ROOT)  # registers the owner
    root.apply(member(BOB, "invite", sender=BOT))
    assert not await lc.sync_root(ROOT)
    root.apply(member(BOB, "leave"))
    assert (await lc.sync_root(ROOT)).left == [BOB]


async def test_leave_sent_by_bot_is_not_a_departure(db, env):
    """An unban by the bot leaves membership 'leave' with the bot as sender."""
    lc, root, _, _ = env
    async with db.session() as s:
        s.add(User(user_id=EVE))
    await lc.sync_root(ROOT)  # registers the owner
    root.apply(member(EVE, "ban", sender=BOT))
    root.apply(member(EVE, "leave", sender=BOT))
    assert not await lc.sync_root(ROOT)


async def test_kick_by_moderator_counts_as_leaving(db, env):
    lc, root, _, _ = env
    root.apply(member(ALICE, "join"))
    await lc.sync_root(ROOT)
    root.apply(member(ALICE, "leave", sender=OWNER))
    assert (await lc.sync_root(ROOT)).left == [ALICE]


async def test_only_root_changes_trigger_sync(db, env):
    lc, root, dirty, _ = env
    root.apply(member(ALICE, "join"))
    await lc.on_rooms_changed({ROOM})
    assert await roles_of(db, ALICE) is None
    await lc.on_rooms_changed({ROOM, ROOT})
    assert await roles_of(db, ALICE) == ["everyone"]


async def test_housekeeping_removes_users_after_grace(db, env):
    lc, _, dirty, clock = env
    async with db.session() as s:
        s.add_all(
            [
                User(user_id=ALICE, left_root_at=T0),
                User(user_id=BOB, left_root_at=T0 + timedelta(days=2)),
                User(user_id=EVE),
            ]
        )
        role = (await s.scalars(select(Role))).first()
        await s.flush()
        s.add(UserRole(user_id=ALICE, role_id=role.id))

    clock.now = T0 + timedelta(days=7, minutes=1)
    result = await lc.housekeeping()
    assert result.removed_users == [ALICE]
    async with db.session() as s:
        remaining = sorted((await s.scalars(select(User.user_id))).all())
        assert remaining == [BOB, EVE]
        assert (await s.scalars(select(UserRole))).all() == []  # cascaded
        assert (await s.scalars(select(AuditLog).where(AuditLog.action == "user.removed"))).one()
    assert dirty == [True]


async def test_housekeeping_removes_expired_bans_only(db, env):
    lc, _, _, clock = env
    async with db.session() as s:
        s.add_all(
            [
                Ban(user_id=ALICE, expires_at=T0 + timedelta(hours=1)),
                Ban(user_id=BOB, expires_at=T0 + timedelta(days=1)),
                Ban(user_id=EVE),  # permanent
            ]
        )
    clock.now = T0 + timedelta(hours=2)
    assert (await lc.housekeeping()).expired_bans == [ALICE]
    async with db.session() as s:
        assert sorted((await s.scalars(select(Ban.user_id))).all()) == [BOB, EVE]


async def test_snapshot_ignores_expired_bans(db):
    now = datetime.now(UTC)
    async with db.session() as s:
        s.add_all(
            [
                Ban(user_id=ALICE, expires_at=now - timedelta(seconds=1)),
                Ban(user_id=BOB, expires_at=now + timedelta(hours=1)),
                Ban(user_id=EVE),
            ]
        )
    snap = await load_snapshot(db, BOT, 89)
    assert set(snap.bans) == {BOB, EVE}


async def test_leaving_root_kicks_from_every_room(db):
    """Full path: sync event -> lifecycle -> reconciler -> kick."""
    hs = FakeHomeserver()
    client = make_client(hs)
    cache = StateCache()
    rec = Reconciler(db, client, cache, max_level=89, debounce=0, sweep_interval=3600)
    lc = Lifecycle(db, cache, bot_id=BOT, grace=timedelta(days=7), on_dirty=rec.mark_all)
    sync = SyncLoop(client, cache, db)
    sync.add_change_listener(lc.on_rooms_changed)
    sync.add_change_listener(rec.on_rooms_changed)
    await ensure_default_role(db)

    def room(*members):
        return {
            "state": {
                "events": [
                    power_levels({OWNER: 100, BOT: 90}),
                    member(OWNER, "join"),
                    member(BOT, "join"),
                    *members,
                ]
            }
        }

    await sync.handle(
        {"rooms": {"join": {ROOT: room(member(ALICE, "join")), ROOM: room(member(ALICE, "join"))}}},
        initial=True,
    )
    async with db.session() as s:
        s.add(Setting(key=ROOT_SPACE_KEY, value=ROOT))
        for rid in (ROOT, ROOM):
            (await s.get(Room, rid)).managed = True
        default = (await s.scalars(select(Role))).one()
        s.add(RoomRole(room_id=ROOM, role_id=default.id, power_level=0))
    await lc.sync_root(ROOT)  # alice registered with the default role
    await rec.reconcile({"*"})
    assert hs.writes() == []  # alice is where she should be

    leave = {"rooms": {"join": {ROOT: {"timeline": {"events": [member(ALICE, "leave")]}}}}}
    await sync.handle(leave, initial=False)
    await rec.reconcile(rec._dirty)
    assert (
        "POST",
        f"/rooms/{ROOM}/kick",
        {"user_id": ALICE, "reason": "Left the community space"},
    ) in hs.writes()
    assert not any(p.startswith(f"/rooms/{ROOT}/") for _, p, _ in hs.writes())


async def test_many_new_members_at_once(db, env):
    """Regression: role links were sometimes inserted before their users (FK error)."""
    lc, root, _, _ = env
    users = [f"@user{i:02d}:example.org" for i in range(40)]
    for user_id in users:
        root.apply(member(user_id, "join"))
    changes = await lc.sync_root(ROOT)
    assert len(changes.joined) == 41  # + owner
    async with db.session() as s:
        assert len((await s.scalars(select(UserRole))).all()) == 41
