"""End-to-end check that the bot never kicks, bans, demotes or removes itself.

Usage: check_self.py <bot database path> <command to restart the bot>
Covers a managed room without any role, the bot on the ban list, the bot marked as
having left the root space, a low role for the bot, and a stale invite replayed after
a quick restart (Synapse caches sync responses for a short while).
"""

import sqlite3
import subprocess
import sys
import time

from e2e_common import ALICE, BOT, TestUser, create, expect, membership, poke, wait

DB_PATH, RESTART = sys.argv[1], sys.argv[2]
RUN = str(time.time_ns() % 1_000_000)
owner, alice = TestUser("owner"), TestUser("alice")
db = sqlite3.connect(DB_PATH)


def level(room: str, who: str) -> int | None:
    pl = owner.call("GET", f"/rooms/{room}/state/m.room.power_levels/")
    return pl.get("users", {}).get(who)


def bot_ok(room: str) -> bool:
    return membership(owner, room, BOT) == "join" and level(room, BOT) == 90


print("1. A managed room that no role has access to")
cmd = create(owner, f"Admins self {RUN}")
expect(owner, cmd, "!setup command", "command room")
room = create(owner, f"Self test {RUN}")
owner.call("POST", f"/rooms/{room}/invite", json={"user_id": ALICE})
alice.call("POST", f"/join/{room}", json={})
expect(owner, cmd, f"!room manage {room}", "Now managing")
wait("alice kicked (no role has access)", lambda: membership(owner, room, ALICE) == "leave")
time.sleep(3)
wait("bot still in the room at level 90", lambda: bot_ok(room), 5)

print("2. The bot gets a low role")
expect(owner, cmd, f"!role create self-low-{RUN}", "Created role")
expect(owner, cmd, f"!room grant {room} self-low-{RUN} 5", "level 5")
expect(owner, cmd, f"!give {BOT} self-low-{RUN}", "Gave")
time.sleep(4)
wait("bot keeps level 90", lambda: bot_ok(room), 5)

print("3. Worst-case database: the bot is banned and marked as departed")
expect(owner, cmd, f"!ban {BOT}", "can't ban itself")  # the command refuses
with db:
    db.execute(
        "insert or replace into bans(user_id, reason, created_at) "
        "values (?, 'direct db write', '2026-01-01 00:00:00.000000')",
        (BOT,),
    )
    db.execute(
        "update users set left_root_at = '2026-01-01 00:00:00.000000' where user_id = ?", (BOT,)
    )
poke(owner, room)
time.sleep(6)
wait("bot neither banned nor kicked", lambda: bot_ok(room), 5)
with db:
    db.execute("delete from bans where user_id = ?", (BOT,))

print("4. Stale invite after a quick restart, from someone who is no longer an admin")
other = create(owner, f"Stale invite {RUN}")
with db:  # owner stops being an admin (another admin stays)
    db.execute(
        "insert or ignore into controllers(user_id, created_at) "
        "values ('@eve:localhost', '2026-01-01 00:00:00.000000')"
    )
    db.execute("delete from controllers where user_id = '@owner:localhost'")
subprocess.run(RESTART, shell=True, check=True)
time.sleep(15)
wait(
    "bot did not leave the room it was invited to earlier",
    lambda: membership(owner, other, BOT) == "join",
    5,
)
with db:
    db.execute(
        "insert or ignore into controllers(user_id, created_at) "
        "values ('@owner:localhost', '2026-01-01 00:00:00.000000')"
    )
print("ALL OK")
