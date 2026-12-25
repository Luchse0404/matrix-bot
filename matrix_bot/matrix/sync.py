"""The /sync loop: keeps the StateCache current and dispatches events in order.

On startup it does one full sync (no `since` token), which yields the complete state of
every joined room. Timeline events from that first sync are passed to listeners with
`initial=True`, so command handlers can ignore messages sent while the bot was offline.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import (
    AuditLog,
    Controller,
    DirectRoom,
    Hierarchy,
    ObservedLevel,
    Room,
    RoomRole,
    Setting,
)
from matrix_bot.matrix.client import MatrixClient, MatrixConnectionError, MatrixError
from matrix_bot.matrix.dm import dm_partner
from matrix_bot.matrix.state import StateCache

log = logging.getLogger(__name__)

JSON = dict[str, Any]
EventListener = Callable[[str, JSON, bool], Awaitable[None]]
ChangeListener = Callable[[set[str]], Awaitable[None]]

# Seconds. Synapse sends no event at all when a server admin deletes a room.
CHECK_ROOMS_EVERY = 60.0

SYNC_FILTER: JSON = {
    "presence": {"types": []},
    "account_data": {"types": []},
    "room": {
        "ephemeral": {"types": []},
        "account_data": {"types": []},
        "state": {"lazy_load_members": False},
        "timeline": {"limit": 50},
    },
}


@dataclass
class SyncResult:
    """What one /sync response changed. Used for dirty-marking and DB updates."""

    changed_rooms: set[str] = field(default_factory=set)
    power_level_rooms: set[str] = field(default_factory=set)
    new_rooms: set[str] = field(default_factory=set)
    left_rooms: set[str] = field(default_factory=set)
    invites: list[tuple[str, str]] = field(default_factory=list)  # (room_id, inviter)


class SyncLoop:
    def __init__(
        self,
        client: MatrixClient,
        cache: StateCache,
        db: Database,
        *,
        timeout_ms: int = 30_000,
        on_ready: Callable[[], None] | None = None,
    ) -> None:
        self.client = client
        self.cache = cache
        self.db = db
        self.timeout_ms = timeout_ms
        self.on_ready = on_ready
        self.listeners: list[EventListener] = []
        # Called, in order, with the rooms whose tracked state changed.
        self.change_listeners: list[ChangeListener] = []
        self.next_batch: str | None = None
        self._rooms_checked = 0.0

    def add_listener(self, listener: EventListener) -> None:
        self.listeners.append(listener)

    def add_change_listener(self, listener: ChangeListener) -> None:
        self.change_listeners.append(listener)

    async def _changed(self, room_ids: set[str]) -> None:
        if not room_ids:
            return
        for listener in self.change_listeners:
            try:
                await listener(room_ids)
            except Exception:
                log.exception("Change listener failed")

    async def run(self) -> None:
        filter_id = await self.client.create_filter(SYNC_FILTER)
        backoff = 1.0
        while True:
            try:
                data = await self.client.sync(self.next_batch, filter_id, self.timeout_ms)
            except (MatrixConnectionError, MatrixError) as e:
                if isinstance(e, MatrixError) and e.errcode == "M_UNKNOWN_TOKEN":
                    raise
                log.warning("Sync failed (%s); retrying in %.0fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1.0
            initial = self.next_batch is None
            result = await self.handle(data, initial=initial)
            self.next_batch = data.get("next_batch")
            if initial:
                # Homeservers may serve a cached (slightly stale) initial sync, e.g. after a
                # quick restart. Managed rooms are re-read directly so we start from truth.
                await self.refresh(await self._managed_room_ids())
                log.info("Initial sync done: %d joined rooms", len(self.cache.rooms))
            overdue = time.monotonic() - self._rooms_checked > CHECK_ROOMS_EVERY
            if initial or result.left_rooms or overdue:
                try:
                    await self.check_joined_rooms()
                except (MatrixConnectionError, MatrixError) as e:
                    log.warning("Can't read the list of joined rooms: %s", e)
            if initial and self.on_ready:
                self.on_ready()

    # ---------------------------------------------------------------- processing

    async def handle(self, data: JSON, *, initial: bool) -> SyncResult:
        result = self.process(data, initial=initial)
        await self._persist(result)
        await self._handle_invites(result.invites)
        for room_id, event in self._iter_events(data):
            for listener in self.listeners:
                try:
                    await listener(room_id, event, initial)
                except Exception:
                    log.exception("Listener failed on %s in %s", event.get("type"), room_id)
        await self._changed(result.changed_rooms)
        return result

    def process(self, data: JSON, *, initial: bool) -> SyncResult:
        """Apply a /sync response to the cache (synchronous, in event order)."""
        result = SyncResult()
        rooms = data.get("rooms") or {}

        for room_id, room in (rooms.get("join") or {}).items():
            if initial or self.cache.get(room_id) is None:
                result.new_rooms.add(room_id)
                if initial:
                    self.cache.forget(room_id)
            state = self.cache.room(room_id)
            events = (room.get("state") or {}).get("events") or []
            events = events + ((room.get("timeline") or {}).get("events") or [])
            for event in events:
                changed = state.apply(event)
                if changed:
                    result.changed_rooms.add(room_id)
                    if changed == "m.room.power_levels":
                        result.power_level_rooms.add(room_id)
            if room_id in result.new_rooms:
                result.changed_rooms.add(room_id)
                result.power_level_rooms.add(room_id)

        for room_id, room in (rooms.get("invite") or {}).items():
            for event in (room.get("invite_state") or {}).get("events") or []:
                if (
                    event.get("type") == "m.room.member"
                    and event.get("state_key") == self.client.user_id
                    and (event.get("content") or {}).get("membership") == "invite"
                ):
                    result.invites.append((room_id, str(event.get("sender", ""))))
                    break

        for room_id in rooms.get("leave") or {}:
            if self.cache.get(room_id) is not None:
                log.warning("Bot is no longer in %s", room_id)
            self.cache.forget(room_id)
            result.left_rooms.add(room_id)
        return result

    @staticmethod
    def _iter_events(data: JSON):  # type: ignore[no-untyped-def]
        for room_id, room in ((data.get("rooms") or {}).get("join") or {}).items():
            for event in (room.get("timeline") or {}).get("events") or []:
                yield room_id, event

    async def _persist(self, result: SyncResult) -> None:
        """Register newly joined rooms and store observed power levels."""
        if not (result.new_rooms or result.changed_rooms):
            return
        async with self.db.session() as s:
            # DM rooms (login links) are not community rooms.
            direct = set((await s.scalars(select(DirectRoom.room_id))).all())
            # Also those missing from the database, e.g. after it was lost.
            for room_id in result.changed_rooms:
                state = self.cache.get(room_id)
                if state is not None and dm_partner(state, self.client.user_id):
                    direct.add(room_id)
            known = {
                r.room_id: r
                for r in (
                    await s.scalars(select(Room).where(Room.room_id.in_(result.changed_rooms)))
                ).all()
            }
            for room_id in sorted(result.changed_rooms - direct):
                state = self.cache.get(room_id)
                if state is None:
                    continue
                room = known.get(room_id)
                if room is None:
                    room = Room(room_id=room_id, managed=False)
                    s.add(room)
                    log.info("Registered room %s (%s), unmanaged", room_id, state.name or "")
                room.name = state.name
                room.is_space = state.is_space

            await s.flush()
            now = utcnow()
            for room_id in sorted(result.power_level_rooms - direct):
                state = self.cache.get(room_id)
                if state is None:
                    continue
                await s.execute(delete(ObservedLevel).where(ObservedLevel.room_id == room_id))
                users = state.power_levels.get("users") or {}
                for user_id in users:
                    s.add(
                        ObservedLevel(
                            room_id=room_id,
                            user_id=user_id,
                            power_level=state.user_level(user_id),
                            seen_at=now,
                        )
                    )

    async def check_joined_rooms(self) -> list[str]:
        """Compare the known rooms with the ones the bot is really in.

        Catches rooms it was removed from (also while offline, or when a server admin
        deleted the room). Rooms without any setup are dropped from the database; the
        others are kept, so an accidental kick doesn't lose their roles.
        Returns the dropped rooms.
        """
        # Read before asking the server: a room added in between must not look abandoned.
        cached = set(self.cache.rooms)
        async with self.db.session() as s:
            known = set((await s.scalars(select(Room.room_id))).all())
        joined = await self.client.joined_rooms()
        self._rooms_checked = time.monotonic()
        for room_id in cached - joined:
            self.cache.forget(room_id)
        await self.refresh(sorted(joined - cached))
        self.cache.complete = True

        dropped = []
        async with self.db.session() as s:
            in_use = set((await s.scalars(select(Setting.value))).all())
            in_use |= set((await s.scalars(select(RoomRole.room_id))).all())
            for row in (await s.scalars(select(Hierarchy))).all():
                if row.parent_id:
                    in_use |= {row.child_id, row.parent_id}
            for room_id in sorted(known - joined - in_use):
                room = await s.get(Room, room_id)
                if room is None or room.managed or room.template_id is not None:
                    continue
                await s.delete(room)
                s.add(
                    AuditLog(
                        actor="system",
                        action="room.dropped",
                        details={"room_id": room_id, "name": room.name},
                    )
                )
                dropped.append(room_id)
        if dropped:
            log.info("Dropped %d rooms the bot is no longer in", len(dropped))
        return dropped

    async def refresh(self, room_ids: list[str]) -> None:
        """Replace cached state with a fresh GET /state for each room."""
        result = SyncResult()
        for room_id in room_ids:
            try:
                events = await self.client.get_state(room_id)
            except MatrixError as e:
                log.warning("Can't read state of %s: %s", room_id, e)
                continue
            self.cache.replace(room_id, events)
            result.changed_rooms.add(room_id)
            result.power_level_rooms.add(room_id)
        await self._persist(result)
        await self._changed(result.changed_rooms)

    async def _managed_room_ids(self) -> list[str]:
        async with self.db.session() as s:
            return list((await s.scalars(select(Room.room_id).where(Room.managed.is_(True)))).all())

    async def _handle_invites(self, invites: list[tuple[str, str]]) -> None:
        """Join rooms a controller invited the bot to; reject everyone else's invites."""
        if not invites:
            return
        async with self.db.session() as s:
            controllers = set((await s.scalars(select(Controller.user_id))).all())
            # Rooms the bot has been in. For these, "rejecting" an invite would really be
            # leaving the room, if the invite is stale (homeservers can serve a cached
            # sync after a restart) and its sender is no longer an admin.
            registered = set((await s.scalars(select(Room.room_id))).all())
            registered |= set((await s.scalars(select(DirectRoom.room_id))).all())
        for room_id, inviter in invites:
            known = self.cache.get(room_id)
            if known is not None and known.membership(self.client.user_id) == "join":
                continue  # stale invite from a cached sync response
            if inviter not in controllers and room_id in registered:
                log.warning(
                    "Ignoring invite to known room %s from %s; not leaving it", room_id, inviter
                )
                continue
            try:
                if inviter in controllers:
                    log.info("Joining %s (invited by controller %s)", room_id, inviter)
                    await self.client.join(room_id)
                    await self.refresh([room_id])
                else:
                    log.info("Rejecting invite to %s from %s", room_id, inviter)
                    await self.client.leave(room_id)
            except MatrixError as e:
                log.warning("Handling invite to %s failed: %s", room_id, e)
