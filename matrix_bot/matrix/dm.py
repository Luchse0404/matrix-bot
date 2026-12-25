"""Direct messages from the bot to a user (login links, replies to help room commands).

The user can read these rooms but not write in them: only the bot has the level needed
to send anything. So nobody can flood the room, and no commands arrive there.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from sqlalchemy import delete, select

from matrix_bot.db import Database
from matrix_bot.db.models import DirectRoom, ObservedLevel, Room
from matrix_bot.matrix.client import MatrixClient, MatrixConnectionError, MatrixError
from matrix_bot.matrix.state import RoomState, StateCache

log = logging.getLogger(__name__)


class DirectMessages:
    def __init__(self, client: MatrixClient, db: Database, cache: StateCache) -> None:
        self.client = client
        self.db = db
        self.cache = cache
        self._tasks: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()  # never create two rooms for the same user

    async def send(self, user_id: str, text: str) -> None:
        async with self._lock:
            room_id = await self._room_for(user_id)
        await self.client.send_notice(room_id, text)

    def send_soon(self, user_id: str, text: str) -> None:
        """Send in the background; failing is fine and only logged."""
        task = asyncio.create_task(self._try_send(user_id, text))
        self._tasks.add(task)  # keep a reference until it's done
        task.add_done_callback(self._tasks.discard)

    async def _try_send(self, user_id: str, text: str) -> None:
        try:
            await self.send(user_id, text)
        except (MatrixError, MatrixConnectionError) as e:
            log.warning("Couldn't send a direct message to %s: %s", user_id, e)
        except Exception:
            log.exception("Sending a direct message to %s failed", user_id)

    async def is_direct(self, room_id: str) -> bool:
        async with self.db.session() as s:
            row = await s.scalar(select(DirectRoom.user_id).where(DirectRoom.room_id == room_id))
        return row is not None

    async def _state(self, room_id: str) -> RoomState | None:
        state = self.cache.get(room_id)
        if state is None:  # just created, or not synced yet
            try:
                events = await self.client.get_state(room_id)
            except MatrixError:
                return None  # the bot isn't in the room any more
            state = RoomState(room_id)
            for event in events:
                state.apply(event)
        return state if state.membership(self.client.user_id) == "join" else None

    async def _room_for(self, user_id: str) -> str:
        async with self.db.session() as s:
            existing = await s.get(DirectRoom, user_id)
        if existing is not None:
            state = await self._state(existing.room_id)
            if state is not None and _read_only_for(state, user_id):
                if state.membership(user_id) not in ("join", "invite"):
                    # They left or declined. Reuse the room, so nobody can make the bot
                    # create one room after another.
                    await self.client.invite(existing.room_id, user_id)
                return existing.room_id
            log.info("Replacing the DM room with %s by one they can't write in", user_id)

        room_id = await self.client.create_room(
            {
                "preset": "private_chat",  # "trusted" would give the user the bot's level
                "is_direct": True,
                "invite": [user_id],
                "name": "Role bot",
                "topic": "Replies and login links from the role bot. You can't write here; "
                "send commands in the help room.",
                "power_level_content_override": {
                    "users_default": 0,
                    "events_default": 100,
                    "state_default": 100,
                    "invite": 100,
                    "events": {},
                },
            }
        )
        async with self.db.session() as s:
            await s.merge(DirectRoom(user_id=user_id, room_id=room_id))
            # The sync loop may have registered it before this row existed.
            await s.execute(delete(ObservedLevel).where(ObservedLevel.room_id == room_id))
            await s.execute(delete(Room).where(Room.room_id == room_id))
        if existing is not None and existing.room_id != room_id:
            with contextlib.suppress(MatrixError):
                await self.client.leave(existing.room_id)
        return room_id


def _read_only_for(state: RoomState, user_id: str) -> bool:
    return state.user_level(user_id) < state.pl_value("events_default")
