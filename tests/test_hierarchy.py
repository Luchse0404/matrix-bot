from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from matrix_bot.cleanup import MessageCleanup
from matrix_bot.commands.builtin import build_registry
from matrix_bot.commands.dispatcher import Dispatcher
from matrix_bot.commands.framework import BangSyntax
from matrix_bot.db.models import Controller, Hierarchy, Room, Setting
from matrix_bot.lifecycle import ensure_default_role
from matrix_bot.matrix.dm import DirectMessages
from matrix_bot.matrix.state import RoomState, StateCache
from matrix_bot.reconcile.hierarchy import Tree, find_imports, order_key, plan_tree
from matrix_bot.reconcile.reconciler import Reconciler
from matrix_bot.reconcile.snapshot import MANAGEMENT_SPACE_KEY, ROOT_SPACE_KEY
from matrix_bot.services import ServiceError, Services
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client, member, power_levels

ROOT, SUB, MGMT = "!root:example.org", "!sub:example.org", "!mgmt:example.org"
A, B, C, UNKNOWN = "!a:example.org", "!b:example.org", "!c:example.org", "!x:elsewhere.org"
VIA = {"via": ["example.org"]}


def space(room_id, *children, parents=(), space_=True, name=None):
    state = RoomState(room_id)
    state.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": OWNER,
            "content": {"type": "m.space"} if space_ else {},
        }
    )
    if name:
        state.apply(
            {"type": "m.room.name", "state_key": "", "sender": OWNER, "content": {"name": name}}
        )
    state.apply(power_levels({OWNER: 100, BOT: 90}, events={"m.room.power_levels": 90}))
    for e in (member(OWNER, "join"), member(BOT, "join")):
        state.apply(e)
    for child, order in children:
        content = dict(VIA, **({"order": order} if order else {}))
        state.apply(
            {"type": "m.space.child", "state_key": child, "sender": OWNER, "content": content}
        )
    for parent in parents:
        state.apply(
            {"type": "m.space.parent", "state_key": parent, "sender": OWNER, "content": VIA}
        )
    return state


def tree(parent_of, *, managed=(), position=None, spaces=(ROOT, SUB, MGMT), known=()):
    is_space = {r: r in spaces for r in {ROOT, SUB, MGMT, A, B, C, *known}}
    return Tree(
        root=ROOT,
        management=MGMT,
        parent_of=parent_of,
        position=position or {},
        is_space=is_space,
        managed=frozenset(managed),
    )


# --------------------------------------------------------------------------- pure rules


def test_tree_spaces_and_order():
    t = tree({SUB: ROOT, A: SUB, B: ROOT, C: None}, position={B: 0, SUB: 1})
    assert t.spaces() == {ROOT, SUB}
    assert t.children_of(ROOT) == [B, SUB]
    assert t.descendants(ROOT) == {SUB, A, B}
    assert order_key(7) == "0007"


def test_plan_adds_orders_and_removes_only_what_rows_say():
    cache = {
        ROOT: space(ROOT, (A, "0005"), (C, None), (UNKNOWN, None)),
        SUB: space(SUB),
    }
    t = tree({SUB: ROOT, A: ROOT, B: SUB, C: None}, position={SUB: 0, A: 1, B: 0})
    ops = plan_tree(t, cache.get, BOT)
    assert (ROOT, "m.space.child", SUB, {"via": ["example.org"], "order": "0000"}) in ops
    assert (ROOT, "m.space.child", A, {"via": ["example.org"], "order": "0001"}) in ops
    assert (SUB, "m.space.child", B, {"via": ["example.org"], "order": "0000"}) in ops
    assert (ROOT, "m.space.child", C, {}) in ops  # detached
    assert not any(op[2] == UNKNOWN for op in ops)  # unknown rooms are left alone


def test_moved_room_is_removed_from_old_space():
    cache = {ROOT: space(ROOT, (A, "0000")), SUB: space(SUB)}
    ops = plan_tree(tree({SUB: ROOT, A: SUB}, position={SUB: 1}), cache.get, BOT)
    assert (ROOT, "m.space.child", A, {}) in ops
    assert (SUB, "m.space.child", A, {"via": ["example.org"], "order": "0000"}) in ops


def test_nothing_to_do_when_in_line():
    cache = {ROOT: space(ROOT, (A, "0000"), (SUB, "0001")), SUB: space(SUB, (B, "0000"))}
    t = tree({A: ROOT, SUB: ROOT, B: SUB}, position={SUB: 1})
    assert plan_tree(t, cache.get, BOT) == []


