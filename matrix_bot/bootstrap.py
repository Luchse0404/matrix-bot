"""One-off setup steps run at startup."""

from __future__ import annotations

import logging

from matrix_bot.db import Database
from matrix_bot.db.models import AuditLog, Controller

log = logging.getLogger(__name__)


async def seed_controllers(db: Database, user_ids: list[str]) -> list[str]:
    """Add BOT_INITIAL_CONTROLLERS that aren't in the database yet. Never removes any."""
    added: list[str] = []
    async with db.session() as session:
        for user_id in user_ids:
            if await session.get(Controller, user_id) is None:
                session.add(Controller(user_id=user_id, added_by="config"))
                session.add(
                    AuditLog(
                        actor="system",
                        action="controller.add",
                        details={"user_id": user_id, "source": "BOT_INITIAL_CONTROLLERS"},
                    )
                )
                added.append(user_id)
    if added:
        log.info("Added initial controllers: %s", ", ".join(added))
    return added
