"""Direct messages from the bot to a user (used for web login links)."""

from __future__ import annotations

import contextlib
import logging

from sqlalchemy import delete

from matrix_bot.db import Database
from matrix_bot.db.models import DirectRoom, ObservedLevel, Room
from matrix_bot.matrix.client import MatrixClient, MatrixError
from matrix_bot.matrix.state import StateCache

log = logging.getLogger(__name__)


class DirectMessages:
    def __init__(self, client: MatrixClient, db: Database, cache: StateCache) -> None:
        self.client = client
        self.db = db
        self.cache = cache

    async def send(self, user_id: str, text: str) -> None:
        room_id = await self._room_for(user_id)
        await self.client.send_notice(room_id, text)

    async def _room_for(self, user_id: str) -> str:
        async with self.db.session() as s:
            existing = await s.get(DirectRoom, user_id)
        if existing is not None:
            state = self.cache.get(existing.room_id)
            usable = state is None or (
                state.membership(self.client.user_id) == "join"
                and state.membership(user_id) in ("join", "invite")
            )
            if usable:
                return existing.room_id
            log.info("DM room with %s is no longer usable; creating a new one", user_id)

        data = await self.client.request(
            "POST",
            "/createRoom",
            json={
                "preset": "trusted_private_chat",
                "is_direct": True,
                "invite": [user_id],
                "name": "Role bot",
                "topic": "Login links for the role bot's web UI",
            },
            write=True,
        )
        room_id = str(data["room_id"])
        async with self.db.session() as s:
            await s.merge(DirectRoom(user_id=user_id, room_id=room_id))
            # The sync loop may have registered it before this row existed.
            await s.execute(delete(ObservedLevel).where(ObservedLevel.room_id == room_id))
            await s.execute(delete(Room).where(Room.room_id == room_id))
        if existing is not None and existing.room_id != room_id:
            with contextlib.suppress(MatrixError):
                await self.client.leave(existing.room_id)
        return room_id