def test_parent_links_only_in_managed_rooms():
    cache = {
        ROOT: space(ROOT, (A, "0000"), (B, "0000")),
        A: space(A, space_=False, parents=[SUB]),
        B: space(B, space_=False),
    }
    t = tree({A: ROOT, B: ROOT}, managed={A})
    ops = plan_tree(t, cache.get, BOT)
    assert (A, "m.space.parent", ROOT, {"via": ["example.org"], "canonical": True}) in ops
    assert not any(op[0] == B for op in ops)  # B isn't managed
    # SUB isn't part of the tree here, so A's link to it stays.
    assert (A, "m.space.parent", SUB, {}) not in ops


def test_management_space_is_add_only():
    cache = {ROOT: space(ROOT), MGMT: space(MGMT, (UNKNOWN, None), (C, None))}
    ops = plan_tree(tree({}, managed={A, ROOT}), cache.get, BOT)
    assert {op[2] for op in ops if op[0] == MGMT} == {A}  # never the root space
    assert all(op[3] for op in ops if op[0] == MGMT)  # never removes


def test_imports_known_children_without_rows():
    cache = {
        ROOT: space(ROOT, (A, "0003"), (UNKNOWN, None), (C, None), (SUB, "x")),
        SUB: space(SUB, (B, None)),
    }
    t = tree({C: None})
    imports = find_imports(t, cache.get, BOT)
    assert imports == [(A, ROOT, 1), (SUB, ROOT, 2)]  # numbered in "order" order
    assert all(child not in (UNKNOWN, C) for child, _, _ in imports)  # unknown / detached


def test_bot_outside_space_is_skipped():
    root = space(ROOT)
    root.apply(member(BOT, "leave"))
    assert plan_tree(tree({A: ROOT}), {ROOT: root}.get, BOT) == []


# --------------------------------------------------------------------------- services


class Marker:
    def __init__(self):
        self.dirty = set()

    def mark_dirty(self, rooms):
        self.dirty |= {rooms} if isinstance(rooms, str) else set(rooms)

    def force_invite(self, user, rooms=None):
        pass

    @property
    def pending(self):
        return self.dirty


@pytest.fixture
async def env(db):
    await ensure_default_role(db)
    hs = FakeHomeserver()
    created = []

    def create_room(request, body):
        import httpx

        created.append(body)
        return httpx.Response(200, json={"room_id": f"!new{len(created)}:example.org"})

    hs.on("POST", r"/createRoom", create_room)
    client = make_client(hs)
    cache = StateCache()
    for state in (
        space(ROOT, (A, "0000"), (SUB, "0001"), name="Community"),
        space(SUB, (B, None), name="Games"),
        space(MGMT, name="Mgmt"),
        space(A, space_=False, name="General"),
        space(B, space_=False, name="Chess"),
        space(C, space_=False, name="Lounge"),
    ):
        cache.rooms[state.room_id] = state
    async with db.session() as s:
        s.add(Controller(user_id=OWNER))
        for room_id, name, is_space in (
            (ROOT, "Community", True),
            (SUB, "Games", True),
            (MGMT, "Mgmt", True),
            (A, "General", False),
            (B, "Chess", False),
            (C, "Lounge", False),
        ):
            s.add(
                Room(
                    room_id=room_id,
                    name=name,
                    is_space=is_space,
                    managed=room_id in (ROOT, A, B, C),
                )
            )
        s.add(Setting(key=ROOT_SPACE_KEY, value=ROOT))
        s.add(Setting(key=MANAGEMENT_SPACE_KEY, value=MGMT))
    rec = Reconciler(db, client, cache, max_level=89, debounce=0, sweep_interval=3600)
    services = Services(
        db,
        cache,
        Marker(),
        client,
        bot_id=BOT,
        max_level=89,
        grace=timedelta(days=7),
        creator=client,
    )
    return services, rec, hs, created, db


async def rows(db):
    async with db.session() as s:
        return {
            h.child_id: (h.parent_id, h.position)
            for h in (await s.scalars(select(Hierarchy))).all()
        }


async def test_existing_structure_is_imported_not_wiped(env):
    services, rec, hs, created, db = env
    await rec.reconcile_tree()
    assert await rows(db) == {A: (ROOT, 1), SUB: (ROOT, 2), B: (SUB, 1)}
    writes = hs.writes()
    assert not any(body == {} for _, _, body in writes)  # nothing removed
    # Managed children get parent links; the management space gets every managed room.
    paths = {p for _, p, _ in writes}
    assert f"/rooms/{A}/state/m.space.parent/{ROOT}" in paths
    assert f"/rooms/{MGMT}/state/m.space.child/{C}" in paths
    assert f"/rooms/{SUB}/state/m.space.child/{B}" in paths  # order added

    hs.requests.clear()
    await rec.reconcile_tree()
    assert hs.writes() == []  # stable


