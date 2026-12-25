from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from matrix_bot.db.models import Ban, Controller, Role, Room, RoomRole, Template, User, UserRole
from matrix_bot.lifecycle import ensure_default_role
from matrix_bot.matrix.state import StateCache
from matrix_bot.services import Services
from matrix_bot.web.app import WebDeps, create_app
from matrix_bot.web.auth import Auth
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client
from tests.test_commands import FakeMarker

ADMIN, ALICE = OWNER, "@alice:example.org"
GENERAL = "!general:example.org"
BASE = "https://bot.example.org"


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now


class Inbox:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    async def send(self, user_id: str, text: str) -> None:
        self.messages.append((user_id, text))

    def link(self) -> str:
        return re.search(r"https://\S+", self.messages[-1][1]).group(0)


@pytest.fixture
async def web(db):
    await ensure_default_role(db)
    async with db.session() as s:
        s.add(Controller(user_id=ADMIN))
        s.add(Room(room_id=GENERAL, name="General", managed=True))
    clock, inbox, marker = Clock(), Inbox(), FakeMarker()
    services = Services(
        db,
        StateCache(),
        marker,
        make_client(FakeHomeserver()),
        bot_id=BOT,
        max_level=89,
        grace=timedelta(days=7),
        clock=clock,
    )
    auth = Auth(db, inbox, base_url=BASE, session_days=30, link_minutes=15, clock=clock)
    app = create_app(WebDeps(db=db, services=services, auth=auth, cookie_secure=True))
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE)
    client.cache = services.cache
    yield client, inbox, clock, marker, db
    await client.aclose()


async def login(client, inbox, user=ADMIN) -> str:
    await client.post("/login", data={"user_id": user})
    path = inbox.link().removeprefix(BASE)
    r = await client.post(path)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return r.headers["set-cookie"]


async def csrf(client, path="/") -> str:
    r = await client.get(path)
    return re.search(r'name="csrf" value="([0-9a-f]+)"', r.text).group(1)


# --------------------------------------------------------------------------- login


async def test_pages_need_login(web):
    client, *_ = web
    for path in ("/", "/roles", "/grid", "/users/" + ALICE, "/audit"):
        r = await client.get(path)
        assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert (await client.get("/healthz")).json()["status"] == "ok"


async def test_login_link_only_for_admins_and_same_answer(web):
    client, inbox, *_ = web
    r1 = await client.post("/login", data={"user_id": ALICE})
    r2 = await client.post("/login", data={"user_id": ADMIN})
    assert r1.headers["location"] == r2.headers["location"] == "/login?sent=1"
    assert [u for u, _ in inbox.messages] == [ADMIN]
    assert "valid for 15 minutes" in inbox.messages[0][1]
    await client.post("/login", data={"user_id": ADMIN})  # cooldown: no second DM
    assert len(inbox.messages) == 1


async def test_link_preview_does_not_use_up_the_link(web):
    client, inbox, *_ = web
    await client.post("/login", data={"user_id": ADMIN})
    path = inbox.link().removeprefix(BASE)
    for _ in range(3):  # e.g. URL previews
        r = await client.get(path)
        assert "Log in as" in r.text and ADMIN in r.text
    cookie = (await client.post(path)).headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower()
    assert f"Max-Age={30 * 86400}" in cookie
    assert "expired or was already used" in (await client.get(path)).text
    r = await client.post(path)  # second use
    assert r.headers["location"] == path and "set-cookie" not in r.headers


async def test_expired_link(web):
    client, inbox, clock, *_ = web
    await client.post("/login", data={"user_id": ADMIN})
    clock.now += timedelta(minutes=16)
    r = await client.post(inbox.link().removeprefix(BASE))
    assert "set-cookie" not in r.headers


async def test_session_lasts_30_days(web):
    client, inbox, clock, *_ = web
    await login(client, inbox)
    clock.now += timedelta(days=29)
    assert (await client.get("/")).status_code == 200
    clock.now += timedelta(days=2)
    assert (await client.get("/")).status_code == 303


async def test_removed_admin_is_logged_out(web):
    client, inbox, clock, marker, db = web
    await login(client, inbox)
    async with db.session() as s:
        await s.delete(await s.get(Controller, ADMIN))
    assert (await client.get("/")).status_code == 303


async def test_forms_need_csrf_token(web):
    client, inbox, *_ = web
    await login(client, inbox)
    r = await client.post("/roles", data={"name": "mods"})
    assert r.status_code == 400
    r = await client.post("/roles", data={"name": "mods", "csrf": "0" * 64})
    assert r.status_code == 400


async def test_logout(web):
    client, inbox, *_ = web
    await login(client, inbox)
    token = await csrf(client)
    r = await client.post("/logout", data={"csrf": token})
    assert r.headers["location"] == "/login"
    assert (await client.get("/")).status_code == 303


# --------------------------------------------------------------------------- pages


