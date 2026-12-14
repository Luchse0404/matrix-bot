"""Entry point: `python -m matrix_bot` or `matrix-bot`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys

import uvicorn
from pydantic import ValidationError

from matrix_bot import __version__
from matrix_bot.bootstrap import seed_controllers
from matrix_bot.config import Settings
from matrix_bot.db import Database
from matrix_bot.web.app import create_app

log = logging.getLogger("matrix_bot")


async def run(settings: Settings) -> None:
    db = Database(settings.database_url, settings.sync_database_url)
    try:
        await seed_controllers(db, settings.initial_controllers)

        server = uvicorn.Server(
            uvicorn.Config(
                create_app(db),
                host=settings.web_host,
                port=settings.web_port,
                log_level=settings.log_level.lower(),
                proxy_headers=True,
            )
        )
        # Later phases add the Matrix sync loop and reconciler as sibling tasks here.
        async with asyncio.TaskGroup() as tg:
            tg.create_task(server.serve())
    finally:
        await db.close()


def main() -> None:
    try:
        settings = Settings()  # type: ignore[call-arg]
    except ValidationError as e:
        print(f"Configuration error:\n{e}", file=sys.stderr)
        sys.exit(2)

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    log.info(
        "matrix-bot %s starting (homeserver %s, bot %s)",
        __version__,
        settings.matrix_homeserver,
        settings.matrix_user_id,
    )

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    Database(settings.database_url, settings.sync_database_url).migrate()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run(settings))


if __name__ == "__main__":
    main()
