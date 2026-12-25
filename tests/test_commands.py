from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from matrix_bot.cleanup import MessageCleanup
from matrix_bot.commands.builtin import build_registry
from matrix_bot.commands.dispatcher import Dispatcher
from matrix_bot.commands.framework import Arg, BangSyntax, Command, UsageError
from matrix_bot.db.models import AuditLog, Ban, Controller, Role, Room, RoomRole, User, UserRole
from matrix_bot.lifecycle import ensure_default_role
from matrix_bot.matrix.dm import DirectMessages
from matrix_bot.matrix.state import RoomState, StateCache
from matrix_bot.services import ServiceError, Services, parse_duration
from tests.fakes import BOT, OWNER, FakeHomeserver, make_client, member, power_levels

ADMIN = OWNER
ALICE, EVE = "@alice:example.org", "@eve:example.org"
CMD, HELP, ROOT = "!cmd:example.org", "!help:example.org", "!root:example.org"
GENERAL, EVENTS = "!general:example.org", "!events:example.org"
T0 = datetime(2026, 5, 1, 12, tzinfo=UTC)


# --------------------------------------------------------------------------- framework


def test_bang_syntax_tokenizes():
    syntax = BangSyntax()
    assert syntax.tokenize('!role create mods "Moderators of the place"') == [
        "role",
        "create",
        "mods",
        "Moderators of the place",
    ]
    assert syntax.tokenize("hello !role") is None
    assert syntax.tokenize("! role") is None
    assert syntax.tokenize("!") is None
    assert syntax.tokenize('!ban @e:x it"s') == ["ban", "@e:x", 'it"s']  # unbalanced quote


def test_bind_arguments():
    async def h(ctx, a):
        return ""

    c = Command("x", "", h, [Arg("a"), Arg("b", many=True), Arg("c")])
    assert c.bind(["1", "2", "3", "4"]) == {"a": "1", "b": ["2", "3"], "c": "4"}
    with pytest.raises(UsageError):
        c.bind(["1", "4"])  # b needs at least one
    r = Command("y", "", h, [Arg("a"), Arg("rest", optional=True, rest=True)])
    assert r.bind(["1"]) == {"a": "1", "rest": None}
    assert r.bind(["1", "two", "words"]) == {"a": "1", "rest": "two words"}
    with pytest.raises(UsageError):
        Command("z", "", h, [Arg("a")]).bind(["1", "2"])
    assert BangSyntax().render(c) == "!x <a> <b…> <c>"


def test_durations():
    assert parse_duration("30m") == timedelta(minutes=30)
    assert parse_duration("1d12h") == timedelta(hours=36)
    assert parse_duration("2W") == timedelta(weeks=2)
    for bad in ("", "5", "3x", "0m", "1d spam"):
        with pytest.raises(ServiceError):
            parse_duration(bad)


# --------------------------------------------------------------------------- chat flows


class FakeMarker:
    def __init__(self) -> None:
        self.dirty: set[str] = set()
        self.forced: list[tuple[str, list[str] | None]] = []

    def mark_dirty(self, room_ids):
        self.dirty |= {room_ids} if isinstance(room_ids, str) else set(room_ids)

    def force_invite(self, user_id, room_ids=None):
        self.forced.append((user_id, list(room_ids) if room_ids is not None else None))

    @property
    def pending(self):
        return set(self.dirty)


class Clock:
    now = T0

    def __call__(self):
        return self.now


def room(room_id, name, *members, space=False):
    state = RoomState(room_id)
    state.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": OWNER,
            "content": {"type": "m.space"} if space else {},
        }
    )
    state.apply(
        {"type": "m.room.name", "state_key": "", "sender": OWNER, "content": {"name": name}}
    )
    state.apply(power_levels({OWNER: 100, BOT: 90}, events={"m.room.power_levels": 90}))
    for e in (member(OWNER, "join"), member(BOT, "join"), *members):
        state.apply(e)
    return state


