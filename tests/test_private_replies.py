"""Help room: private replies, check mark, delayed deletion, flood protection, logging."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from matrix_bot.db.models import AuditLog, DirectRoom, PendingDeletion, Room, Setting
from matrix_bot.matrix.client import MatrixConnectionError, MatrixError
from matrix_bot.matrix.state import RoomState
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.services import ServiceError
from tests.fakes import BOT, member
from tests.test_commands import ADMIN, ALICE, CMD, GENERAL, HELP, T0, chat  # noqa: F401

DM = "!dm1:example.org"


def dm_state(room_id=DM, *events, user_level=None, events_default=100):
    state = RoomState(room_id)
    state.apply({"type": "m.room.create", "state_key": "", "sender": BOT, "content": {}})
    state.apply(
        {"type": "m.room.name", "state_key": "", "sender": BOT, "content": {"name": "Role bot"}}
    )
    users = {BOT: 100} | ({ALICE: user_level} if user_level is not None else {})
    state.apply(
        {
            "type": "m.room.power_levels",
            "state_key": "",
            "sender": BOT,
            "content": {"users": users, "events_default": events_default},
        }
    )
    for e in (member(BOT, "join"), member(ALICE, "invite", sender=BOT), *events):
        state.apply(e)
    return state


@pytest.fixture
def bot(chat):  # noqa: F811
    chat.clock.now = T0
    chat.cache.complete = True
    created = []

    def create(request, body):
        created.append(body)
        room_id = f"!dm{len(created)}:example.org"
        chat.cache.rooms[room_id] = dm_state(room_id)
        return httpx.Response(200, json={"room_id": room_id})

    chat.hs.on("POST", r"/createRoom", create)
    chat.created = created
    chat.hs.requests.clear()
    return chat


def serve_state(bot, room_id, *events, user_level=None, events_default=100):
    """What the server answers for GET /state."""
    users = {BOT: 100} | ({ALICE: user_level} if user_level is not None else {})
    full = [
        {"type": "m.room.create", "state_key": "", "sender": BOT, "content": {}},
        {"type": "m.room.name", "state_key": "", "sender": BOT, "content": {"name": "Role bot"}},
        {
            "type": "m.room.power_levels",
            "state_key": "",
            "sender": BOT,
            "content": {"users": users, "events_default": events_default},
        },
        member(BOT, "join"),
        member(ALICE, "invite", sender=BOT),
        *events,
    ]
    bot.hs.on("GET", rf"/rooms/{room_id}/state", lambda r, b: httpx.Response(200, json=full))


async def post(bot, body, *, room=HELP, sender=ALICE, event_id="$cmd"):
    await bot.dispatcher.on_event(
        room,
        {
            "type": "m.room.message",
            "sender": sender,
            "event_id": event_id,
            "content": {"msgtype": "m.text", "body": body},
        },
        False,
    )


def sent_to(bot, room):
    return [
        b["body"]
        for _, p, b in bot.hs.writes()
        if p.startswith(f"/rooms/{room}/send/m.room.message")
    ]


def redacted(bot):
    return [p.split("/")[4] for _, p, _ in bot.hs.writes() if "/redact/" in p]


async def test_reply_is_private_and_command_gets_a_check_mark(bot):
    await post(bot, "!myroles")
    assert "not registered" in sent_to(bot, DM)[0]
    assert sent_to(bot, HELP) == []  # nothing personal in the help room
    reactions = [b for _, p, b in bot.hs.writes() if f"{HELP}/send/m.reaction" in p]
    assert reactions == [
        {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$cmd", "key": "✅"}}
    ]


async def test_user_cannot_write_in_the_new_room(bot):
    await post(bot, "!help")
    body = bot.created[0]
    assert body["preset"] == "private_chat" and body["invite"] == [ALICE]
    levels = body["power_level_content_override"]
    assert levels["events_default"] == levels["state_default"] == levels["invite"] == 100
    assert levels["users_default"] == 0 and "users" not in levels


async def test_room_is_reused_also_after_the_user_left(bot):
    await post(bot, "!help")
    await post(bot, "!help")
    bot.cache.rooms[DM].apply(member(ALICE, "leave"))
    await post(bot, "!help")
    assert len(bot.created) == 1 and len(sent_to(bot, DM)) == 3
    assert ("POST", f"/rooms/{DM}/invite", {"user_id": ALICE}) in bot.hs.writes()


async def test_old_writable_room_is_replaced(bot, db):
    old = "!old:example.org"
    async with db.session() as s:
        s.add(DirectRoom(user_id=ALICE, room_id=old))
    bot.cache.rooms[old] = dm_state(old, member(ALICE, "join"), user_level=100, events_default=0)
    serve_state(bot, old, member(ALICE, "join"), user_level=100, events_default=0)
    await post(bot, "!help")
    assert len(bot.created) == 1 and sent_to(bot, old) == []
    assert ("POST", f"/rooms/{old}/leave", {}) in bot.hs.writes()
    async with db.session() as s:
        assert (await s.get(DirectRoom, ALICE)).room_id == DM


async def test_no_commands_in_direct_messages_not_even_for_admins(bot, db):
    async with db.session() as s:
        s.add(DirectRoom(user_id=ADMIN, room_id=DM))
    for text in ("!help", "!setup command", "!role list"):
        await post(bot, text, room=DM, sender=ADMIN)
    assert bot.hs.writes() == []
    assert await bot.services.get_setting("command_room_id") == CMD


async def test_commands_are_deleted_after_the_configured_time(bot, db):
    await post(bot, "!help", event_id="$a")
    await post(bot, "hello everyone", event_id="$chat")  # ordinary messages stay
    await post(bot, "!role list", room=CMD, sender=ADMIN, event_id="$admin")
    bot.clock.now = T0 + timedelta(minutes=59)
    assert await bot.cleanup.run_once() == 0
    bot.clock.now = T0 + timedelta(minutes=61)
    assert await bot.cleanup.run_once() == 1
    assert redacted(bot) == ["$a"]
    assert await bot.cleanup.run_once() == 0

    await bot.services.set_help_delete_after("5 m", ADMIN)
    await post(bot, "!help", event_id="$b")
    bot.clock.now += timedelta(minutes=6)
    await bot.cleanup.run_once()
    assert redacted(bot) == ["$a", "$b"]


async def test_zero_never_deletes(bot, db):
    await post(bot, "!help", event_id="$a")
    await bot.services.set_help_delete_after("0", ADMIN)
    await post(bot, "!help", event_id="$b")
    bot.clock.now = T0 + timedelta(days=30)
    assert await bot.cleanup.run_once() == 0
    await bot.services.set_help_delete_after("1h", ADMIN)
    assert await bot.cleanup.run_once() == 0  # older messages stay
    assert redacted(bot) == []


@pytest.mark.parametrize("bad", ["", "soon", "30s", "-1"])
async def test_invalid_delay_is_refused(bot, bad):
    with pytest.raises(ServiceError):
        await bot.services.set_help_delete_after(bad, ADMIN)
    assert await bot.services.help_delete_after() == timedelta(hours=1)


async def test_failed_deletions(bot, db):
    await post(bot, "!help", event_id="$a")
    bot.clock.now = T0 + timedelta(hours=2)
    answers = [
        httpx.Response(429, json={"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 60_000}),
        httpx.Response(403, json={"errcode": "M_FORBIDDEN"}),
    ]
    bot.hs.on("PUT", r"/redact/.+", lambda r, b: answers.pop(0))
    await bot.cleanup.run_once()  # rate limited: kept for later
    async with db.session() as s:
        assert len((await s.scalars(select(PendingDeletion))).all()) == 1
    await bot.cleanup.run_once()  # not allowed: given up, no endless retries
    async with db.session() as s:
        assert (await s.scalars(select(PendingDeletion))).all() == []


async def test_flooding_is_ignored_but_admins_are_not_limited(bot):
    for i in range(20):
        await post(bot, "!help", event_id=f"$a{i}")
    assert len(sent_to(bot, DM)) == 5
    for _ in range(8):
        await post(bot, "!bans", room=CMD, sender=ADMIN)
    assert len(sent_to(bot, CMD)) == 8
    bot.clock.now = T0 + timedelta(seconds=61)
    await post(bot, "!help")
    assert len(sent_to(bot, DM)) == 6


async def test_undeliverable_reply_leaks_nothing(bot):
    bot.hs.on(
        "POST", r"/createRoom", lambda r, b: httpx.Response(403, json={"errcode": "M_FORBIDDEN"})
    )
    await post(bot, "!myroles")
    assert sent_to(bot, HELP) == [
        "I couldn't send you a direct message. Please try again in a few minutes."
    ]
    assert not any("m.reaction" in p for _, p, _ in bot.hs.writes())


async def test_every_command_is_logged(bot, db):
    await post(bot, "!help")
    await post(bot, "!nonsense")
    await post(bot, "!reinvite")
    await post(bot, "!bans", room=CMD)  # alice isn't an admin
    await post(bot, "!role delete", room=CMD, sender=ADMIN)
    await post(bot, "!whatever", room=GENERAL)  # not a bot room: not logged
    async with db.session() as s:
        rows = (
            await s.scalars(
                select(AuditLog).where(AuditLog.action == "command").order_by(AuditLog.id)
            )
        ).all()
    log = [
        (r.actor, r.details["text"], r.details["result"].split(":")[0])
        for r in rows
        if not r.details["text"].startswith("setup")
    ]
    assert log == [
        (ALICE, "help", "ok"),
        (ALICE, "nonsense", "unknown command"),
        (ALICE, "reinvite", "refused"),
        (ALICE, "bans", "not an admin"),
        (ADMIN, "role delete", "wrong usage"),
    ]


async def test_status_warns_if_the_bot_cannot_delete(bot, db):
    bot.cache.rooms[HELP].power_levels["redact"] = 95
    status = await bot.services.status()
    assert any("can't delete commands" in p for ps in status.problems.values() for p in ps)
    async with db.session() as s:
        await s.merge(Setting(key="help_delete_after", value="0"))
    assert not (await bot.services.status()).problems


async def test_background_message_may_fail(bot):
    bot.dms.send_soon(ALICE, "first")
    await asyncio.gather(*bot.dms._tasks)
    assert sent_to(bot, DM) == ["first"]
    bot.hs.on(
        "PUT",
        r"/send/m.room.message/.+",
        lambda r, b: httpx.Response(403, json={"errcode": "M_FORBIDDEN"}),
    )
    bot.dms.send_soon(ALICE, "second")
    await asyncio.gather(*bot.dms._tasks)  # logged, not raised


# ------------------------------------------------------------------- never a second chat


async def test_homeserver_error_does_not_create_a_second_room(bot, db):
    await post(bot, "!help")
    bot.cache.forget(DM)  # right after a restart
    bot.hs.on("GET", r"/rooms/.+/state", lambda r, b: httpx.Response(502, text="oops"))
    with pytest.raises(MatrixError):
        await bot.dms.send(ALICE, "hi")
    assert len(bot.created) == 1
    serve_state(bot, DM)
    await bot.dms.send(ALICE, "hi")
    assert len(bot.created) == 1 and sent_to(bot, DM)[-1] == "hi"


async def test_incomplete_memory_is_checked_with_the_server(bot, db):
    await post(bot, "!help")
    bot.cache.rooms[DM] = RoomState(DM)
    bot.cache.rooms[DM].apply(member(ALICE, "join"))
    serve_state(bot, DM)
    await bot.dms.send(ALICE, "hi")
    assert len(bot.created) == 1


async def forget_database(db):
    async with db.session() as s:
        await s.delete(await s.get(DirectRoom, ALICE))


async def test_existing_room_is_found_after_losing_the_database(bot, db):
    await post(bot, "!help")
    other = "!unused:example.org"
    bot.cache.rooms[other] = dm_state(other)  # an older one, only invited
    bot.cache.rooms[DM].apply(member(ALICE, "join"))
    await forget_database(db)
    async with db.session() as s:
        s.add(Room(room_id=DM, name="Role bot"))  # registered by an older version
    await bot.dms.send(ALICE, "hi")
    assert len(bot.created) == 1 and sent_to(bot, DM)[-1] == "hi"
    async with db.session() as s:
        assert (await s.get(DirectRoom, ALICE)).room_id == DM
        assert await s.get(Room, DM) is None


async def test_only_the_bots_own_read_only_chats_count(bot, db):
    def variant(room_id, *events, **kw):
        bot.cache.rooms[room_id] = dm_state(room_id, member(ALICE, "join"), *events, **kw)

    def state(etype, content, sender=BOT):
        return {"type": etype, "state_key": "", "sender": sender, "content": content}

    variant("!writable:x.org", events_default=0)
    variant("!third:x.org", member(ADMIN, "join"))
    variant("!renamed:x.org", state("m.room.name", {"name": "Something else"}))
    variant("!foreign:x.org", state("m.room.create", {}, sender=ALICE))
    await bot.dms.send(ALICE, "hi")
    assert len(bot.created) == 1 and sent_to(bot, DM) == ["hi"]


async def test_waits_for_the_room_list_instead_of_guessing(bot):
    bot.cache.complete = False
    bot.dms.ready_timeout = 0.5
    with pytest.raises(MatrixConnectionError):
        await bot.dms.send(ALICE, "hi")
    assert bot.created == []


async def test_lost_chats_are_not_listed_as_rooms(bot, db):
    sync = SyncLoop(bot.dispatcher.client, bot.cache, db)
    events = [
        {"type": "m.room.create", "state_key": "", "sender": BOT, "content": {}},
        {"type": "m.room.name", "state_key": "", "sender": BOT, "content": {"name": "Role bot"}},
        {
            "type": "m.room.power_levels",
            "state_key": "",
            "sender": BOT,
            "content": {"users": {BOT: 100}, "events_default": 100},
        },
        member(BOT, "join"),
        member(ALICE, "join"),
    ]
    await sync.handle(
        {"rooms": {"join": {"!lost:x.org": {"state": {"events": events}}}}}, initial=True
    )
    async with db.session() as s:
        assert await s.get(Room, "!lost:x.org") is None
