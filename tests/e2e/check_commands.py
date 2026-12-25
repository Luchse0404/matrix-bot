"""End-to-end check of the chat commands against a local Synapse (see README.md).

Usage: check_commands.py
Everything goes through chat messages; the database is never touched directly.
"""

import time

from e2e_common import (
    ALICE,
    EVE,
    TestUser,
    ask_in_help_room,
    expect,
    wait,
    wait_for_private_message,
)
from e2e_common import create as _create
from e2e_common import membership as _membership

owner, alice, eve = (TestUser(n) for n in ("owner", "alice", "eve"))


def create(name: str, preset: str = "private_chat", space: bool = False) -> str:
    return _create(owner, name, preset, space)


def membership(room: str, who: str) -> str | None:
    return _membership(owner, room, who)


print("1. Rooms: command room, help room, root space, a room for members")
cmd_room = create("Admins")
help_room = create("Help", preset="public_chat")
root = create("Community", preset="public_chat", space=True)
general = create(f"General {time.time_ns() % 100000}")

print("2. Setup through chat")
expect(owner, cmd_room, "!setup command", "command room")
expect(owner, help_room, "!setup help", "help room")
expect(owner, root, "!setup root", "root space")

print("3. Roles and rooms")
expect(owner, cmd_room, "!role create e2e-members Members", "Created role")
expect(owner, cmd_room, f"!room grant {general} e2e-members 10", "gets access at level 10")
expect(owner, cmd_room, f"!room manage {general}", "Now managing")
expect(owner, cmd_room, f"!room grant {help_room} everyone", "gets access at level 0")
expect(owner, cmd_room, f"!room manage {help_room}", "Now managing")

print("4. Alice joins the community and gets a role")
alice.call("POST", f"/join/{root}", json={})
wait(
    "alice invited to the help room (default role)",
    lambda: membership(help_room, ALICE) == "invite",
)
alice.call("POST", f"/join/{help_room}", json={})
expect(owner, cmd_room, f"!give {ALICE} e2e-members", "Gave", "updating")
wait("alice invited to the general room", lambda: membership(general, ALICE) == "invite")
reply = expect(owner, cmd_room, f"!user info {ALICE}", "Roles: e2e-members, everyone")

print("5. Help room")
ask_in_help_room(alice, help_room, "!myroles", "Your roles: e2e-members, everyone")
alice.call("POST", f"/rooms/{general}/leave", json={})  # rejects the invite
time.sleep(3)
wait("rejected invite not repeated", lambda: membership(general, ALICE) == "leave", 2)
ask_in_help_room(alice, help_room, "!reinvite", "invited to 1 room")
wait("alice invited again after !reinvite", lambda: membership(general, ALICE) == "invite")
ask_in_help_room(alice, help_room, "!reinvite", "again in")
ask_in_help_room(alice, help_room, "!role list", "Unknown command")

print("6. Timed ban through chat")
eve.call("POST", f"/join/{root}", json={})
wait("eve joined the root space", lambda: membership(root, EVE) == "join")
since = eve.call("GET", "/sync", params={"timeout": 0})["next_batch"]
expect(owner, cmd_room, f"!ban {EVE} 1m testing timed bans", "for 1m")
wait_for_private_message(eve, since, "Reason: testing timed bans", "Duration: 1 minute", "Until:")
wait("eve banned in the root space", lambda: membership(root, EVE) == "ban")
expect(owner, cmd_room, "!bans", EVE, "testing timed bans")
wait("ban expired and lifted", lambda: membership(root, EVE) == "invite", 150)

print("7. Status")
expect(owner, cmd_room, "!status", "Command room: Admins", "No problems found")
print("ALL OK")
