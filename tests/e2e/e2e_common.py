"""Helpers shared by the end-to-end scripts."""

import sys
import time

import httpx

HS = "http://localhost:8008/_matrix/client/v3"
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
