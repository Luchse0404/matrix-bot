from __future__ import annotations

import httpx
import pytest

from matrix_bot.matrix.client import MatrixError, RateLimiter
from tests.fakes import FakeHomeserver, make_client


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


async def test_token_bucket_allows_burst_then_waits():
    clock = FakeClock()
    limiter = RateLimiter(rate=2, burst=3, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        await limiter.acquire()
    assert clock.slept == []
    await limiter.acquire()
    assert clock.now == pytest.approx(0.5)


async def test_pause_delays_acquire():
    clock = FakeClock()
    limiter = RateLimiter(rate=10, burst=10, clock=clock, sleep=clock.sleep)
    limiter.pause(7)
    await limiter.acquire()
    assert clock.now == pytest.approx(7)


async def test_429_with_retry_after_ms_pauses_and_retries():
    hs = FakeHomeserver()
    calls = {"n": 0}

    def limited(request, body):
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429, json={"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 1500})
        return None  # fall through to default 200

    hs.on("POST", r"/rooms/.+/invite", limited)
    client = make_client(hs)
    paused: list[float] = []
    client.limiter.pause = paused.append  # type: ignore[method-assign]
    await client.invite("!r:example.org", "@a:example.org")
    assert calls["n"] == 3
    assert paused == [1.5, 1.5]


async def test_retry_after_header_is_used():
    hs = FakeHomeserver()
    calls = {"n": 0}

    def limited(request, body):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429, headers={"Retry-After": "4"}, json={"errcode": "M_LIMIT_EXCEEDED"}
            )
        return None

    hs.on("POST", r"/rooms/.+/kick", limited)
    client = make_client(hs)
    paused: list[float] = []
    client.limiter.pause = paused.append  # type: ignore[method-assign]
    await client.kick("!r:example.org", "@a:example.org", "bye")
    assert paused == [4.0]
    assert hs.requests[-1][2] == {"user_id": "@a:example.org", "reason": "bye"}


async def test_server_errors_are_retried_then_raised():
    hs = FakeHomeserver()
    hs.on("GET", r"/rooms/.+/state", lambda r, b: httpx.Response(502, text="bad gateway"))
    client = make_client(hs)
    with pytest.raises(MatrixError) as exc:
        await client.get_state("!r:example.org")
    assert exc.value.status == 502
    assert len(hs.requests) == 1 + client.MAX_TRANSIENT_RETRIES


async def test_client_errors_raise_immediately():
    hs = FakeHomeserver()
    hs.on(
        "POST",
        r"/rooms/.+/ban",
        lambda r, b: httpx.Response(403, json={"errcode": "M_FORBIDDEN", "error": "nope"}),
    )
    client = make_client(hs)
    with pytest.raises(MatrixError) as exc:
        await client.ban("!r:example.org", "@a:example.org")
    assert (exc.value.status, exc.value.errcode) == (403, "M_FORBIDDEN")
    assert len(hs.requests) == 1


async def test_ids_are_url_encoded():
    hs = FakeHomeserver()
    client = make_client(hs)
    await client.send_state("!r/x:example.org", "m.room.power_levels", {"users": {}})
    method, path, _ = hs.requests[-1]
    assert (method, path) == ("PUT", "/rooms/!r/x:example.org/state/m.room.power_levels/")


async def test_long_rate_limits_are_raised_not_blocking():
    hs = FakeHomeserver()
    hs.on(
        "POST",
        r"/rooms/.+/invite",
        lambda r, b: httpx.Response(
            429, json={"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 200_000}
        ),
    )
    client = make_client(hs)
    paused: list[float] = []
    client.limiter.pause = paused.append  # type: ignore[method-assign]
    with pytest.raises(MatrixError) as exc:
        await client.invite("!r:example.org", "@a:example.org")
    assert exc.value.rate_limited and exc.value.retry_after_ms == 200_000
    assert paused == [] and len(hs.requests) == 1