class Chat:
    """Drive the dispatcher like a user typing in rooms."""

    def __init__(self, db, hs, marker, clock):
        self.db, self.hs, self.marker, self.clock = db, hs, marker, clock
        self.cache = StateCache()
        for state in (
            room(CMD, "Admins"),
            room(HELP, "Help"),
            room(ROOT, "Community", space=True),
            room(GENERAL, "General"),
            room(EVENTS, "Events and more"),
        ):
            self.cache.rooms[state.room_id] = state
        client = make_client(hs)
        self.services = Services(
            db,
            self.cache,
            marker,
            client,
            bot_id=BOT,
            max_level=89,
            creator=client,
            grace=timedelta(days=7),
            clock=clock,
        )
        syntax = BangSyntax()
        self.dms = DirectMessages(client, db, self.cache)
        self.cleanup = MessageCleanup(db, client, self.services, clock=clock)
        self.dispatcher = Dispatcher(
            build_registry(self.services, syntax),
            syntax,
            self.services,
            client,
            self.dms,
            self.cleanup,
            monotonic=lambda: clock().timestamp(),
        )

    async def say(self, room_id, sender, text):
        tokens = self.dispatcher.syntax.tokenize(text)
        return await self.dispatcher.handle(room_id, sender, "$ev", tokens)


@pytest.fixture
async def chat(db):
    await ensure_default_role(db)
    async with db.session() as s:
        s.add(Controller(user_id=ADMIN))
        for state_id, name in (
            (CMD, "Admins"),
            (HELP, "Help"),
            (ROOT, "Community"),
            (GENERAL, "General"),
            (EVENTS, "Events and more"),
        ):
            s.add(Room(room_id=state_id, name=name, is_space=state_id == ROOT))
    hs = FakeHomeserver()
    c = Chat(db, hs, FakeMarker(), Clock())
    assert "command room" in await c.say(CMD, ADMIN, "!setup command")
    assert "help room" in await c.say(HELP, ADMIN, "!setup help")
    assert "root space" in await c.say(ROOT, ADMIN, "!setup root")
    c.marker.dirty.clear()
    return c


async def test_setup_only_for_admins_and_silent_elsewhere(db):
    await ensure_default_role(db)
    c = Chat(db, FakeHomeserver(), FakeMarker(), Clock())
    assert await c.say(CMD, ALICE, "!setup command") == ""  # not an admin: no reply
    assert await c.say(GENERAL, ADMIN, "!role list") == ""  # no command room yet


async def test_access_rules(chat):
    assert await chat.say(CMD, ALICE, "!role list") == ""  # non-admin in command room
    assert "Unknown command" in await chat.say(HELP, ALICE, "!role list")
    assert await chat.say(GENERAL, ADMIN, "!role list") == ""  # wrong room
    assert "Roles:" in await chat.say(CMD, ADMIN, "!role list")
    assert "Unknown command" in await chat.say(CMD, ADMIN, "!frobnicate")
    assert "Usage: !give <@user> <role…>" in await chat.say(CMD, ADMIN, "!give")


async def test_help_texts(chat):
    admin = await chat.say(CMD, ADMIN, "!help")
    assert "!room grant" in admin and "!setup" in admin and "!reinvite" not in admin
    public = await chat.say(HELP, ALICE, "!help")
    assert "!reinvite" in public and "!room grant" not in public
    assert "!role create <name> [description]" in await chat.say(CMD, ADMIN, "!help role")
    assert "confirm" in await chat.say(CMD, ADMIN, "!help role delete")


async def test_roles_lifecycle(chat):
    assert "Created role 'mods'" in await chat.say(CMD, ADMIN, "!role create mods Moderators")
    assert "already exists" in await chat.say(CMD, ADMIN, "!role create MODS")
    assert "not a valid" in await chat.say(CMD, ADMIN, "!role rename mods 'bad name'")
    assert "Renamed 'mods' to 'moderators'" in await chat.say(
        CMD, ADMIN, "!role rename Mods moderators"
    )
    listing = await chat.say(CMD, ADMIN, "!role list")
    assert "everyone (default)" in listing and "moderators: 0 members" in listing

    reply = await chat.say(CMD, ADMIN, "!role delete moderators")
    assert "To do it, send" in reply
    assert "Deleted role 'moderators'" in await chat.say(
        CMD, ADMIN, "!role delete moderators confirm"
    )
    assert "default role" in await chat.say(CMD, ADMIN, "!role delete everyone confirm")