async def test_move_remove_and_loops(env):
    services, rec, hs, created, db = env
    await rec.reconcile_tree()
    hs.requests.clear()

    await services.space_add("Games", ["General"], OWNER)
    await rec.reconcile_tree()
    writes = hs.writes()
    assert ("PUT", f"/rooms/{ROOT}/state/m.space.child/{A}", {}) in writes
    assert (
        "PUT",
        f"/rooms/{SUB}/state/m.space.child/{A}",
        {"via": ["example.org"], "order": "0002"},
    ) in writes

    with pytest.raises(ServiceError, match="loop"):
        await services.space_add("Games", ["Games"], OWNER)
    await services.space_add("Community", ["Lounge"], OWNER)
    with pytest.raises(ServiceError, match="not a space"):
        await services.space_add("Lounge", ["Chess"], OWNER)

    hs.requests.clear()
    await services.space_remove(["Chess"], OWNER)
    await rec.reconcile_tree()
    assert ("PUT", f"/rooms/{SUB}/state/m.space.child/{B}", {}) in hs.writes()
    await rec.reconcile_tree()
    assert (await rows(db))[B][0] is None  # stays out, not re-imported

    change = await services.space_order("Lounge", 7, OWNER)
    assert "position 2" in change.message  # beyond the end means last

    view = await services.tree()
    assert [(n.name, n.depth) for n in view.nodes] == [
        ("Games", 1),
        ("General", 2),
        ("Lounge", 1),
    ]
    assert [r.name for r in view.detached] == ["Chess"]


async def test_create_room_v11_and_v12(env):
    services, rec, hs, created, db = env
    change = await services.create_room("Book club", "Community", False, OWNER)
    body = created[-1]
    assert body["room_version"] == "11" and body["invite"] == [OWNER]
    assert body["power_level_content_override"] == {
        "users": {BOT: 90, OWNER: 100},
        "events": {"m.room.power_levels": 90},
    }
    assert body["creation_content"] == {}
    async with db.session() as s:
        room = await s.get(Room, "!new1:example.org")
        assert (room.name, room.managed, room.is_space) == ("Book club", True, False)
    assert (await rows(db))["!new1:example.org"][0] == ROOT
    assert "Created the room" in change.message

    services.new_room_version = "12"
    await services.create_room("Arcade", None, True, OWNER)
    body = created[-1]
    assert body["creation_content"] == {"type": "m.space", "additional_creators": [OWNER]}
    assert "users" not in body["power_level_content_override"]


async def test_chat_commands(env):
    services, rec, hs, created, db = env
    await rec.reconcile_tree()
    syntax = BangSyntax()
    client = make_client(hs)
    dispatcher = Dispatcher(
        build_registry(services, syntax),
        syntax,
        services,
        client,
        DirectMessages(client, db, services.cache),
        MessageCleanup(db, client, services),
    )
    async with db.session() as s:
        s.add(Setting(key="command_room_id", value=C))

    async def say(text):
        return await dispatcher.handle(C, OWNER, "$e", syntax.tokenize(text))

    tree_text = await say("!space tree")
    assert tree_text.splitlines()[:4] == [
        "Community (!root:example.org)",
        "  - General  [1]",
        "  ▸ Games (not managed)  [2]",
        "    - Chess  [1]",
    ]
    assert "Created the room" in await say('!room create "Book club" Games')
    assert "Created the space" in await say("!space create Arcade")
    assert "→ Games" in await say("!space add Games Lounge")
    assert "Taken out of the tree" in await say("!space remove Lounge")
    assert "position 1" in await say("!space order Chess 1")
    assert "start at 1" in await say("!space order Chess 0")
    assert "not a space" in await say("!setup management")


# --------------------------------------------------------------------------- positions


async def four_rooms(db, services):
    """Rooms 1-4 in the root space, in that order."""
    ids = [f"!r{i}:example.org" for i in (1, 2, 3, 4)]
    async with db.session() as s:
        s.add_all(Room(room_id=r, name=f"Room {r[2]}") for r in ids)
    await services.space_add("Community", ids, OWNER)
    return ids


