"""End-to-end check of the user lifecycle against a local Synapse (see README.md).

Usage: check_lifecycle.py <bot database path>
Takes about two minutes, because expired bans are cleaned up once a minute.
"""

import sqlite3
import sys
import time
from datetime import UTC, datetime, timedelta

from e2e_common import ALICE, BOT, EVE, OWNER, TestUser, poke, wait

DB_PATH = sys.argv[1]

owner, alice, eve = (TestUser(n) for n in ("owner", "alice", "eve"))
db = sqlite3.connect(DB_PATH)


def state(room: str) -> dict:
    events = owner.call("GET", f"/rooms/{room}/state")
    return {(e["type"], e["state_key"]): e["content"] for e in events}


def membership(room: str, who: str) -> str | None:
    return state(room).get(("m.room.member", who), {}).get("membership")


def left_root_at(user: str):
    row = db.execute("select left_root_at from users where user_id = ?", (user,)).fetchone()
    return "missing" if row is None else row[0]


bot_power = {"users": {BOT: 90}, "events": {"m.room.power_levels": 90}}
print("1. Owner creates a public root space and an open room; the bot joins both")
root = owner.call(
    "POST",
    "/createRoom",
    json={
        "preset": "public_chat",
        "name": "Community",
        "creation_content": {"type": "m.space"},
        "invite": [BOT],
        "power_level_content_override": bot_power,
    },
)["room_id"]
lounge = owner.call(
    "POST",
    "/createRoom",
    json={
        "preset": "private_chat",
        "name": "Lounge",
        "invite": [BOT],
        "power_level_content_override": bot_power,
    },
)["room_id"]
for room in (root, lounge):
    wait(f"bot joined {room}", lambda room=room: membership(room, BOT) == "join")
    wait(
        "registered",
        lambda room=room: (
            db.execute("select 1 from rooms where room_id = ?", (room,)).fetchone() is not None
        ),
    )

with db:
    db.execute("delete from bans")
    db.execute("delete from user_roles")
    db.execute("delete from users")
    db.execute("delete from room_roles")
    db.execute("update rooms set managed = room_id in (?, ?)", (root, lounge))
    db.execute("insert or replace into settings(key, value) values ('root_space_id', ?)", (root,))
    (default_role,) = db.execute("select id from roles where is_default = 1").fetchone()
    db.execute(
        "insert into room_roles(room_id, role_id, power_level) values (?, ?, 0)",
        (lounge, default_role),
    )
poke(owner, root)

print("2. Alice joins the root space")
alice.call("POST", f"/join/{root}", json={})
wait(
    "alice registered with the default role",
    lambda: (
        db.execute(
            "select 1 from user_roles where user_id = ? and role_id = ?", (ALICE, default_role)
        ).fetchone()
        is not None
    ),
)
wait("alice invited to the open room", lambda: membership(lounge, ALICE) == "invite")
alice.call("POST", f"/join/{lounge}", json={})

print("3. Alice leaves the root space")
alice.call("POST", f"/rooms/{root}/leave", json={})
wait("grace period started", lambda: left_root_at(ALICE) not in (None, "missing"))
wait("alice kicked from the open room", lambda: membership(lounge, ALICE) == "leave")
time.sleep(3)
wait(
    "alice not re-invited anywhere",
    lambda: membership(lounge, ALICE) == "leave" and membership(root, ALICE) == "leave",
    2,
)

print("4. Alice comes back within the grace period")
alice.call("POST", f"/join/{root}", json={})
wait("grace period cleared", lambda: left_root_at(ALICE) is None)
wait("alice invited to the open room again", lambda: membership(lounge, ALICE) == "invite")

print("5. Timed ban for eve (expires in 20 seconds)")
eve.call("POST", f"/join/{root}", json={})
wait("eve registered", lambda: left_root_at(EVE) is None)
now = datetime.now(UTC).replace(tzinfo=None)
expires = now + timedelta(seconds=20)
# Same text format SQLAlchemy uses for naive UTC datetimes in SQLite.
fmt = "%Y-%m-%d %H:%M:%S.%f"
with db:
    db.execute(
        "insert into bans(user_id, reason, banned_by, created_at, expires_at)"
        " values (?, 'cool down', ?, ?, ?)",
        (EVE, OWNER, now.strftime(fmt), expires.strftime(fmt)),
    )
poke(owner, root)
poke(owner, lounge)
wait("eve banned in the root space", lambda: membership(root, EVE) == "ban")
wait("eve banned in the open room", lambda: membership(lounge, EVE) == "ban")
# Eve was a member before the ban, so she is invited back everywhere she belongs.
wait(
    "ban expired, lifted and eve re-invited to the root space",
    lambda: membership(root, EVE) == "invite",
    120,
)
wait("lifted and re-invited in the open room", lambda: membership(lounge, EVE) == "invite", 30)
wait("eve still a registered user", lambda: left_root_at(EVE) is None)
print("ALL OK")
