"""Delete commands from the help room some time after they were sent.

Pending deletions are stored in the database, so they survive a restart. The delay is
read when deleting, so changing it in the web UI also applies to messages already sent.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime

from sqlalchemy import delete, select

from matrix_bot.db import Database
from matrix_bot.db.base import utcnow
from matrix_bot.db.models import PendingDeletion
from matrix_bot.matrix.client import MatrixClient, MatrixError
from matrix_bot.services import Services

log = logging.getLogger(__name__)


class MessageCleanup:
    def __init__(
        self,
        db: Database,
        client: MatrixClient,
        services: Services,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.db = db
        self.client = client
        self.services = services
        self.clock = clock

    async def schedule(self, room_id: str, event_id: str) -> None:
        if not event_id or not await self.services.help_delete_after():
            return
        async with self.db.session() as s:
            await s.merge(PendingDeletion(event_id=event_id, room_id=room_id, sent_at=self.clock()))

    async def run_once(self) -> int:
        """Delete everything that is due. Returns the number of deleted messages."""
        delay = await self.services.help_delete_after()
        if not delay:  # switched off: keep what's there
            async with self.db.session() as s:
                await s.execute(delete(PendingDeletion))
            return 0
        async with self.db.session() as s:
            due = (
                await s.scalars(
                    select(PendingDeletion)
                    .where(PendingDeletion.sent_at <= self.clock() - delay)
                    .order_by(PendingDeletion.sent_at)
                )
            ).all()
        deleted = 0
        for row in due:
            try:
                await self.client.redact(row.room_id, row.event_id)
                deleted += 1
            except MatrixError as e:
                if e.rate_limited or e.status >= 500:
                    break  # try again on the next run
                log.warning("Can't delete a message in %s: %s", row.room_id, e)
            async with self.db.session() as s:
                await s.execute(
                    delete(PendingDeletion).where(PendingDeletion.event_id == row.event_id)
                )
        return deleted