async def test_every_page_renders(web):
    client, inbox, clock, marker, db = web
    async with db.session() as s:
        s.add(User(user_id=ALICE, display_name="Alice <b>"))
        s.add(Template(name="announce", power_levels={"events_default": 50}))
        s.add(
            Ban(
                user_id="@eve:example.org",
                reason="spam",
                banned_by=ADMIN,
                expires_at=clock.now + timedelta(days=1),
            )
        )
    await login(client, inbox)
    for path in (
        "/",
        "/grid",
        "/roles",
        "/roles/everyone",
        "/users",
        f"/users/{ALICE}",
        "/users?q=ali",
        "/rooms",
        f"/rooms/{GENERAL}",
        "/bans",
        "/admins",
        "/templates",
        "/templates/new",
        "/templates/1",
        "/settings",
        "/audit",
    ):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert "Alice <b>" not in r.text  # escaped wherever shown
    assert "Alice &lt;b&gt;" in (await client.get("/users")).text


async def test_role_forms(web):
    client, inbox, clock, marker, db = web
    await login(client, inbox)
    token = await csrf(client, "/roles")
    r = await client.post("/roles", data={"csrf": token, "name": "mods", "description": "Mods"})
    assert "Created+role" in r.headers["location"]
    r = await client.post(
        "/roles/mods", data={"csrf": token, "action": "add_member", "user_id": ALICE}
    )
    assert "Gave" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post(
        "/roles/mods", data={"csrf": token, "action": "rename", "new_name": "moderators"}
    )
    assert r.headers["location"].startswith("/roles/moderators?msg=")
    r = await client.post(
        "/roles/moderators", data={"csrf": token, "action": "delete", "confirm": "wrong"}
    )
    assert "error=" in r.headers["location"]
    r = await client.post(
        "/roles/moderators", data={"csrf": token, "action": "delete", "confirm": "moderators"}
    )
    assert r.headers["location"].startswith("/roles?msg=Deleted")


async def test_grid_saves_in_one_batch(web):
    client, inbox, clock, marker, db = web
    async with db.session() as s:
        s.add(Room(room_id="!b:example.org", name="B", managed=True))
        s.add(Role(name="mods"))
    await login(client, inbox)
    page = await client.get("/grid")
    token = re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)
    names = re.findall(r'name="(g\|[^"]+)"', page.text)
    assert len(names) == 4  # 2 rooms × 2 roles
    async with db.session() as s:
        everyone, mods = (await s.scalars(select(Role).order_by(Role.name))).all()
    data = {n: "" for n in names}
    data[f"g|{GENERAL}|{everyone.id}"] = "0"
    data[f"g|!b:example.org|{mods.id}"] = "50"
    r = await client.post("/grid", data={"csrf": token, **data})
    assert "2 added" in httpx.URL(r.headers["location"]).params["msg"]
    assert marker.dirty == {GENERAL, "!b:example.org"}

    data[f"g|!b:example.org|{mods.id}"] = ""
    data[f"g|{GENERAL}|{everyone.id}"] = "10"
    r = await client.post("/grid", data={"csrf": token, **data})
    assert "0 added, 1 changed, 1 removed" in httpx.URL(r.headers["location"]).params["msg"]
    async with db.session() as s:
        grants = {
            (g.room_id, g.role_id): g.power_level for g in (await s.scalars(select(RoomRole))).all()
        }
    assert grants == {(GENERAL, everyone.id): 10}

    data[f"g|{GENERAL}|{everyone.id}"] = "95"
    r = await client.post("/grid", data={"csrf": token, **data})
    assert "between 0 and 89" in httpx.URL(r.headers["location"]).params["error"]


async def test_user_roles_checkboxes(web):
    client, inbox, clock, marker, db = web
    async with db.session() as s:
        s.add(Role(name="mods"))
    await login(client, inbox)
    token = await csrf(client, f"/users/{ALICE}")
    await client.post(f"/users/{ALICE}", data={"csrf": token, "roles": ["mods", "everyone"]})
    async with db.session() as s:
        assert sorted(r.name for r in (await s.get(User, ALICE)).roles) == ["everyone", "mods"]
    await client.post(f"/users/{ALICE}", data={"csrf": token, "roles": "mods"})
    async with db.session() as s:
        links = (await s.scalars(select(UserRole).where(UserRole.user_id == ALICE))).all()
    assert len(links) == 1


