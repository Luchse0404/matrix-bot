"""Entry point: `python -m matrix_bot` or `matrix-bot`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from datetime import timedelta

import uvicorn
from pydantic import ValidationError

from matrix_bot import __version__
from matrix_bot.bootstrap import seed_controllers
from matrix_bot.cleanup import MessageCleanup
from matrix_bot.commands.builtin import build_registry
from matrix_bot.commands.dispatcher import Dispatcher
from matrix_bot.commands.framework import BangSyntax
from matrix_bot.config import Settings
from matrix_bot.db import Database
from matrix_bot.lifecycle import Lifecycle, ensure_default_role
from matrix_bot.matrix.auth import LoginError, ensure_login
from matrix_bot.matrix.client import MatrixClient, RateLimiter
from matrix_bot.matrix.dm import DirectMessages
from matrix_bot.matrix.state import StateCache
from matrix_bot.matrix.sync import SyncLoop
from matrix_bot.reconcile.reconciler import Reconciler
from matrix_bot.services import Services
from matrix_bot.web.app import WebDeps, create_app
from matrix_bot.web.auth import Auth

log = logging.getLogger("matrix_bot")


async def run(settings: Settings) -> None:
    db = Database(settings.database_url, settings.sync_database_url)
    client = MatrixClient(
        settings.matrix_homeserver,
        settings.matrix_user_id,
        limiter=RateLimiter(settings.write_rate_per_second, settings.write_burst),
    )
    try:
        await seed_controllers(db, settings.initial_controllers)
        await ensure_default_role(db)
        await ensure_login(client, db, settings)

        cache = StateCache()
        reconciler = Reconciler(
            db,
            client,
            cache,
            max_level=settings.max_power_level,
            debounce=settings.reconcile_debounce_seconds,
            sweep_interval=settings.full_sweep_minutes * 60,
        )
        sync = SyncLoop(
            client,
            cache,
            db,
            timeout_ms=settings.sync_timeout_seconds * 1000,
            on_ready=reconciler.ready.set,
        )
        lifecycle = Lifecycle(
            db,
            cache,
            bot_id=settings.matrix_user_id,
            grace=timedelta(days=settings.grace_days),
            on_dirty=reconciler.mark_all,
        )
        # Order matters: the lifecycle updates users before the reconciler looks.
        sync.add_change_listener(lifecycle.on_rooms_changed)
        sync.add_change_listener(reconciler.on_rooms_changed)

        dms = DirectMessages(client, db, cache)
        services = Services(
            db,
            cache,
            reconciler,
            client,
            bot_id=settings.matrix_user_id,
            max_level=settings.max_power_level,
            grace=timedelta(days=settings.grace_days),
            creator=client,
            new_room_version=settings.new_room_version,
            on_root_set=lifecycle.sync_root,
            notify=dms.send_soon,
        )
        syntax = BangSyntax()
        cleanup = MessageCleanup(db, client, services)
        dispatcher = Dispatcher(
            build_registry(services, syntax), syntax, services, client, dms, cleanup
        )
        sync.add_listener(dispatcher.on_event)

        auth = Auth(
            db,
            dms,
            base_url=settings.web_base_url,
            session_days=settings.session_days,
            link_minutes=settings.login_link_minutes,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(
                    WebDeps(
                        db=db,
                        services=services,
                        auth=auth,
                        cookie_secure=settings.cookie_secure,
                        session_days=settings.session_days,
                    )
                ),
                host=settings.web_host,
                port=settings.web_port,
                log_level=settings.log_level.lower(),
                proxy_headers=True,
            )
        )
        async with asyncio.TaskGroup() as tg:
            tg.create_task(server.serve())
            tg.create_task(sync.run())
            tg.create_task(reconciler.run())
            tg.create_task(lifecycle.run())
            tg.create_task(_every(3600, auth.cleanup))
            tg.create_task(_every(30, cleanup.run_once))
    finally:
        await client.close()
        await db.close()


async def _every(seconds: float, job) -> None:  # type: ignore[no-untyped-def]
    while True:
        try:
            await job()
        except Exception:
            log.exception("Periodic job %s failed", getattr(job, "__name__", job))
        await asyncio.sleep(seconds)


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
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.info(
        "matrix-bot %s starting (homeserver %s, bot %s)",
        __version__,
        settings.matrix_homeserver,
        settings.matrix_user_id,
    )

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    Database(settings.database_url, settings.sync_database_url).migrate()

    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(run(settings))
    except* LoginError as eg:
        for e in eg.exceptions:
            log.error("%s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
