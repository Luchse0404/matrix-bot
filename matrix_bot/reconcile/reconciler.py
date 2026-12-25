"""The reconciler: the only component that changes power levels and membership.

Everything else just calls `mark_dirty()`. A single worker collects dirty rooms for a
short debounce window, loads one DB snapshot and applies at most one power-levels event
per room, plus the necessary bans, kicks and invites.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from matrix_bot.db import Database
from matrix_bot.db.models import AuditLog, Hierarchy
from matrix_bot.matrix.client import MatrixClient, MatrixError
from matrix_bot.matrix.state import Member, StateCache
from matrix_bot.reconcile.hierarchy import StateOp, find_imports, plan_tree
from matrix_bot.reconcile.plan import RoomPlan, Snapshot, plan_room
from matrix_bot.reconcile.snapshot import load_snapshot, load_tree

log = logging.getLogger(__name__)

ALL = "*"


class Reconciler:
    def __init__(
        self,
        db: Database,
        client: MatrixClient,
        cache: StateCache,
        *,
        max_level: int,
        debounce: float,
        sweep_interval: float,
    ) -> None:
        self.db = db
        self.client = client
        self.cache = cache
        self.max_level = max_level
        self.debounce = debounce
        self.sweep_interval = sweep_interval
        self._dirty: set[str] = set()
        self._force_invite: dict[str, set[str]] = {}
        self._wakeup = asyncio.Event()
        self._retry_scheduled: set[str] = set()
        self.ready = asyncio.Event()  # set once the initial sync has filled the cache

    # ---------------------------------------------------------------- public API

    def mark_dirty(self, room_ids: Iterable[str] | str) -> None:
        if isinstance(room_ids, str):
            room_ids = [room_ids]
        self._dirty.update(room_ids)
        if self._dirty:
            self._wakeup.set()

    @property
    def pending(self) -> set[str]:
        """Rooms waiting for the next reconcile batch ("*" means all)."""
        return set(self._dirty)

    async def on_rooms_changed(self, room_ids: set[str]) -> None:
        self.mark_dirty(room_ids)

    def mark_all(self) -> None:
        self.mark_dirty(ALL)

    def force_invite(self, user_id: str, room_ids: Iterable[str] | None = None) -> None:
        """Invite `user_id` even where they rejected an earlier invite (!reinvite)."""
        targets = list(room_ids) if room_ids is not None else [ALL]
        for room_id in targets:
            self._force_invite.setdefault(room_id, set()).add(user_id)
        self.mark_dirty(targets)

    def _retry_later(self, room_id: str, delay: float) -> None:
        if room_id in self._retry_scheduled:
            return
        self._retry_scheduled.add(room_id)

        def fire() -> None:
            self._retry_scheduled.discard(room_id)
            self.mark_dirty(room_id)

        asyncio.get_running_loop().call_later(delay + 1, fire)

    # ---------------------------------------------------------------- worker

    async def run(self) -> None:
        await self.ready.wait()
        self.mark_all()
        sweeper = asyncio.create_task(self._sweep_loop())
        try:
            while True:
                await self._wakeup.wait()
                await asyncio.sleep(self.debounce)  # collect more changes
                self._wakeup.clear()
                dirty, self._dirty = self._dirty, set()
                forced, self._force_invite = self._force_invite, {}
                try:
                    await self.reconcile(dirty, forced)
                except Exception:  # keep the bot alive; the batch is retried
                    log.exception("Reconcile batch failed; retrying in 30s")
                    self.mark_dirty(dirty)
                    for room_id, users in forced.items():
                        self._force_invite.setdefault(room_id, set()).update(users)
                    await asyncio.sleep(30)
        finally:
            sweeper.cancel()

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(self.sweep_interval)
            self.mark_all()

    async def reconcile(
        self, dirty: set[str], forced: dict[str, set[str]] | None = None
    ) -> list[RoomPlan]:
        forced = forced or {}
        snap = await load_snapshot(self.db, self.client.user_id, self.max_level)
        room_ids = set(snap.rooms) if ALL in dirty else dirty & set(snap.rooms)
        plans = []
        # The root space first: it's where people join and where bans matter most.
        for room_id in sorted(room_ids, key=lambda r: (r != snap.root_space_id, r)):
            state = self.cache.get(room_id)
            if state is None or state.membership(self.client.user_id) != "join":
                log.warning("Managed room %s: bot is not joined, skipping", room_id)
                continue
            force = frozenset(forced.get(room_id, set()) | forced.get(ALL, set()))
            plan = plan_room(snap.rooms[room_id], snap, state, force_invite=force)
            for warning in plan.warnings:
                log.warning("%s: %s", room_id, warning)
            if not plan.empty:
                await self.apply(plan, snap)
            plans.append(plan)
        await self.reconcile_tree()
        return plans

    async def reconcile_tree(self) -> list[StateOp]:
        """Keep space children/parents in line with the hierarchy table."""
        bot = self.client.user_id
        tree = await load_tree(self.db)
        for _ in range(10):  # imported subspaces can reveal more children
            imports = find_imports(tree, self.cache.get, bot)
            if not imports:
                break
            async with self.db.session() as s:
                for child, parent, position in imports:
                    s.add(Hierarchy(child_id=child, parent_id=parent, position=position))
                s.add(
                    AuditLog(
                        actor="system",
                        action="tree.import",
                        details={"rooms": [c for c, _, _ in imports]},
                    )
                )
            log.info("Imported %d existing space children into the tree", len(imports))
            tree = await load_tree(self.db)

        if renumbered := tree.renumbered():  # e.g. duplicate positions from older versions
            async with self.db.session() as s:
                for child, position in renumbered.items():
                    row = await s.get(Hierarchy, child)
                    if row is not None:
                        row.position = position
            tree = await load_tree(self.db)

        ops = plan_tree(tree, self.cache.get, bot)
        done = []
        for room_id, event_type, state_key, content in ops:
            try:
                await self.client.send_state(room_id, event_type, content, state_key)
            except MatrixError as e:
                if e.rate_limited:
                    self._retry_later(room_id, (e.retry_after_ms or 60_000) / 1000)
                else:
                    log.warning("%s: %s %s failed: %s", room_id, event_type, state_key, e)
                continue
            # Optimistic cache update, like the room plans.
            self.cache.room(room_id).apply(
                {"type": event_type, "state_key": state_key, "sender": bot, "content": content}
            )
            done.append(
                f"{event_type} {'removed' if not content else 'set'} {state_key} in {room_id}"
            )
        if done:
            log.info("Space hierarchy: %d changes", len(done))
            async with self.db.session() as s:
                s.add(AuditLog(actor="system", action="tree.reconcile", details={"changes": done}))
        return ops

    # ---------------------------------------------------------------- executor

    async def apply(self, plan: RoomPlan, snap: Snapshot) -> None:
        room_id = plan.room_id
        state = self.cache.room(room_id)
        bot = self.client.user_id
        done: dict[str, list[str]] = {}

        async def attempt(kind: str, target: str, coro) -> bool:  # type: ignore[no-untyped-def]
            try:
                await coro
            except MatrixError as e:
                if e.rate_limited:
                    delay = (e.retry_after_ms or 60_000) / 1000
                    log.info(
                        "%s: %s %s deferred %.0fs (rate limited)", room_id, kind, target, delay
                    )
                    self._retry_later(room_id, delay)
                else:
                    log.warning("%s: %s %s failed: %s", room_id, kind, target, e)
                return False
            done.setdefault(kind, []).append(target)
            return True

        if plan.power_levels is not None and await attempt(
            "power_levels",
            "",
            self.client.send_state(room_id, "m.room.power_levels", plan.power_levels),
        ):
            state.power_levels = plan.power_levels

        # Optimistic cache updates, so a reconcile before the sync echo doesn't repeat work.
        for user_id in plan.unbans:
            if await attempt("unban", user_id, self.client.unban(room_id, user_id)):
                state.members[user_id] = Member("leave", bot, "ban")
        for user_id, reason in plan.bans:
            if await attempt("ban", user_id, self.client.ban(room_id, user_id, reason)):
                state.members[user_id] = Member("ban", bot, state.membership(user_id))
        for user_id, reason in plan.kicks:
            if await attempt("kick", user_id, self.client.kick(room_id, user_id, reason)):
                state.members[user_id] = Member("leave", bot, state.membership(user_id))
        for user_id in plan.invites:
            if await attempt("invite", user_id, self.client.invite(room_id, user_id)):
                state.members[user_id] = Member("invite", bot, state.membership(user_id))

        if done:
            log.info(
                "%s: %s",
                room_id,
                ", ".join(f"{k} {len(v) or 1}" for k, v in done.items()),
            )
            async with self.db.session() as s:
                s.add(
                    AuditLog(
                        actor="system",
                        action="reconcile",
                        details={
                            "room_id": room_id,
                            **{k: (True if k == "power_levels" else v) for k, v in done.items()},
                        },
                    )
                )
