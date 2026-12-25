"""End-to-end check of private help room replies against a local Synapse.

Usage: check_help_room.py <bot database path>
Takes about two minutes: the shortest delay before a command is deleted is one minute.
"""

import sqlite3
import sys

from e2e_common import ALICE, BOT, TestUser, ask_in_help_room, create, expect, wait

owner, alice = TestUser("owner"), TestUser("alice")
db = sqlite3.connect(sys.argv[1])


def refused(what: str, path: str, body: dict, method: str = "PUT") -> None:
    try:
        alice.call(method, path, json=body)
    except RuntimeError as e:
        if "403" in str(e):
            print(f"  ok   {what} refused by the server")
            return
    print(f"  FAIL alice could {what}")
    sys.exit(1)


print("1. A help room, and an old chat with the bot that alice can write in")
help_room = create(owner, "Help", preset="public_chat")
expect(owner, help_room, "!setup help", "help room")
old = create(owner, "Old chat", preset="public_chat")
for room in (help_room, old):
    alice.call("POST", f"/join/{room}", json={})
with db:
    db.execute("insert or replace into settings(key, value) values ('help_delete_after', '1m')")
    db.execute("delete from direct_rooms")
    db.execute(
        "insert into direct_rooms(user_id, room_id, created_at)"
        " values (?, ?, '2026-01-01 00:00:00.000000')",
        (ALICE, old),
    )

print("2. Private reply")
ask_in_help_room(alice, help_room, "!help", "!myroles")
dm = alice.last_dm
if dm == old:
    print("  FAIL the old, writable room was used")
    sys.exit(1)
print("  ok   the old chat was replaced")
members = alice.call("GET", f"/rooms/{dm}/joined_members")["joined"]
print("  ok   only alice and the bot are in it" if set(members) == {ALICE, BOT} else "  FAIL")
refused("write", f"/rooms/{dm}/send/m.room.message/1", {"msgtype": "m.text", "body": "spam"})
refused("react", f"/rooms/{dm}/send/m.reaction/2", {})
refused("rename the room", f"/rooms/{dm}/state/m.room.name/", {"name": "x"})
refused("turn on encryption", f"/rooms/{dm}/state/m.room.encryption/", {"algorithm": "x"})
refused("invite others", f"/rooms/{dm}/invite", {"user_id": "@eve:localhost"}, "POST")


def timeline() -> list[dict]:
    params = {"dir": "b", "limit": 30}
    return alice.call("GET", f"/rooms/{help_room}/messages", params=params)["chunk"]


command = next(e for e in timeline() if e["content"].get("body") == "!help")
wait(
    "command has a check mark",
    lambda: any(
        e["type"] == "m.reaction"
        and e["sender"] == BOT
        and e["content"].get("m.relates_to", {}).get("key") == "✅"
        for e in timeline()
    ),
)
wait(
    "the same room is used again",
    lambda: ask_in_help_room(alice, help_room, "!myroles") and alice.last_dm == dm,
)
wait(
    "command deleted after a minute",
    lambda: next(e for e in timeline() if e["event_id"] == command["event_id"])["content"] == {},
    120,
)
print("ALL OK")
