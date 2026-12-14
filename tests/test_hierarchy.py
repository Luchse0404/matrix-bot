from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from matrix_bot.commands.builtin import build_registry
from matrix_bot.commands.dispatcher import Dispatcher
from matrix_bot.commands.framework import BangSyntax
from matrix_bot.db.models import Controller, Hierarchy, Room, Setting
from matrix_bot.lifecycle import ensure_default_role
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
    assert {op[2] for op in ops if op[0] == MGMT} == {A, ROOT}
    assert all(op[3] for op in ops if op[0] == MGMT)  # never removes


def test_imports_known_children_without_rows():
    cache = {
        ROOT: space(ROOT, (A, "0003"), (UNKNOWN, None), (C, None), (SUB, "x")),
        SUB: space(SUB, (B, None)),
    }
    t = tree({C: None})
    imports = find_imports(t, cache.get, BOT)
    assert (A, ROOT, 3) in imports  # position from "order"
    assert (SUB, ROOT, 2) in imports  # unusable order: index among the children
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
    assert await rows(db) == {A: (ROOT, 0), SUB: (ROOT, 1), B: (SUB, 0)}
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
        {"via": ["example.org"], "order": "0001"},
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
    assert (await rows(db))[B] == (None, 0)  # stays out, not re-imported

    await services.space_order("Lounge", 7, OWNER)
    hs.requests.clear()
    await rec.reconcile_tree()
    assert (
        "PUT",
        f"/rooms/{ROOT}/state/m.space.child/{C}",
        {"via": ["example.org"], "order": "0007"},
    ) in hs.writes()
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
    dispatcher = Dispatcher(build_registry(services, syntax), syntax, services, make_client(hs))
    async with db.session() as s:
        s.add(Setting(key="command_room_id", value=C))

    async def say(text):
        return await dispatcher.handle(C, OWNER, "$e", syntax.tokenize(text))

    tree_text = await say("!space tree")
    assert tree_text.splitlines()[:4] == [
        "Community (!root:example.org)",
        "  - General  [0]",
        "  ▸ Games (not managed)  [1]",
        "    - Chess  [0]",
    ]
    assert "Created the room" in await say('!room create "Book club" Games')
    assert "Created the space" in await say("!space create Arcade")
    assert "→ Games" in await say("!space add Games Lounge")
    assert "Taken out of the tree" in await say("!space remove Lounge")
    assert "position 3" in await say("!space order Chess 3")
    assert "management space" in await say("!setup management")
