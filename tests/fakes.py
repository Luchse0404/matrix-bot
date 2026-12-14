"""A tiny in-process fake homeserver for client/reconciler tests."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

import httpx

from matrix_bot.matrix.client import MatrixClient, RateLimiter

BOT = "@bot:example.org"
OWNER = "@owner:example.org"

Handler = Callable[[httpx.Request, dict[str, Any] | None], httpx.Response | None]


class FakeHomeserver:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.routes: list[tuple[str, re.Pattern[str], Handler]] = []
        self.on("GET", r"/account/whoami", lambda r, b: httpx.Response(200, json={"user_id": BOT}))
        self.on(
            "POST", r"/user/.+/filter", lambda r, b: httpx.Response(200, json={"filter_id": "1"})
        )

    def on(self, method: str, pattern: str, handler: Handler) -> None:
        self.routes.insert(0, (method, re.compile(pattern + "$"), handler))

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path.removeprefix("/_matrix/client/v3"))
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, path, body))
        for method, pattern, handler in self.routes:
            if method == request.method and pattern.search(path):
                resp = handler(request, body)
                if resp is not None:
                    return resp
        if request.method in ("POST", "PUT"):
            return httpx.Response(200, json={"event_id": "$e", "room_id": "!x:example.org"})
        return httpx.Response(404, json={"errcode": "M_NOT_FOUND", "error": path})

    def writes(self) -> list[tuple[str, str, Any]]:
        return [r for r in self.requests if r[0] in ("POST", "PUT") and "/filter" not in r[1]]


async def no_sleep(_: float) -> None:
    return None


def make_client(hs: FakeHomeserver, **kw: Any) -> MatrixClient:
    limiter = RateLimiter(1000, 1000, sleep=no_sleep)
    return MatrixClient(
        "https://hs.example.org",
        BOT,
        limiter=limiter,
        access_token="tok",
        transport=httpx.MockTransport(hs.handle),
        sleep=no_sleep,
        **kw,
    )


def member(user_id: str, membership: str, sender: str | None = None, prev: str | None = None):
    event: dict[str, Any] = {
        "type": "m.room.member",
        "state_key": user_id,
        "sender": sender or user_id,
        "content": {"membership": membership},
    }
    if prev:
        event["unsigned"] = {"prev_content": {"membership": prev}}
    return event


def power_levels(users: dict[str, int], **extra: Any):
    return {
        "type": "m.room.power_levels",
        "state_key": "",
        "sender": OWNER,
        "content": {"users": users, **extra},
    }