async def test_change_default_role(chat, db):
    await chat.say(CMD, ADMIN, "!role create members")
    assert "now the default" in await chat.say(CMD, ADMIN, "!role default members")
    async with db.session() as s:
        defaults = (await s.scalars(select(Role.name).where(Role.is_default.is_(True)))).all()
    assert defaults == ["members"]


async def test_grant_give_and_info(chat, db):
    await chat.say(CMD, ADMIN, "!role create mods")
    reply = await chat.say(CMD, ADMIN, "!room grant General 'Events and more' mods 50")
    assert "General (!general:example.org): 'mods' gets access at level 50" in reply
    assert "not managed yet" in reply
    assert chat.marker.dirty == {GENERAL, EVENTS}

    assert "level 50 → 60" in await chat.say(CMD, ADMIN, "!room grant general mods 60")
    assert "between 0 and 89" in await chat.say(CMD, ADMIN, "!room grant general mods 95")
    assert "matches several rooms" in await chat.say(CMD, ADMIN, "!room grant e mods")

    chat.marker.dirty.clear()
    reply = await chat.say(CMD, ADMIN, f"!give {ALICE} mods everyone")
    assert f"Gave {ALICE}: mods, everyone." in reply
    assert chat.marker.dirty == {GENERAL, EVENTS, ROOT}
    assert "Already had: mods" in await chat.say(CMD, ADMIN, f"!give {ALICE} mods")
    assert "not a Matrix user ID" in await chat.say(CMD, ADMIN, "!give alice mods")
    assert "no role called 'nope'" in await chat.say(CMD, ADMIN, f"!give {ALICE} nope")

    await chat.say(CMD, ADMIN, "!room manage general")
    info = await chat.say(CMD, ADMIN, f"!user info {ALICE}")
    assert "Roles: everyone, mods" in info
    assert "General (!general:example.org): level 60 (currently 0), not in room" in info

    room = await chat.say(CMD, ADMIN, "!room info General")
    assert "Managed room" in room and "- mods: level 60" in room

    assert "Took from" in await chat.say(CMD, ADMIN, f"!take {ALICE} mods")
    assert "no longer has access" in await chat.say(CMD, ADMIN, "!room revoke general mods")
    async with db.session() as s:
        assert (
            await s.scalars(select(AuditLog.action).where(AuditLog.actor == ADMIN))
        ).all().count("room.grant") == 2


async def test_rooms_by_alias(chat, hs=None):
    import httpx

    chat.hs.on(
        "GET",
        r"/directory/room/#general:example.org",
        lambda r, b: httpx.Response(200, json={"room_id": GENERAL}),
    )
    reply = await chat.say(CMD, ADMIN, "!room info #general:example.org")
    assert reply.startswith("General (!general:example.org)")
    assert "Can't resolve" in await chat.say(CMD, ADMIN, "!room info #nope:example.org")


async def test_bans(chat, db):
    chat.clock.now = datetime.now(UTC)
    reply = await chat.say(CMD, ADMIN, f"!ban {EVE} 7d spamming links")
    assert "for 7d" in reply and "all managed rooms" in reply
    async with db.session() as s:
        ban = await s.get(Ban, EVE)
    assert (ban.reason, ban.banned_by) == ("spamming links", ADMIN)
    assert ban.expires_at - chat.clock.now == timedelta(days=7)

    assert "permanently" in await chat.say(CMD, ADMIN, f"!ban {EVE} no more chances")
    listing = await chat.say(CMD, ADMIN, "!bans")
    assert f"{EVE} (permanent, by {ADMIN}): no more chances" in listing
    assert "is an admin" in await chat.say(CMD, ADMIN, f"!ban {ADMIN}")
    assert "Unbanned" in await chat.say(CMD, ADMIN, f"!unban {EVE}")
    assert "not on the ban list" in await chat.say(CMD, ADMIN, f"!unban {EVE}")
    assert "Nobody is banned" in await chat.say(CMD, ADMIN, "!bans")


