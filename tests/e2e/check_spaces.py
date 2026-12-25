"""End-to-end check of space hierarchy management against a local Synapse.

Usage: check_spaces.py
Everything goes through chat, like check_commands.py.
"""

import sys
import time

from e2e_common import BOT, OWNER, TestUser, expect, wait
from e2e_common import create as _create
from e2e_common import membership as _membership

owner = TestUser("owner")


def create(name: str, preset: str = "private_chat", space: bool = False) -> str:
    return _create(owner, name, preset, space)


def membership(room: str, who: str) -> str | None:
    return _membership(owner, room, who)


VIA = {"via": ["localhost"]}
RUN = str(time.time_ns() % 1_000_000)  # unique names, so reruns don't clash
COMMUNITY, BOOK, GAMES, OLD = (
    f"{n} {RUN}" for n in ("Community", "Book club", "Games", "Old room")
)


def state(room: str) -> dict:
    events = owner.call("GET", f"/rooms/{room}/state")
    return {(e["type"], e["state_key"]): e["content"] for e in events}


def child(space: str, room: str) -> dict | None:
    content = state(space).get(("m.space.child", room))
    return content if content and content.get("via") else None


def room_id_in(reply: str) -> str:
    start = reply.index("(!") + 1
    return reply[start : reply.index(")", start)]


print("1. An existing space structure, including a room the bot isn't in")
cmd_room = create("Admins (spaces)")
mgmt = create("Management", space=True)
old = create(OLD)
root = create(COMMUNITY, preset="public_chat", space=True)
stranger = owner.call("POST", "/createRoom", json={"name": "Not for the bot"})["room_id"]
for room in (old, stranger):
    owner.call("PUT", f"/rooms/{root}/state/m.space.child/{room}", json=VIA)

print("2. Setup")
expect(owner, cmd_room, "!setup command", "command room")
expect(owner, root, "!setup root", "imported into the tree")
expect(owner, mgmt, "!setup management", "management space")
expect(owner, cmd_room, f"!room manage {old}", "Now managing")
reply = expect(owner, cmd_room, "!space tree", OLD)
wait("existing children untouched", lambda: child(root, old) and child(root, stranger))

print("3. Creating rooms and spaces")
reply = expect(owner, cmd_room, f'!room create "{BOOK}" "{COMMUNITY}"', "Created the room")
book = room_id_in(reply)


def joined(room: str) -> bool:
    try:
        owner.call("POST", f"/join/{room}", json={})  # only works if the bot invited us
    except RuntimeError:
        return False
    return True


wait("owner was invited and could join the new room", lambda: joined(book))
pl = state(book)[("m.room.power_levels", "")]
if pl["users"].get(OWNER) != 100 or pl["users"].get(BOT) != 90:
    print(f"  FAIL power levels in new room: {pl['users']}")
    sys.exit(1)
print("  ok   owner 100, bot 90 in the new room")
wait("new room is a child of the root space", lambda: child(root, book))
wait("new room points at its parent", lambda: state(book).get(("m.space.parent", root)))
wait("management space lists the new room", lambda: child(mgmt, book))
reply = expect(owner, cmd_room, f'!space create "{GAMES}" "{COMMUNITY}"', "Created the space")
games = room_id_in(reply)
wait("subspace is a child of the root space", lambda: child(root, games))
wait("owner could join the new subspace", lambda: joined(games))

print("4. Moving and removing")
expect(owner, cmd_room, f'!space add "{GAMES}" "{BOOK}"', f"→ {GAMES}")
wait("book club moved out of the root space", lambda: child(root, book) is None)
wait("book club inside Games", lambda: child(games, book))
wait(
    "parent link updated",
    lambda: (
        state(book).get(("m.space.parent", games))
        and not (state(book).get(("m.space.parent", root)) or {}).get("via")
    ),
)
expect(owner, cmd_room, f'!space remove "{OLD}"', "Taken out of the tree")
wait("old room removed from the root space", lambda: child(root, old) is None)
time.sleep(3)
wait("old room stays out", lambda: child(root, old) is None, 2)
wait("room the bot doesn't know is still there", lambda: child(root, stranger), 2)
expect(owner, cmd_room, f'!space order "{GAMES}" 1', "position 1")
wait("order applied", lambda: (child(root, games) or {}).get("order") == "0001")
wait(
    "root and management space stay separate",
    lambda: child(mgmt, root) is None and child(root, mgmt) is None,
    5,
)

print("5. Switching the root space")
wait("owner still in the old root space", lambda: membership(root, OWNER) == "join")
other = create(f"Other {RUN}", preset="public_chat", space=True)
alice = TestUser("alice")
alice.call("POST", f"/join/{root}", json={})
expect(owner, other, "!setup root", "Stopped managing the previous one")
time.sleep(5)
wait("nobody was kicked from the old one", lambda: membership(root, alice.id) == "join", 5)
print("ALL OK")
