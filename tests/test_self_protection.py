"""The bot must never kick, ban, demote or remove itself, whatever the database says."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from matrix_bot.db.models import Ban, Controller, Role, Room, RoomRole, Setting, User, UserRole
from matrix_bot.lifecycle import Lifecycle, ensure_default_role
from matrix_bot.matrix.state import RoomState, StateCache
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.reconcile.plan import RoomSpec, Snapshot, plan_room
from matrix_bot.reconcile.reconciler import Reconciler
from matrix_bot.reconcile.snapshot import ROOT_SPACE_KEY
from matrix_bot.services import ServiceError, Services
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client, member, power_levels

ROOM, ROOT = "!room:example.org", "!root:example.org"
ALICE = "@alice:example.org"


def room(room_id=ROOM, *events, users=None, v12_creator=None, **pl):
    state = RoomState(room_id)
    create = {"room_version": "12"} if v12_creator else {}
    state.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": v12_creator or OWNER,
            "content": create,
        }
    )
    base = {} if v12_creator == BOT else {BOT: 90}
    if v12_creator != OWNER:
        base[OWNER] = 100
    state.apply(power_levels({**base, **(users or {})}, **pl))
    for e in (member(OWNER, "join"), member(BOT, "join"), *events):
        state.apply(e)
    return state


def snap(**kw):
    base = dict(
        bot_id=BOT,
        max_level=89,
        root_space_id=ROOT,
        rooms={},
        user_roles={},
        departed=frozenset(),
        bans={},
    )
    return Snapshot(**{**base, **kw})


def targets(plan):
    return (
        {u for u, _ in plan.kicks}
        | {u for u, _ in plan.bans}
        | set(plan.unbans)
        | set(plan.invites)
    )


# --------------------------------------------------------------------------- planner


def test_room_without_any_grant_kicks_everyone_but_the_bot_and_owners():
    plan = plan_room(RoomSpec(ROOM), snap(), room(ROOM, member(ALICE, "join")))
    assert [u for u, _ in plan.kicks] == [ALICE]


def test_bot_on_the_ban_list_is_never_banned_or_kicked():
    s = snap(bans={BOT: "oops", ALICE: "spam"})
    plan = plan_room(RoomSpec(ROOM), s, room(ROOM, member(ALICE, "join")))
    assert BOT not in targets(plan)
    assert plan.bans == [(ALICE, "spam")]


def test_bot_marked_as_departed_is_not_kicked():
    plan = plan_room(RoomSpec(ROOM), snap(departed=frozenset({BOT})), room())
    assert BOT not in targets(plan)


def test_bot_with_a_low_role_keeps_its_own_level():
    spec = RoomSpec(ROOM, grants={1: 10})
    s = snap(user_roles={BOT: frozenset({1}), ALICE: frozenset({1})})
    plan = plan_room(spec, s, room(ROOM, member(ALICE, "join")))
    assert plan.power_levels["users"][BOT] == 90
    assert BOT not in targets(plan)


def test_bot_entry_survives_when_the_power_levels_list_lacks_it():
    """Bot's 90 comes from users_default; a template lowering the default must pin it."""
    state = room(users_default=90)
    state.power_levels["users"].pop(BOT)
    assert state.user_level(BOT) == 90
    spec = RoomSpec(ROOM, template={"users_default": 0})
    pl = plan_room(spec, snap(), state).power_levels
    assert pl["users_default"] == 0 and pl["users"][BOT] == 90


def test_template_cannot_lock_the_bot_out():
    spec = RoomSpec(ROOM, template={"events": {"m.room.power_levels": 100}, "kick": 100})
    state = room(ROOM, events={"m.room.power_levels": 90})
    plan = plan_room(spec, snap(), state)
    pl = plan.power_levels or state.power_levels  # None: nothing it may change
    assert pl["events"]["m.room.power_levels"] == 90  # can't raise it above itself
    assert "kick" not in pl


def test_v12_room_created_by_the_bot():
    state = room(ROOM, member(ALICE, "join"), v12_creator=BOT)
    plan = plan_room(RoomSpec(ROOM, grants={1: 0}), snap(user_roles={ALICE: frozenset({1})}), state)
    assert BOT not in targets(plan)
    assert BOT not in (plan.power_levels or state.power_levels).get("users", {})


def test_root_space_never_kicks_the_bot():
    plan = plan_room(RoomSpec(ROOT), snap(departed=frozenset({BOT}), bans={BOT: "x"}), room(ROOT))
    assert BOT not in targets(plan)


# --------------------------------------------------------------------------- lifecycle