async def test_ban_message(chat, db):
    sent = []
    chat.services.notify = lambda user, text: sent.append((user, text))
    chat.clock.now = datetime(2026, 12, 25, 13, 30, tzinfo=UTC)
    await chat.say(CMD, ADMIN, f"!ban {EVE} 7d spam")
    assert sent == []  # never registered: a stranger gets no message
    chat.cache.rooms[ROOT].apply(member(EVE, "join"))  # joined, but not registered yet
    await chat.say(CMD, ADMIN, f"!ban {EVE} 7d spam")
    assert sent.pop()[0] == EVE
    async with db.session() as s:
        s.add(User(user_id=EVE))
    await chat.say(CMD, ADMIN, f"!ban {EVE} 7d spamming links")
    assert sent.pop() == (
        EVE,
        "You have been banned from Community.\nReason: spamming links\nDuration: 7 days\n"
        "Until: 1 January 2027, 14:30 (Europe/Berlin)\n"
        "You'll be invited back automatically when the ban ends.",
    )
    await chat.services.set_timezone("America/New_York", ADMIN)
    await chat.say(CMD, ADMIN, f"!ban {EVE} 1d12h")
    text = sent.pop()[1]
    assert "Reason: none given" in text and "Duration: 1 day 12 hours" in text
    assert "Until: 26 December 2026, 20:30 (America/New_York)" in text
    await chat.say(CMD, ADMIN, f"!ban {EVE}")
    text = sent.pop()[1]
    assert "Duration: permanent" in text and "Until" not in text and "invited back" not in text
    await chat.say(CMD, ADMIN, f"!unban {EVE}")
    assert sent == []


async def test_help_room_commands(chat, db):
    assert "not registered" in await chat.say(HELP, ALICE, "!myroles")
    async with db.session() as s:
        s.add(User(user_id=ALICE))
        default = (await s.scalars(select(Role))).one()
        await s.flush()
        s.add(UserRole(user_id=ALICE, role_id=default.id))
        s.add(RoomRole(room_id=GENERAL, role_id=default.id, power_level=0))
        (await s.get(Room, GENERAL)).managed = True
    assert "Your roles: everyone" in await chat.say(HELP, ALICE, "!myroles")

    chat.cache.rooms[ROOT].apply(member(ALICE, "join"))
    chat.cache.rooms[GENERAL].apply(member(ALICE, "invite", sender=BOT))
    chat.cache.rooms[GENERAL].apply(member(ALICE, "leave"))  # rejected
    assert "invited to 1 room" in await chat.say(HELP, ALICE, "!reinvite")
    assert chat.marker.forced == [(ALICE, [GENERAL])]
    assert "again in 10m" in await chat.say(HELP, ALICE, "!reinvite")
    chat.clock.now = T0 + timedelta(minutes=11)
    assert "invited to 1 room" in await chat.say(HELP, ALICE, "!reinvite")


async def test_status_reports_problems(chat):
    chat.cache.rooms[GENERAL].apply(
        power_levels({OWNER: 100, BOT: 90}, events={"m.room.power_levels": 100})
    )
    await chat.say(CMD, ADMIN, "!room manage general")
    reply = await chat.say(CMD, ADMIN, "!status")
    assert "Root space: Community (!root:example.org)" in reply
    assert "can't change power levels" in reply
    assert "Rooms: 2 managed, 3 not managed" in reply


async def test_errors_are_contained(chat, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(chat.services, "list_roles", boom)
    assert "Something went wrong" in await chat.say(CMD, ADMIN, "!role list")


async def test_dispatcher_event_filtering(chat):
    sent = []

    async def fake_notice(room_id, text, reply_to=None):
        sent.append((room_id, text, reply_to))

    chat.dispatcher.client.send_notice = fake_notice  # type: ignore[method-assign]

    def msg(body, sender=ADMIN, **extra):
        return {
            "type": "m.room.message",
            "sender": sender,
            "event_id": "$1",
            "content": {"msgtype": "m.text", "body": body, **extra},
        }

    await chat.dispatcher.on_event(CMD, msg("!role list"), True)  # initial sync: ignored
    await chat.dispatcher.on_event(CMD, msg("!role list", sender=BOT), False)
    await chat.dispatcher.on_event(
        CMD, msg("* !role list", **{"m.relates_to": {"rel_type": "m.replace"}}), False
    )
    assert sent == []
    await chat.dispatcher.on_event(CMD, msg("> <@x> quoted\n\n!role list"), False)
    assert len(sent) == 1 and sent[0][2] == "$1" and "Roles:" in sent[0][1]
