from __future__ import annotations

import pytest

from matrix_bot.db import Database


@pytest.fixture
async def db(tmp_path):
    path = tmp_path / "test.db"
    database = Database(f"sqlite+aiosqlite:///{path}", f"sqlite:///{path}")
    database.migrate()
    yield database
    await database.close()
