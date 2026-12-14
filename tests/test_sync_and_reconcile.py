from __future__ import annotations

import asyncio
import contextlib

import httpx
import pytest
from sqlalchemy import select

from matrix_bot.config import Settings
from matrix_bot.db.models import (
    AuditLog,
    Ban,
    Controller,
    ObservedLevel,
    Role,
    Room,
    RoomRole,
    Setting,
    User,
    UserRole,
)
from matrix_bot.matrix.auth import LoginError, ensure_login
from matrix_bot.matrix.state import StateCache
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.reconcile.reconciler import Reconciler
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client, member, power_levels

ROOM = "!room:example.org"
ALICE, BOB, EVE = "@alice:example.org", "@bob:example.org", "@eve:example.org"


def initial_sync(room_id=ROOM, *extra, users=None):
    return {
        "next_batch": "s1",
        "rooms": {
            "join": {
                room_id: {
                    "state": {
                        "events": [
                            {
                                "type": "m.room.create",
                                "state_key": "",
                                "sender": OWNER,
                                "content": {},
                            },
                            {
                                "type": "m.room.name",
                                "state_key": "",
                                "sender": OWNER,
                                "content": {"name": "General"},
                            },
                            power_levels({OWNER: 100, BOT: 90, **(users or {})}),
                            member(OWNER, "join"),
                            member(BOT, "join"),
                        ]
                    },
                    "timeline": {"events": list(extra)},
                }
            }
        },
    }


@pytest.fixture
def hs():
    return FakeHomeserver()


@pytest.fixture
def setup(db, hs):
    client = make_client(hs)
    cache = StateCache()
    rec = Reconciler(db, client, cache, max_level=89, debounce=0, sweep_interval=3600)
    sync = SyncLoop(client, cache, db)
    sync.add_change_listener(rec.on_rooms_changed)
    return client, cache, rec, sync


async def test_initial_sync_registers_rooms_and_observed_levels(db, setup):
    _, cache, _, sync = setup
    await sync.handle(initial_sync(ROOM, member(ALICE, "join"), users={ALICE: 20}), initial=True)
    assert cache.get(ROOM).name == "General"
    assert cache.get(ROOM).membership(ALICE) == "join"
    async with db.session() as s:
        room = await s.get(Room, ROOM)
        assert (room.name, room.managed) == ("General", False)
        levels = {o.user_id: o.power_level for o in (await s.scalars(select(ObservedLevel))).all()}
    assert levels == {OWNER: 100, BOT: 90, ALICE: 20}


async def test_incremental_sync_tracks_changes(db, setup):
    _, cache, rec, sync = setup
    await sync.handle(initial_sync(), initial=True)
    rec._dirty.clear()
    update = {"rooms": {"join": {ROOM: {"timeline": {"events": [member(ALICE, "join")]}}}}}
    result = await sync.handle(update, initial=False)
    assert result.changed_rooms == {ROOM}
    assert rec._dirty == {ROOM}


async def test_invites_from_controllers_are_accepted(db, hs, setup):
    _, _, _, sync = setup
    async with db.session() as s:
        s.add(Controller(user_id=OWNER))

    def invite(room_id, sender):
        return {
            "invite_state": {
                "events": [
                    {
                        "type": "m.room.member",
                        "state_key": BOT,
                        "sender": sender,
                        "content": {"membership": "invite"},
                    }
                ]
            }
        }

    data = {
        "rooms": {
            "invite": {"!a:example.org": invite("!a", OWNER), "!b:example.org": invite("!b", EVE)}
        }
    }
    await sync.handle(data, initial=False)
    assert ("POST", "/join/!a:example.org", {}) in hs.requests
    assert ("POST", "/rooms/!b:example.org/leave", {}) in hs.requests