async def test_lifecycle_ignores_the_bot(db):
    await ensure_default_role(db)
    async with db.session() as s:
        s.add(Setting(key=ROOT_SPACE_KEY, value=ROOT))
        s.add(User(user_id=BOT))  # e.g. an admin gave the bot a role
    cache = StateCache()
    cache.rooms[ROOT] = room(ROOT)
    lc = Lifecycle(db, cache, bot_id=BOT, grace=timedelta(days=7), on_dirty=lambda: None)
    cache.rooms[ROOT].apply(member(BOT, "leave"))  # bot's own leave
    cache.rooms[ROOT].apply(member(BOT, "join"))
    changes = await lc.sync_root(ROOT)
    assert BOT not in changes.joined + changes.left + changes.returned
    async with db.session() as s:
        assert (await s.get(User, BOT)).left_root_at is None


# --------------------------------------------------------------------------- services


async def test_services_refuse_to_ban_the_bot(db):
    services = Services(
        db,
        StateCache(),
        None,
        None,
        bot_id=BOT,
        max_level=89,  # type: ignore
        grace=timedelta(days=7),
    )
    with pytest.raises(ServiceError):
        await services.ban(BOT, None, "", OWNER)


# --------------------------------------------------------------------------- sync / invites


async def test_stale_invite_never_makes_the_bot_leave_a_known_room(db):
    """A cached sync can replay an old invite for a room the bot is in, after the
    inviting admin was removed. Rejecting it would mean leaving the room."""
    hs = FakeHomeserver()
    cache = StateCache()
    sync = SyncLoop(make_client(hs), cache, db)
    async with db.session() as s:
        s.add(Room(room_id=ROOM, name="General", managed=True))
    invite = {
        "rooms": {
            "invite": {
                ROOM: {
                    "invite_state": {
                        "events": [
                            {
                                "type": "m.room.member",
                                "state_key": BOT,
                                "sender": "@former-admin:example.org",
                                "content": {"membership": "invite"},
                            }
                        ]
                    }
                }
            }
        }
    }
    await sync.handle(invite, initial=True)  # cache doesn't know the room yet
    assert not any(p.endswith("/leave") for _, p, _ in hs.requests)


async def test_unknown_room_invites_from_strangers_are_still_rejected(db):
    hs = FakeHomeserver()
    sync = SyncLoop(make_client(hs), StateCache(), db)
    invite = {
        "rooms": {
            "invite": {
                "!new:example.org": {
                    "invite_state": {
                        "events": [
                            {
                                "type": "m.room.member",
                                "state_key": BOT,
                                "sender": ALICE,
                                "content": {"membership": "invite"},
                            }
                        ]
                    }
                }
            }
        }
    }
    await sync.handle(invite, initial=False)
    assert ("POST", "/rooms/!new:example.org/leave", {}) in hs.requests


# --------------------------------------------------------------------------- full run


async def test_full_reconcile_never_targets_the_bot(db):
    """Worst case database: the bot is banned, departed and has a low role."""
    await ensure_default_role(db)
    hs = FakeHomeserver()
    client = make_client(hs)
    cache = StateCache()
    cache.rooms[ROOM] = room(ROOM, member(ALICE, "join"))
    cache.rooms[ROOT] = room(ROOT, member(ALICE, "join"))
    async with db.session() as s:
        s.add(Controller(user_id=OWNER))
        s.add(Setting(key=ROOT_SPACE_KEY, value=ROOT))
        s.add_all(
            [Room(room_id=ROOM, managed=True), Room(room_id=ROOT, managed=True, is_space=True)]
        )
        role = Role(name="low")
        s.add(role)
        s.add(User(user_id=BOT, left_root_at=datetime.now(UTC)))
        s.add(Ban(user_id=BOT, reason="should never apply"))
        await s.flush()
        s.add(UserRole(user_id=BOT, role_id=role.id))
        s.add(RoomRole(room_id=ROOM, role_id=role.id, power_level=5))
    rec = Reconciler(db, client, cache, max_level=89, debounce=0, sweep_interval=3600)
    await rec.reconcile({"*"})
    for method, path, body in hs.writes():
        assert (body or {}).get("user_id") != BOT, (method, path, body)
        if path.endswith("m.room.power_levels/"):
            assert body["users"][BOT] == 90
        assert not path.endswith("/leave")
    assert any(p.endswith("/kick") for _, p, _ in hs.writes())  # alice is still handled
    async with db.session() as s:
        assert (await s.scalars(select(Ban.user_id))).all() == [BOT]
