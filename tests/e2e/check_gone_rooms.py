"""End-to-end check for rooms the bot is no longer in, against a local Synapse.

Usage: check_gone_rooms.py <bot database path> <stop command> <start command> <server admin token>
"""

import sqlite3
import subprocess
import sys
import time

import httpx
from e2e_common import BOT, TestUser, create, expect, wait

owner = TestUser("owner")
db = sqlite3.connect(sys.argv[1])
RUN = str(time.time_ns() % 1_000_000)


def known(room: str) -> bool:
    return db.execute("select 1 from rooms where room_id = ?", (room,)).fetchone() is not None


def child(space: str, room: str) -> bool:
    state = owner.call("GET", f"/rooms/{space}/state")
    links = [e for e in state if e["type"] == "m.space.child" and e["state_key"] == room]
    return any(e["content"].get("via") for e in links)


def kick(room: str) -> None:
    owner.call("POST", f"/rooms/{room}/kick", json={"user_id": BOT})


print("1. Rooms with and without setup")
cmd = create(owner, f"Admins {RUN}")
expect(owner, cmd, "!setup command", "command room")
root = create(owner, f"Community {RUN}", space=True)
expect(owner, root, "!setup root", "root space")
kicked, deleted, offline = (create(owner, f"{n} {RUN}") for n in ("Kicked", "Deleted", "Offline"))
configured = create(owner, f"Configured {RUN}")
expect(owner, cmd, f"!room grant {configured} everyone 5", "gets access")
expect(owner, cmd, f"!space add {root} {configured}", "→")
wait("configured room is in the space", lambda: child(root, configured))

print("2. Removed while the bot is running")
kick(kicked)
wait("kicked: gone from the list", lambda: not known(kicked))
r = httpx.request(
    "DELETE",
    f"http://localhost:8008/_synapse/admin/v1/rooms/{deleted}",
    headers={"Authorization": f"Bearer {sys.argv[4]}"},
    json={"purge": True},
)
wait(
    f"deleted by the server admin ({r.status_code}): gone from the list",
    lambda: not known(deleted),
    110,
)
kick(configured)
time.sleep(3)
wait("configured room is kept", lambda: known(configured), 2)
expect(owner, cmd, "!room list", "no longer in (1)", "Configured")

print("3. Removed while the bot is offline")
subprocess.run(sys.argv[2], shell=True, check=True)
kick(offline)
subprocess.run(sys.argv[3], shell=True, check=True)
wait("offline: gone from the list after the restart", lambda: not known(offline), 60)
wait("other rooms are still known", lambda: known(root) and known(cmd) and known(configured), 2)

print("4. Inviting again, and removing by hand")
owner.call("POST", f"/rooms/{configured}/invite", json={"user_id": BOT})
time.sleep(4)
expect(owner, cmd, f"!room info {configured}", "everyone: level 5")
expect(owner, cmd, f"!room forget {configured}", "still in")
kick(configured)
time.sleep(4)
expect(owner, cmd, f"!room forget {configured}", "Removed")
wait(
    "no dead entry left in the space", lambda: not known(configured) and not child(root, configured)
)
print("ALL OK")