async def make_managed(db, grants: dict[str, int]) -> None:
    """Room ROOM managed; role name -> power level grants; alice=member, bob=member+mod."""
    async with db.session() as s:
        room = await s.get(Room, ROOM)
        room.managed = True
        roles = {name: Role(name=name) for name in ("member", "mod")}
        s.add_all(roles.values())
        s.add_all([User(user_id=ALICE), User(user_id=BOB)])
        await s.flush()
        for name, pl in grants.items():
            s.add(RoomRole(room_id=ROOM, role_id=roles[name].id, power_level=pl))
        s.add_all(
            [
                UserRole(user_id=ALICE, role_id=roles["member"].id),
                UserRole(user_id=BOB, role_id=roles["member"].id),
                UserRole(user_id=BOB, role_id=roles["mod"].id),
            ]
        )


async def test_reconcile_applies_db_state_once(db, hs, setup):
    _, _, rec, sync = setup
    await sync.handle(
        initial_sync(ROOM, member(EVE, "join"), member(ALICE, "join"), member(ALICE, "leave")),
        initial=True,
    )
    await make_managed(db, {"member": 0, "mod": 50})

    await rec.reconcile({"*"})
    writes = hs.writes()
    assert (
        "PUT",
        f"/rooms/{ROOM}/state/m.room.power_levels/",
        {"users": {OWNER: 100, BOT: 90, BOB: 50}},
    ) in writes
    assert (
        "POST",
        f"/rooms/{ROOM}/kick",
        {"user_id": EVE, "reason": "No role grants access to this room"},
    ) in writes
    invites = sorted(b["user_id"] for m, p, b in writes if p.endswith("/invite"))
    assert invites == [ALICE, BOB]
    assert len(writes) == 4

    # Optimistic cache updates: a second pass before the sync echo does nothing.
    await rec.reconcile({ROOM})
    assert len(hs.writes()) == 4

    async with db.session() as s:
        log = (await s.scalars(select(AuditLog).where(AuditLog.action == "reconcile"))).one()
    assert log.details["invite"] == [ALICE, BOB]


async def test_reconcile_bans_everywhere(db, hs, setup):
    _, _, rec, sync = setup
    await sync.handle(initial_sync(), initial=True)
    await make_managed(db, {"member": 0})
    async with db.session() as s:
        s.add(Ban(user_id=EVE, reason="spam"))
    await rec.reconcile({"*"})
    assert ("POST", f"/rooms/{ROOM}/ban", {"user_id": EVE, "reason": "spam"}) in hs.writes()


async def test_failed_actions_are_logged_and_skipped(db, hs, setup):
    _, cache, rec, sync = setup
    await sync.handle(initial_sync(), initial=True)
    await make_managed(db, {"member": 0})
    hs.on(
        "POST",
        r"/rooms/.+/invite",
        lambda r, b: (
            httpx.Response(403, json={"errcode": "M_FORBIDDEN"}) if b["user_id"] == ALICE else None
        ),
    )
    await rec.reconcile({"*"})
    assert cache.get(ROOM).membership(ALICE) is None  # not marked as invited
    assert cache.get(ROOM).membership(BOB) == "invite"


async def test_unmanaged_rooms_are_left_alone(db, hs, setup):
    _, _, rec, sync = setup
    await sync.handle(initial_sync(ROOM, member(EVE, "join")), initial=True)
    await rec.reconcile({"*"})
    assert hs.writes() == []


# ---------------------------------------------------------------- login


def settings(**kw):
    base = {"matrix_homeserver": "https://hs.example.org", "matrix_user_id": BOT}
    return Settings(_env_file=None, **{**base, **kw})


async def test_password_login_stores_and_reuses_token(db, hs):
    hs.on(
        "POST",
        r"/login",
        lambda r, b: httpx.Response(
            200, json={"access_token": "new", "device_id": "DEV", "user_id": BOT}
        ),
    )
    client = make_client(hs)
    client.access_token = None
    await ensure_login(client, db, settings(matrix_password="pw"))
    async with db.session() as s:
        assert (await s.get(Setting, "matrix_access_token")).value == "new"
        assert (await s.get(Setting, "matrix_device_id")).value == "DEV"

    hs.requests.clear()
    client2 = make_client(hs)
    client2.access_token = None
    await ensure_login(client2, db, settings(matrix_password="pw"))
    assert client2.access_token == "new"
    assert not any(p == "/login" for _, p, _ in hs.requests)


