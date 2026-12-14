"""Web UI / HTTP API. Phase 1 only exposes a health check."""

from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy import text

from matrix_bot import __version__
from matrix_bot.db import Database


def create_app(db: Database) -> FastAPI:
    app = FastAPI(title="matrix-bot", version=__version__, docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        async with db.session() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ok", "version": __version__}

    return app
