"""Minimal Matrix client-server API client.

Only the endpoints the bot needs. All requests share one rate limiter:
- writes take a token from a token bucket before they are sent;
- any `429 M_LIMIT_EXCEEDED` pauses *all* requests for the time the server asks for;
- network errors and 5xx responses are retried with exponential backoff.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)

JSON = dict[str, Any]


class MatrixError(Exception):
    def __init__(
        self, status: int, errcode: str, error: str = "", retry_after_ms: int | None = None
    ) -> None:
        super().__init__(f"{status} {errcode}: {error}")
        self.status = status
        self.errcode = errcode
        self.error = error
        self.retry_after_ms = retry_after_ms

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or self.errcode == "M_LIMIT_EXCEEDED"


class MatrixConnectionError(Exception):
    pass


def _q(value: str) -> str:
    return quote(value, safe="")


class RateLimiter:
    """Token bucket for writes plus a shared pause after 429 responses."""

    def __init__(
        self,
        rate: float,
        burst: int,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.rate = rate
        self.burst = burst
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(burst)
        self._updated = clock()
        self._paused_until = 0.0
        self._lock = asyncio.Lock()

    def pause(self, seconds: float) -> None:
        self._paused_until = max(self._paused_until, self._clock() + seconds)

    async def wait_unpaused(self) -> None:
        while (delay := self._paused_until - self._clock()) > 0:
            await self._sleep(delay)

    async def acquire(self) -> None:
        async with self._lock:  # FIFO-ish: one waiter refills at a time
            while True:
                await self.wait_unpaused()
                now = self._clock()
                self._tokens = min(self.burst, self._tokens + (now - self._updated) * self.rate)
                self._updated = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                await self._sleep((1 - self._tokens) / self.rate)


class MatrixClient:
    MAX_RATE_LIMIT_RETRIES = 20
    MAX_TRANSIENT_RETRIES = 5
    DEFAULT_RETRY_AFTER = 5.0
    # Longer waits usually come from a narrow limit (e.g. invites one user may receive).
    # Pausing every request for those would stall the whole bot, so they are raised to
    # the caller instead, which retries that single action later.
    MAX_BLOCKING_WAIT = 30.0

    def __init__(
        self,
        homeserver: str,
        user_id: str,
        *,
        limiter: RateLimiter,
        access_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.user_id = user_id
        self.access_token = access_token
        self.limiter = limiter
        self._sleep = sleep
        self._txn = itertools.count()
        self._txn_prefix = str(time.time_ns())
        self._http = httpx.AsyncClient(
            base_url=f"{homeserver}/_matrix/client/v3",
            transport=transport,
            timeout=httpx.Timeout(30.0, read=90.0),  # long-poll sync needs a long read timeout
            headers={"User-Agent": "matrix-bot"},
        )

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ core

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: JSON | None = None,
        params: dict[str, Any] | None = None,
        write: bool = False,
        auth: bool = True,
        http_timeout: float | None = None,
    ) -> JSON:
        transient_left = self.MAX_TRANSIENT_RETRIES
        limited_left = self.MAX_RATE_LIMIT_RETRIES
        backoff = 1.0
        headers = {}
        if auth and self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        while True:
            if write:
                await self.limiter.acquire()
            else:
                await self.limiter.wait_unpaused()
            try:
                resp = await self._http.request(
                    method,
                    path,
                    json=json,
                    params=params,
                    headers=headers,
                    timeout=http_timeout if http_timeout is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except httpx.TransportError as e:
                if transient_left <= 0:
                    raise MatrixConnectionError(str(e)) from e
                transient_left -= 1
                log.warning("%s %s failed (%s); retrying in %.0fs", method, path, e, backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue

            if resp.status_code < 400:
                return resp.json() if resp.content else {}

            err = self._error(resp)
            if err.rate_limited:
                if limited_left <= 0:
                    raise err
                limited_left -= 1
                wait = (
                    err.retry_after_ms / 1000
                    if err.retry_after_ms is not None
                    else self.DEFAULT_RETRY_AFTER
                )
                if wait > self.MAX_BLOCKING_WAIT:
                    log.info("Rate limited on %s %s for %.0fs; deferring", method, path, wait)
                    raise err
                log.info("Rate limited on %s %s; pausing all requests %.1fs", method, path, wait)
                self.limiter.pause(wait)
                continue
            if err.status >= 500 and transient_left > 0:
                transient_left -= 1
                log.warning("%s %s returned %s; retrying in %.0fs", method, path, err, backoff)
                await self._sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            raise err

    @staticmethod
    def _error(resp: httpx.Response) -> MatrixError:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        retry_ms = body.get("retry_after_ms")
        if retry_ms is None and (header := resp.headers.get("Retry-After")):
            try:
                retry_ms = int(float(header) * 1000)
            except ValueError:
                retry_ms = None
        return MatrixError(
            resp.status_code,
            str(body.get("errcode", f"HTTP_{resp.status_code}")),
            str(body.get("error", resp.text[:200])),
            int(retry_ms) if retry_ms is not None else None,
        )

    def _txn_id(self) -> str:
        return f"{self._txn_prefix}-{next(self._txn)}"

    # ------------------------------------------------------------------ account

    async def login_password(self, password: str, device_id: str | None = None) -> JSON:
        body: JSON = {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": self.user_id},
            "password": password,
            "initial_device_display_name": "matrix-bot",
        }
        if device_id:
            body["device_id"] = device_id
        data = await self.request("POST", "/login", json=body, auth=False)
        self.access_token = data["access_token"]
        return data

    async def whoami(self) -> JSON:
        return await self.request("GET", "/account/whoami")

    async def create_filter(self, filter_: JSON) -> str:
        data = await self.request("POST", f"/user/{_q(self.user_id)}/filter", json=filter_)
        return str(data["filter_id"])

    async def sync(self, since: str | None, filter_id: str | None, timeout_ms: int) -> JSON:
        params: dict[str, Any] = {"timeout": timeout_ms}
        if since:
            params["since"] = since
        if filter_id:
            params["filter"] = filter_id
        return await self.request(
            "GET", "/sync", params=params, http_timeout=timeout_ms / 1000 + 30
        )

    # ------------------------------------------------------------------ rooms

    async def resolve_alias(self, alias: str) -> str:
        data = await self.request("GET", f"/directory/room/{_q(alias)}")
        return str(data["room_id"])

    async def joined_rooms(self) -> set[str]:
        data = await self.request("GET", "/joined_rooms")
        return set(data["joined_rooms"])

    async def get_state(self, room_id: str) -> list[JSON]:
        data = await self.request("GET", f"/rooms/{_q(room_id)}/state")
        return data if isinstance(data, list) else []  # type: ignore[return-value]

    async def send_state(
        self, room_id: str, event_type: str, content: JSON, state_key: str = ""
    ) -> str:
        data = await self.request(
            "PUT",
            f"/rooms/{_q(room_id)}/state/{_q(event_type)}/{_q(state_key)}",
            json=content,
            write=True,
        )
        return str(data.get("event_id", ""))

    async def send_notice(self, room_id: str, text: str, reply_to: str | None = None) -> str:
        """Send a plain-text m.notice (bots use notices so other bots ignore them)."""
        content: JSON = {"msgtype": "m.notice", "body": text}
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        return await self.send_message(room_id, content)

    async def send_message(self, room_id: str, content: JSON) -> str:
        data = await self.request(
            "PUT",
            f"/rooms/{_q(room_id)}/send/m.room.message/{self._txn_id()}",
            json=content,
            write=True,
        )
        return str(data.get("event_id", ""))

    async def react(self, room_id: str, event_id: str, emoji: str) -> str:
        relation = {"rel_type": "m.annotation", "event_id": event_id, "key": emoji}
        data = await self.request(
            "PUT",
            f"/rooms/{_q(room_id)}/send/m.reaction/{self._txn_id()}",
            json={"m.relates_to": relation},
            write=True,
        )
        return str(data.get("event_id", ""))

    async def redact(self, room_id: str, event_id: str) -> None:
        await self.request(
            "PUT",
            f"/rooms/{_q(room_id)}/redact/{_q(event_id)}/{self._txn_id()}",
            json={},
            write=True,
        )

    async def create_room(self, body: JSON) -> str:
        data = await self.request("POST", "/createRoom", json=body, write=True)
        return str(data["room_id"])

    async def join(self, room_id_or_alias: str) -> str:
        data = await self.request("POST", f"/join/{_q(room_id_or_alias)}", json={}, write=True)
        return str(data.get("room_id", room_id_or_alias))

    async def leave(self, room_id: str) -> None:
        await self.request("POST", f"/rooms/{_q(room_id)}/leave", json={}, write=True)

    async def _membership(self, action: str, room_id: str, user_id: str, reason: str) -> None:
        body: JSON = {"user_id": user_id}
        if reason:
            body["reason"] = reason
        await self.request("POST", f"/rooms/{_q(room_id)}/{action}", json=body, write=True)

    async def invite(self, room_id: str, user_id: str, reason: str = "") -> None:
        await self._membership("invite", room_id, user_id, reason)

    async def kick(self, room_id: str, user_id: str, reason: str = "") -> None:
        await self._membership("kick", room_id, user_id, reason)

    async def ban(self, room_id: str, user_id: str, reason: str = "") -> None:
        await self._membership("ban", room_id, user_id, reason)

    async def unban(self, room_id: str, user_id: str, reason: str = "") -> None:
        await self._membership("unban", room_id, user_id, reason)
