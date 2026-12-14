"""End-to-end check of the reconciler against a local Synapse (see README.md).

Usage: check_reconciler.py <bot database path> <room version>
"""

import sqlite3
import sys
import time

from e2e_common import ALICE, BOB, BOT, EPOCH, EVE, OWNER, PL, TestUser, poke, wait

DB_PATH, VERSION = sys.argv[1], sys.argv[2]


def state(room: str) -> dict:
    events = owner.call("GET", f"/rooms/{room}/state")
    return {(e["type"], e["state_key"]): e["content"] for e in events}


def membership(room: str, who: str) -> str | None:
    return state(room).get(("m.room.member", who), {}).get("membership")


def level(room: str, who: str) -> int | None:
    return state(room)[PL]["users"].get(who)


owner, alice, bob, eve = (TestUser(n) for n in ("owner", "alice", "bob", "eve"))
db = sqlite3.connect(DB_PATH)

print("1. Owner creates a room, gives the bot PL 90 and invites it")
users = {BOT: 90} if VERSION == "12" else {OWNER: 100, BOT: 90}  # v12: creator not listed
room = owner.call(
    "POST",
    "/createRoom",
    json={
        "preset": "private_chat",
        "name": f"General v{VERSION}",
        "room_version": VERSION,
        "invite": [BOT],
        # The bot can only change power levels if this event needs <= 90.
        "power_level_content_override": {"users": users, "events": {"m.room.power_levels": 90}},
    },
)["room_id"]
print(f"   room {room} (version {VERSION})")
wait("bot accepted the controller's invite", lambda: membership(room, BOT) == "join")
wait(
    "room registered (unmanaged)",
    lambda: db.execute("select managed from rooms where room_id=?", (room,)).fetchone() == (0,),
)

print("2. Roles in the DB: alice=member(0), bob=member+mod(50), eve none")
with db:
    db.execute("delete from bans")
    db.execute("delete from user_roles")
    db.execute("update rooms set managed = (room_id = ?)", (room,))
    db.execute(
        "insert or ignore into roles(id, name, description, is_default, created_at)"
        " values (1, 'member', '', 0, ?), (2, 'mod', '', 0, ?)",
        (EPOCH, EPOCH),
    )
    for user in (ALICE, BOB):
        db.execute("insert or ignore into users(user_id, first_seen) values (?, ?)", (user, EPOCH))
    db.executemany(
        "insert into user_roles(user_id, role_id, granted_at) values (?, ?, ?)",
        [(ALICE, 1, EPOCH), (BOB, 1, EPOCH), (BOB, 2, EPOCH)],
    )
    db.executemany(
        "insert into room_roles(room_id, role_id, power_level) values (?, ?, ?)",
        [(room, 1, 0), (room, 2, 50)],
    )
owner.call("POST", f"/rooms/{room}/invite", json={"user_id": EVE})  # also marks the room dirty
wait("alice invited", lambda: membership(room, ALICE) == "invite")
wait("bob invited", lambda: membership(room, BOB) == "invite")
wait("bob has PL 50", lambda: level(room, BOB) == 50)
wait("eve's invite (no role) revoked", lambda: membership(room, EVE) == "leave")

print("3. Membership rules")
alice.call("POST", f"/join/{room}", json={})
bob.call("POST", f"/join/{room}", json={})
alice.call("POST", f"/rooms/{room}/leave", json={})
wait("alice left and was re-invited", lambda: membership(room, ALICE) == "invite")
alice.call("POST", f"/rooms/{room}/leave", json={})  # reject the invite
time.sleep(4)
wait("alice's rejected invite is not repeated", lambda: membership(room, ALICE) == "leave", 2)

print("4. Drift: owner sets bob to 70 by hand")
content = state(room)[PL]
content["users"][BOB] = 70
owner.call("PUT", f"/rooms/{room}/state/m.room.power_levels/", json=content)
wait("bob reverted to 50", lambda: level(room, BOB) == 50)

print("5. Ban list")
with db:
    db.execute("insert into bans(user_id, reason, created_at) values (?, 'spam', ?)", (EVE, EPOCH))
poke(owner, room)
wait("eve banned", lambda: membership(room, EVE) == "ban")

print("6. Removing bob's roles")
with db:
    db.execute("delete from user_roles where user_id = ?", (BOB,))
poke(owner, room)
wait("bob kicked", lambda: membership(room, BOB) == "leave")
wait("bob's power level entry removed", lambda: level(room, BOB) is None)
expected = {BOT: 90} if VERSION == "12" else {OWNER: 100, BOT: 90}
wait(
    "observed power levels stored",
    lambda: (
        dict(
            db.execute(
                "select user_id, power_level from observed_levels where room_id = ?", (room,)
            ).fetchall()
        )
        == expected
    ),
)
print("ALL OK")