async def test_bans_admins_templates_settings(web):
    client, inbox, clock, marker, db = web
    await login(client, inbox)
    token = await csrf(client)

    r = await client.post(
        "/bans",
        data={"csrf": token, "user_id": "@eve:example.org", "duration": "2d", "reason": "spam"},
    )
    assert "for 2d" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post(
        "/bans", data={"csrf": token, "user_id": "@x:example.org", "duration": "soon"}
    )
    assert "not a duration" in httpx.URL(r.headers["location"]).params["error"]
    r = await client.post(
        "/bans", data={"csrf": token, "action": "unban", "user_id": "@eve:example.org"}
    )
    assert "Unbanned" in httpx.URL(r.headers["location"]).params["msg"]

    r = await client.post("/admins", data={"csrf": token, "user_id": ALICE})
    assert "now an admin" in r.headers["location"].replace("+", " ")
    r = await client.post("/admins", data={"csrf": token, "action": "remove", "user_id": ALICE})
    assert "no longer an admin" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post("/admins", data={"csrf": token, "action": "remove", "user_id": ADMIN})
    assert "last admin" in httpx.URL(r.headers["location"]).params["error"]

    r = await client.post(
        "/templates", data={"csrf": token, "name": "bad", "body": '{"users": {}}'}
    )
    assert r.status_code == 200 and "can&#39;t contain" in r.text and "{&#34;users&#34;" in r.text
    r = await client.post(
        "/templates", data={"csrf": token, "name": "announce", "body": '{"events_default": 50}'}
    )
    assert "Saved template" in httpx.URL(r.headers["location"]).params["msg"]

    r = await client.post("/settings", data={"csrf": token, "kind": "root", "room_id": GENERAL})
    assert "root space" in httpx.URL(r.headers["location"]).params["msg"]
    audit = await client.get("/audit?action=ban")
    assert "@eve:example.org" in audit.text and "controller.add" not in audit.text


async def test_tree_page(web):
    client, inbox, clock, marker, db = web
    from matrix_bot.db.models import Setting

    async with db.session() as s:
        s.add(Room(room_id="!root:example.org", name="Community", is_space=True, managed=True))
        s.add(Setting(key="root_space_id", value="!root:example.org"))
    await login(client, inbox)
    page = await client.get("/tree")
    assert page.status_code == 200 and "Community" in page.text and "General" in page.text
    token = await csrf(client, "/tree")
    r = await client.post(
        "/tree",
        data={
            "csrf": token,
            "action": "move",
            "room_id": GENERAL,
            "parent_id": "!root:example.org",
        },
    )
    assert "General" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post(
        "/tree", data={"csrf": token, "action": "order", "room_id": GENERAL, "position": "x"}
    )
    assert "must be a number" in httpx.URL(r.headers["location"]).params["error"]

    # A room opened from the Spaces page leads back there, also after saving something.
    from_tree = f"/rooms/{GENERAL}?from=tree"
    assert "from=tree" in (await client.get("/tree")).text
    assert "← Spaces" in (await client.get(from_tree)).text
    assert "← Rooms" in (await client.get(f"/rooms/{GENERAL}")).text
    r = await client.post(from_tree, data={"csrf": token, "action": "sync"})
    assert httpx.URL(r.headers["location"]).params["from"] == "tree"
    assert "← Spaces" in (await client.get(r.headers["location"])).text
    r = await client.post(
        "/tree", data={"csrf": token, "action": "move", "room_id": GENERAL, "parent_id": ""}
    )
    assert "Taken out" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post(
        "/tree",
        data={"csrf": token, "action": "create", "name": "New", "kind": "room", "parent_id": ""},
    )
    assert "error" in httpx.URL(r.headers["location"]).params  # no creator in this test


async def test_help_room_delete_setting(web):
    client, inbox, clock, marker, db = web
    await login(client, inbox)
    page = (await client.get("/settings")).text
    assert "Delete commands after" in page and 'value="1h"' in page
    token = await csrf(client, "/settings")
    data = {"csrf": token, "kind": "help_delete_after"}
    r = await client.post("/settings", data={**data, "value": "30m"})
    assert "after 30m" in httpx.URL(r.headers["location"]).params["msg"]
    assert 'value="30m"' in (await client.get("/settings")).text
    r = await client.post("/settings", data={**data, "value": "0"})
    assert "no longer deleted" in httpx.URL(r.headers["location"]).params["msg"]
    r = await client.post("/settings", data={**data, "value": "abc"})
    assert "not a duration" in httpx.URL(r.headers["location"]).params["error"]

    data["kind"] = "timezone"
    assert 'value="Europe/Berlin"' in (await client.get("/settings")).text
    r = await client.post("/settings", data={**data, "value": "Europe/Vienna"})
    assert "Europe/Vienna" in httpx.URL(r.headers["location"]).params["msg"]
    for bad in ("Mars/Base", "../etc/passwd", ""):
        r = await client.post("/settings", data={**data, "value": bad})
        assert "not a time zone" in httpx.URL(r.headers["location"]).params["error"]


async def test_removing_a_room_the_bot_is_no_longer_in(web):
    client, inbox, clock, marker, db = web
    await login(client, inbox)
    token = await csrf(client, "/rooms")
    assert "no longer in" not in (await client.get("/rooms")).text
    r = await client.post(f"/rooms/{GENERAL}", data={"csrf": token, "action": "forget"})
    assert "still in" in httpx.URL(r.headers["location"]).params["error"]
    client.cache.complete = True  # the bot is in no room at all
    assert "The bot is no longer in (1)" in (await client.get("/rooms")).text
    assert "Remove room" in (await client.get(f"/rooms/{GENERAL}")).text
    r = await client.post(f"/rooms/{GENERAL}", data={"csrf": token, "action": "forget"})
    assert r.headers["location"].startswith("/rooms?msg=Removed")
    assert "General" not in (await client.get("/rooms")).text