async def order(services, parent=ROOT):
    return [(n.name, n.position) for n in (await services.tree()).nodes if n.parent_id == parent]


async def test_moving_a_room_shifts_the_others(env):
    services, rec, hs, created, db = env
    await four_rooms(db, services)
    await services.space_order("Room 4", 2, OWNER)
    assert await order(services) == [("Room 1", 1), ("Room 4", 2), ("Room 2", 3), ("Room 3", 4)]
    await services.space_order("Room 1", 3, OWNER)  # and downwards
    assert await order(services) == [("Room 4", 1), ("Room 2", 2), ("Room 1", 3), ("Room 3", 4)]
    await services.space_order("Room 4", 99, OWNER)
    assert (await order(services))[-1] == ("Room 4", 4)


async def test_leaving_a_space_closes_the_gap(env):
    services, rec, hs, created, db = env
    await four_rooms(db, services)
    await services.space_add("Community", ["Games"], OWNER)
    await services.space_add("Games", ["Room 2"], OWNER)
    await services.space_remove(["Room 3"], OWNER)
    assert await order(services) == [("Room 1", 1), ("Room 4", 2), ("Games", 3)]
    assert await order(services, SUB) == [("Room 2", 1)]
    await services.space_add("Community", ["Room 1"], OWNER)  # already there: stays put
    assert (await order(services))[0] == ("Room 1", 1)


async def test_conflicting_positions_are_renumbered(env):
    services, rec, hs, created, db = env
    async with db.session() as s:
        s.add_all(
            [
                Hierarchy(child_id=A, parent_id=ROOT, position=0),
                Hierarchy(child_id=C, parent_id=ROOT, position=5),
                Hierarchy(child_id=SUB, parent_id=ROOT, position=5),
            ]
        )
    shown = [n for n, _ in await order(services)]
    await rec.reconcile_tree()
    stored = await rows(db)
    assert [stored[r][1] for r in (A, C, SUB)] == [1, 2, 3]
    assert [n for n, _ in await order(services)] == shown  # same order as before


# --------------------------------------------------------------------------- root / management


async def test_existing_links_between_root_and_management_are_removed(env):
    """Links set by older versions, or by a client, and even an imported row."""
    services, rec, hs, created, db = env
    for parent, child in ((MGMT, ROOT), (ROOT, MGMT)):
        rec.cache.rooms[parent].apply(
            {"type": "m.space.child", "state_key": child, "sender": BOT, "content": VIA}
        )
    async with db.session() as s:
        s.add(Hierarchy(child_id=MGMT, parent_id=ROOT, position=0))
    await rec.reconcile_tree()
    assert ("PUT", f"/rooms/{MGMT}/state/m.space.child/{ROOT}", {}) in hs.writes()
    assert ("PUT", f"/rooms/{ROOT}/state/m.space.child/{MGMT}", {}) in hs.writes()
    assert MGMT not in [n.room_id for n in (await services.tree()).nodes]
    assert SUB in rec.cache.rooms[MGMT].children  # subspaces still belong there
    hs.requests.clear()
    await rec.reconcile_tree()
    assert hs.writes() == []


async def test_root_and_management_must_differ(env):
    services, *_ = env
    for kind, room_id in (("root", MGMT), ("management", ROOT)):
        with pytest.raises(ServiceError, match="must be different"):
            await services.setup_room(kind, room_id, OWNER)
    with pytest.raises(ServiceError, match="can't be part"):
        await services.space_add("Community", ["Mgmt"], OWNER)
    with pytest.raises(ServiceError, match="filled automatically"):
        await services.space_add("Mgmt", ["General"], OWNER)


async def test_switching_the_root_space_kicks_nobody(env):
    services, rec, hs, created, db = env
    alice = "@alice:example.org"
    rec.cache.rooms[ROOT].apply(member(alice, "join"))
    registered = []

    async def on_root_set(room_id):
        registered.append(room_id)

    services.on_root_set = on_root_set
    async with db.session() as s:  # only the spaces matter here
        for room_id in (A, B, C):
            (await s.get(Room, room_id)).managed = False
    change = await services.setup_room("root", SUB, OWNER)
    assert "Stopped managing the previous one: Community" in change.message
    await rec.reconcile({"*"})
    assert not any(p.endswith(("/kick", "/ban")) for _, p, _ in hs.writes())
    assert registered == [SUB]  # members already in the space are registered at once
    async with db.session() as s:
        assert not (await s.get(Room, ROOT)).managed
        assert (await s.get(Room, SUB)).managed
