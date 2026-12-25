"""Helpers shared by the end-to-end scripts."""

import os
import sys
import time

import httpx

HS = "http://localhost:8008/_matrix/client/v3"
# Another bot account (E2E_BOT) lets several checks run at the same time.
BOT = os.environ.get("E2E_BOT", "@bot:localhost")
OWNER, ALICE, BOB, EVE = (f"@{u}:localhost" for u in ("owner", "alice", "bob", "eve"))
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
        for _ in range(20):
            r = httpx.request(method, HS + path, headers=self.headers, **kw)
            if r.status_code != 429:
                break
            time.sleep(r.json().get("retry_after_ms", 1000) / 1000)  # test users are limited too
        if r.status_code >= 400:
            raise RuntimeError(f"{self.id} {method} {path}: {r.status_code} {r.text}")
        return r.json()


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


def poke(user: "TestUser", room: str) -> None:
    """Make the bot look at a room again after a direct database change.

    Synapse ignores state events that change nothing, so this renames the room
    (names are tracked by the bot). Later phases mark rooms dirty directly.
    """
    user.call("PUT", f"/rooms/{room}/state/m.room.name/", json={"name": f"poked {time.time_ns()}"})


BOT_POWER = {"users": {BOT: 90}, "events": {"m.room.power_levels": 90}}
txn = [0]


def create(owner: "TestUser", name: str, preset: str = "private_chat", space: bool = False) -> str:
    """Create a room as `owner` with the bot at level 90 and wait until the bot joined."""
    body = {
        "preset": preset,
        "name": name,
        "invite": [BOT],
        "power_level_content_override": BOT_POWER,
    }
    if space:
        body["creation_content"] = {"type": "m.space"}
    room = owner.call("POST", "/createRoom", json=body)["room_id"]
    wait(f"bot joined {name}", lambda: membership(owner, room, BOT) == "join")
    return room


def membership(owner: "TestUser", room: str, who: str) -> str | None:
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


def ask_in_help_room(user: TestUser, room: str, text: str, *needles: str) -> str:
    """Send a help room command and return the bot's private reply (joins its room)."""
    since = user.call("GET", "/sync", params={"timeout": 0})["next_batch"]
    started = time.time() * 1000  # Synapse may answer with a cached, older position
    txn[0] += 1
    path = f"/rooms/{room}/send/m.room.message/e2e{time.time_ns()}{txn[0]}"
    user.call("PUT", path, json={"msgtype": "m.text", "body": text})
    end = time.time() + 40
    while time.time() < end:
        data = user.call("GET", "/sync", params={"timeout": 2000, "since": since})
        since = data["next_batch"]
        rooms = data.get("rooms", {})
        for room_id, invite in rooms.get("invite", {}).items():
            events = invite["invite_state"]["events"]
            if any(e["sender"] == BOT and e["content"].get("is_direct") for e in events):
                user.call("POST", f"/join/{room_id}", json={})
        for room_id, joined in rooms.get("join", {}).items():
            for e in joined["timeline"]["events"]:
                body = e["content"].get("body", "")
                if e["sender"] != BOT or e["type"] != "m.room.message" or room_id == room:
                    continue
                if e["origin_server_ts"] < started:
                    continue
                missing = [n for n in needles if n not in body]
                print(f"  {'FAIL' if missing else 'ok  '} {text} (private reply) {missing or ''}")
                if missing:
                    print(body)
                    sys.exit(1)
                user.last_dm = room_id
                return body
    print(f"  FAIL {text}: no private reply")
    sys.exit(1)


def wait_for_private_message(user: TestUser, since: str, *needles: str) -> None:
    """Wait for a direct message from the bot containing every needle."""
    end = time.time() + 40
    while time.time() < end:
        data = user.call("GET", "/sync", params={"timeout": 2000, "since": since})
        since = data["next_batch"]
        for room_id, invite in data.get("rooms", {}).get("invite", {}).items():
            events = invite["invite_state"]["events"]
            if any(e["sender"] == BOT and e["content"].get("is_direct") for e in events):
                user.call("POST", f"/join/{room_id}", json={})
        for joined in data.get("rooms", {}).get("join", {}).values():
            for e in joined["timeline"]["events"]:
                body = e["content"].get("body", "")
                if e["sender"] == BOT and all(n in body for n in needles):
                    print("  ok   private message:", " | ".join(body.splitlines()))
                    return
    print(f"  FAIL no private message with {needles}")
    sys.exit(1)
