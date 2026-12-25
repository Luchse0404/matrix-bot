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

DM_NAME = "Role bot"


class DirectMessages:
    def __init__(
        self, client: MatrixClient, db: Database, cache: StateCache, *, ready_timeout: float = 20.0
    ) -> None:
        self.ready_timeout = ready_timeout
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

    async def _fetch(self, room_id: str) -> RoomState | None:
        """The room's state from the server, or None if the bot isn't in it any more.

        Other errors are raised: a homeserver hiccup must not look like a missing room,
        or the user would get a second chat.
        """
        try:
            events = await self.client.get_state(room_id)
        except MatrixError as e:
            if e.status in (403, 404):
                return None
            raise
        return self.cache.replace(room_id, events)

    async def _usable(self, room_id: str, user_id: str) -> bool:
        state = self.cache.get(room_id)
        if state is None or not _read_only_for(state, user_id):
            state = await self._fetch(room_id)  # never replace a room based on memory alone
        return (
            state is not None
            and state.membership(self.client.user_id) == "join"
            and _read_only_for(state, user_id)
        )

    async def _find_room(self, user_id: str) -> str | None:
        """An existing chat with the user, e.g. after the database was lost."""
        for _ in range(int(self.ready_timeout / 0.25)):
            if self.cache.complete:
                break
            await asyncio.sleep(0.25)  # right after a start
        else:
            raise MatrixConnectionError("not all rooms are known yet")
        found = [
            room_id
            for room_id, state in self.cache.rooms.items()
            if dm_partner(state, self.client.user_id) == user_id
        ]
        # Prefer the one the user is in.
        rank = {"join": 0, "invite": 1}
        found.sort(key=lambda r: (rank.get(self.cache.rooms[r].membership(user_id) or "", 2), r))
        for room_id in found:
            if await self._usable(room_id, user_id):
                return room_id
        return None

    async def _remember(self, user_id: str, room_id: str) -> None:
        async with self.db.session() as s:
            await s.merge(DirectRoom(user_id=user_id, room_id=room_id))
            # The sync loop may have registered it before this row existed.
            await s.execute(delete(ObservedLevel).where(ObservedLevel.room_id == room_id))
            await s.execute(delete(Room).where(Room.room_id == room_id))

    async def _room_for(self, user_id: str) -> str:
        async with self.db.session() as s:
            existing = await s.get(DirectRoom, user_id)
        room_id: str | None = existing.room_id if existing is not None else None
        if room_id is None or not await self._usable(room_id, user_id):
            room_id = await self._find_room(user_id)
            if room_id is not None:
                log.info("Using the existing DM room %s with %s", room_id, user_id)
                await self._remember(user_id, room_id)
        if room_id is not None:
            state = self.cache.get(room_id)
            if state is None or state.membership(user_id) not in ("join", "invite"):
                # They left or declined. Reuse the room, so nobody can make the bot
                # create one room after another.
                await self.client.invite(room_id, user_id)
            return room_id

        log.info("Creating a DM room with %s", user_id)
        room_id = await self.client.create_room(
            {
                "preset": "private_chat",  # "trusted" would give the user the bot's level
                "is_direct": True,
                "invite": [user_id],
                "name": DM_NAME,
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
        await self._remember(user_id, room_id)
        if existing is not None and existing.room_id != room_id:
            with contextlib.suppress(MatrixError):
                await self.client.leave(existing.room_id)
        return room_id


def _read_only_for(state: RoomState, user_id: str) -> bool:
    return state.user_level(user_id) < state.pl_value("events_default")


def dm_partner(state: RoomState, bot: str) -> str | None:
    """The user, if this is one of the bot's own read-only chats with exactly one user."""
    others = set(state.members) - {bot}
    if state.creator != bot or state.name != DM_NAME or state.is_space or len(others) != 1:
        return None
    user_id = others.pop()
    return user_id if _read_only_for(state, user_id) else None
