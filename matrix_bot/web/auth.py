"""Web login: one-time links by Matrix DM, then a session cookie.

- Only SHA-256 hashes of link tokens and session tokens are stored.
- Opening a link only shows a confirmation page; the token is used by the POST from
  that page. Homeservers and clients fetch links for URL previews, and a GET that
  logged in would burn the link before the user clicks it.
- Sessions last `session_days` (30) from login, are not extended, and end as soon as
  the user is no longer an admin.
- Forms carry a CSRF token derived from the session token (HMAC), on top of the
  SameSite=Lax cookie.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import delete, select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import AuditLog, Controller, LoginToken, WebSession
from matrix_bot.ids import is_user_id

log = logging.getLogger(__name__)

LINK_COOLDOWN = timedelta(seconds=60)


class MessageSender(Protocol):
    async def send(self, user_id: str, text: str) -> None: ...


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(
        self,
        db: Database,
        sender: MessageSender,
        *,
        base_url: str,
        session_days: int,
        link_minutes: int,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.sender = sender
        self.base_url = base_url.rstrip("/")
        self.session_lifetime = timedelta(days=session_days)
        self.link_lifetime = timedelta(minutes=link_minutes)
        self.clock = clock
        self._last_link: dict[str, datetime] = {}

    async def _is_admin(self, user_id: str) -> bool:
        async with self.db.session() as s:
            return await s.get(Controller, user_id) is not None

    async def request_link(self, user_id: str) -> None:
        """DM a login link to `user_id` if they are an admin. Says nothing either way."""
        user_id = user_id.strip()
        if not is_user_id(user_id) or not await self._is_admin(user_id):
            log.info("Login link requested for non-admin %r", user_id)
            return
        now = self.clock()
        last = self._last_link.get(user_id)
        if last is not None and now - last < LINK_COOLDOWN:
            log.info("Login link for %s requested again too soon; ignored", user_id)
            return
        self._last_link[user_id] = now

        token = secrets.token_urlsafe(32)
        async with self.db.session() as s:
            s.add(
                LoginToken(
                    token_hash=_hash(token), user_id=user_id, expires_at=now + self.link_lifetime
                )
            )
        minutes = int(self.link_lifetime.total_seconds() // 60)
        await self.sender.send(
            user_id,
            f"Your login link for the role bot (valid for {minutes} minutes, works once):\n"
            f"{self.base_url}/login/{token}\n"
            "If you didn't ask for this, ignore this message.",
        )
        log.info("Sent a login link to %s", user_id)

    async def link_user(self, token: str) -> str | None:
        """Who a link belongs to, if it's still valid (doesn't use it up)."""
        async with self.db.session() as s:
            row = await s.get(LoginToken, _hash(token))
        if row is None or row.used_at is not None or row.expires_at <= self.clock():
            return None
        return row.user_id

    async def redeem(self, token: str) -> str | None:
        """Use a login link. Returns a new session token, or None."""
        now = self.clock()
        async with self.db.session() as s:
            row = await s.get(LoginToken, _hash(token))
            if row is None or row.used_at is not None or row.expires_at <= now:
                return None
            row.used_at = now
            if await s.get(Controller, row.user_id) is None:
                return None
            session = secrets.token_urlsafe(32)
            s.add(
                WebSession(
                    token_hash=_hash(session),
                    user_id=row.user_id,
                    created_at=now,
                    expires_at=now + self.session_lifetime,
                )
            )
            s.add(AuditLog(actor=row.user_id, action="web.login", details={}))
        return session

    async def session_user(self, session: str | None) -> str | None:
        if not session:
            return None
        async with self.db.session() as s:
            row = await s.get(WebSession, _hash(session))
            if row is None or row.expires_at <= self.clock():
                return None
            if await s.get(Controller, row.user_id) is None:
                return None
            return row.user_id

    async def logout(self, session: str | None) -> None:
        if not session:
            return
        async with self.db.session() as s:
            await s.execute(delete(WebSession).where(WebSession.token_hash == _hash(session)))

    @staticmethod
    def csrf_token(session: str) -> str:
        return hmac.new(session.encode(), b"csrf", hashlib.sha256).hexdigest()

    def check_csrf(self, session: str, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(self.csrf_token(session), value or "")

    async def cleanup(self) -> None:
        now = self.clock()
        async with self.db.session() as s:
            await s.execute(delete(LoginToken).where(LoginToken.expires_at <= now))
            await s.execute(delete(WebSession).where(WebSession.expires_at <= now))

    async def sessions_of(self, user_id: str) -> list[WebSession]:
        async with self.db.session() as s:
            return list(
                (await s.scalars(select(WebSession).where(WebSession.user_id == user_id))).all()
            )
