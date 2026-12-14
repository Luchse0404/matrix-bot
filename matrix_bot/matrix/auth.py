"""Log the bot in with a configured access token, a stored token, or its password."""

from __future__ import annotations

import logging

from matrix_bot.config import Settings
from matrix_bot.db import Database
from matrix_bot.db.models import Setting
from matrix_bot.matrix.client import MatrixClient, MatrixError

log = logging.getLogger(__name__)

TOKEN_KEY = "matrix_access_token"
DEVICE_KEY = "matrix_device_id"


class LoginError(Exception):
    pass


async def ensure_login(client: MatrixClient, db: Database, settings: Settings) -> None:
    if settings.matrix_access_token:
        client.access_token = settings.matrix_access_token
        await _check_identity(client)
        return

    async with db.session() as s:
        token = await s.get(Setting, TOKEN_KEY)
        device = await s.get(Setting, DEVICE_KEY)
    device_id = device.value if device else None

    if token:
        client.access_token = token.value
        try:
            await _check_identity(client)
            log.info("Logged in with stored access token (device %s)", device_id)
            return
        except MatrixError as e:
            if e.errcode != "M_UNKNOWN_TOKEN":
                raise
            log.warning("Stored access token is no longer valid; logging in again")

    assert settings.matrix_password  # guaranteed by Settings validation
    try:
        data = await client.login_password(settings.matrix_password, device_id)
    except MatrixError as e:
        raise LoginError(f"Password login failed: {e}") from e
    await _check_identity(client)
    async with db.session() as s:
        await s.merge(Setting(key=TOKEN_KEY, value=data["access_token"]))
        await s.merge(Setting(key=DEVICE_KEY, value=str(data.get("device_id", ""))))
    log.info("Logged in with password (device %s); token stored", data.get("device_id"))


async def _check_identity(client: MatrixClient) -> None:
    who = await client.whoami()
    if who.get("user_id") != client.user_id:
        raise LoginError(
            f"Access token belongs to {who.get('user_id')}, not MATRIX_USER_ID {client.user_id}"
        )
