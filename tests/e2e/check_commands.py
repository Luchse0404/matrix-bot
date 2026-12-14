"""End-to-end check of the chat commands against a local Synapse (see README.md).

Usage: check_commands.py
Everything goes through chat messages; the database is never touched directly.
"""

import sys
import time

from e2e_common import ALICE, BOT, EVE, TestUser, wait

owner, alice, eve = (TestUser(n) for n in ("owner", "alice", "eve"))
BOT_POWER = {"users": {BOT: 90}, "events": {"m.room.power_levels": 90}}
txn = [0]


def create(name: str, preset: str = "private_chat", space: bool = False) -> str:
    body = {
        "preset": preset,
        "name": name,
        "invite": [BOT],
        "power_level_content_override": BOT_POWER,
    }
    if space:
        body["creation_content"] = {"type": "m.space"}
    room = owner.call("POST", "/createRoom", json=body)["room_id"]
    wait(f"bot joined {name}", lambda: membership(room, BOT) == "join")
    return room


def membership(room: str, who: str) -> str | None:
    try:
        content = owner.call("GET", f"/rooms/{room}/state/m.room.member/{who}")
    except RuntimeError:
        return None
    return content.get("membership")


def say(user: TestUser, room: str, text: str, timeout: float = 20) -> str:
    """Send a command and return the bot's reply to it."""
    txn[0] += 1
    event_id = user.call(
        "PUT",
        f"/rooms/{room}/send/m.room.message/e2e{time.time_ns()}{txn[0]}",
        json={"msgtype": "m.text", "body": text},
    )["event_id"]
    end = time.time() + timeout
    while time.time() < end:
        events = user.call("GET", f"/rooms/{room}/messages", params={"dir": "b", "limit": 20})
        for e in events["chunk"]:
            reply_to = (e["content"].get("m.relates_to") or {}).get("m.in_reply_to", {})
            if e["sender"] == BOT and reply_to.get("event_id") == event_id:
                return e["content"]["body"]
        time.sleep(0.5)
    return ""


def expect(user: TestUser, room: str, text: str, *needles: str) -> str:
    reply = say(user, room, text)
    missing = [n for n in needles if n not in reply]
    if missing:
        print(f"  FAIL {text!r}: missing {missing} in reply:\n{reply}")
        sys.exit(1)
    print(f"  ok   {text}")
    return reply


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
expect(alice, help_room, "!myroles", "Your roles: e2e-members, everyone")
alice.call("POST", f"/rooms/{general}/leave", json={})  # rejects the invite
time.sleep(3)
wait("rejected invite not repeated", lambda: membership(general, ALICE) == "leave", 2)
expect(alice, help_room, "!reinvite", "invited to 1 room")
wait("alice invited again after !reinvite", lambda: membership(general, ALICE) == "invite")
expect(alice, help_room, "!reinvite", "again in")
expect(alice, help_room, "!role list", "Unknown command")

print("6. Timed ban through chat")
eve.call("POST", f"/join/{root}", json={})
wait("eve joined the root space", lambda: membership(root, EVE) == "join")
expect(owner, cmd_room, f"!ban {EVE} 1m testing timed bans", "for 1m")
wait("eve banned in the root space", lambda: membership(root, EVE) == "ban")
expect(owner, cmd_room, "!bans", EVE, "testing timed bans")
wait("ban expired and lifted", lambda: membership(root, EVE) == "invite", 150)

print("7. Status")
expect(owner, cmd_room, "!status", "Command room: Admins", "No problems found")
print("ALL OK")