async def test_expired_stored_token_logs_in_again_with_same_device(db, hs):
    async with db.session() as s:
        s.add_all(
            [
                Setting(key="matrix_access_token", value="old"),
                Setting(key="matrix_device_id", value="DEV"),
            ]
        )

    def whoami(request, body):
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401, json={"errcode": "M_UNKNOWN_TOKEN"})
        return None

    hs.on("GET", r"/account/whoami", whoami)
    hs.on(
        "POST",
        r"/login",
        lambda r, b: httpx.Response(200, json={"access_token": "fresh", "device_id": "DEV"}),
    )
    client = make_client(hs)
    await ensure_login(client, db, settings(matrix_password="pw"))
    login = next(b for m, p, b in hs.requests if p == "/login")
    assert login["device_id"] == "DEV"
    assert client.access_token == "fresh"


async def test_token_for_wrong_user_is_rejected(db, hs):
    hs.on(
        "GET",
        r"/account/whoami",
        lambda r, b: httpx.Response(200, json={"user_id": "@other:example.org"}),
    )
    with pytest.raises(LoginError):
        await ensure_login(make_client(hs), db, settings(matrix_access_token="tok"))


async def test_worker_waits_for_initial_sync_then_reconciles_everything(db, hs, setup):
    _, _, rec, sync = setup
    await make_room_registered(sync)
    await make_managed(db, {"member": 0})
    task = asyncio.create_task(rec.run())
    await asyncio.sleep(0.05)
    assert hs.writes() == []  # not ready yet
    rec.ready.set()
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(hs.writes()) >= 2:
            break
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task  # finish cleanly before the db fixture closes the engine
    invites = sorted(b["user_id"] for m, p, b in hs.writes() if p.endswith("/invite"))
    assert invites == [ALICE, BOB]


async def make_room_registered(sync):
    await sync.handle(initial_sync(), initial=True)


async def test_deferred_action_marks_room_for_retry(db, hs, setup):
    _, cache, rec, sync = setup
    await sync.handle(initial_sync(), initial=True)
    await make_managed(db, {"member": 0})
    hs.on(
        "POST",
        r"/rooms/.+/invite",
        lambda r, b: (
            httpx.Response(429, json={"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 100_000})
            if b["user_id"] == ALICE
            else None
        ),
    )
    calls = []
    loop = asyncio.get_running_loop()
    orig = loop.call_later
    loop.call_later = lambda delay, cb, *a: calls.append(delay) or orig(0, cb, *a)  # type: ignore
    try:
        await rec.reconcile({"*"})
        await asyncio.sleep(0)
    finally:
        loop.call_later = orig  # type: ignore
    assert calls == [101.0]
    assert cache.get(ROOM).membership(BOB) == "invite"  # other actions went ahead
    assert rec._dirty == {ROOM}


async def test_refresh_replaces_stale_state(db, hs, setup):
    _, cache, rec, sync = setup
    await sync.handle(initial_sync(ROOM, member(EVE, "join")), initial=True)
    fresh = initial_sync()["rooms"]["join"][ROOM]["state"]["events"] + [member(ALICE, "join")]
    hs.on("GET", r"/rooms/!room:example.org/state", lambda r, b: httpx.Response(200, json=fresh))
    hs.on(
        "GET",
        r"/rooms/!gone:example.org/state",
        lambda r, b: httpx.Response(403, json={"errcode": "M_FORBIDDEN"}),
    )
    rec._dirty.clear()
    await sync.refresh([ROOM, "!gone:example.org"])
    state = cache.get(ROOM)
    assert state.membership(EVE) is None and state.membership(ALICE) == "join"
    assert rec._dirty == {ROOM}
