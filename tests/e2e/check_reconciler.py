"""End-to-end check of the reconciler against a local Synapse (see README.md).

Usage: check_reconciler.py <bot database path> <room version>
"""

import sqlite3
import sys
import time

import httpx

HS = "http://localhost:8008/_matrix/client/v3"
DB_PATH, VERSION = sys.argv[1], sys.argv[2]
BOT, OWNER, ALICE, BOB, EVE = (f"@{u}:localhost" for u in ("bot", "owner", "alice", "bob", "eve"))
PL = ("m.room.power_levels", "")
EPOCH = "2026-01-01"


class TestUser:
    def __init__(self, name: str) -> None:
        self.id = f"@{name}:localhost"
        body = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": name},
            "password": "pw",
        }
        token = httpx.post(f"{HS}/login", json=body).json()["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, method: str, path: str, **kw):
        r = httpx.request(method, HS + path, headers=self.headers, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{self.id} {method} {path}: {r.status_code} {r.text}")
        return r.json()


def state(room: str) -> dict:
    events = owner.call("GET", f"/rooms/{room}/state")
    return {(e["type"], e["state_key"]): e["content"] for e in events}


def membership(room: str, who: str) -> str | None:
    return state(room).get(("m.room.member", who), {}).get("membership")


def level(room: str, who: str) -> int | None:
    return state(room)[PL]["users"].get(who)


def wait(desc: str, check, timeout: float = 40) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if check():
                print(f"  ok   {desc}")
                return
        except RuntimeError:
            pass
        time.sleep(0.5)
    print(f"  FAIL {desc}")
    sys.exit(1)


def poke(room: str) -> None:
    """No service layer yet: re-sending the power levels marks the room dirty."""
    owner.call("PUT", f"/rooms/{room}/state/m.room.power_levels/", json=state(room)[PL])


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
poke(room)
wait("eve banned", lambda: membership(room, EVE) == "ban")

print("6. Removing bob's roles")
with db:
    db.execute("delete from user_roles where user_id = ?", (BOB,))
poke(room)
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
