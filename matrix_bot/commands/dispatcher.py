"""Turns incoming messages into command calls and sends the replies.

Rules:
- The command room accepts admin commands from admins; others are ignored silently.
- The help room accepts public commands from everyone. The bot answers by direct
  message, marks the command with a check mark and deletes it after a while.
- The bot's direct message rooms accept no commands at all.
- Any room accepts `!setup` from admins, so the first command room can be chosen.
- Users who aren't admins get a limited number of commands per minute.
- Every command is recorded in the audit log.
- Messages from the initial sync (sent while the bot was offline), edits and the bot's
  own messages are ignored.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from matrix_bot.cleanup import MessageCleanup
from matrix_bot.commands.framework import CommandSyntax, Context, Registry, UsageError, Where
from matrix_bot.matrix.client import MatrixClient, MatrixConnectionError, MatrixError
from matrix_bot.matrix.dm import DirectMessages
from matrix_bot.reconcile.snapshot import COMMAND_ROOM_KEY, HELP_ROOM_KEY
from matrix_bot.services import ServiceError, Services

log = logging.getLogger(__name__)

DONE = "✅"
MAX_COMMANDS, PER_SECONDS = 5, 60.0  # for users who aren't admins


class Dispatcher:
    def __init__(
        self,
        registry: Registry,
        syntax: CommandSyntax,
        services: Services,
        client: MatrixClient,
        dms: DirectMessages,
        cleanup: MessageCleanup,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.registry = registry
        self.syntax = syntax
        self.services = services
        self.client = client
        self.dms = dms
        self.cleanup = cleanup
        self._monotonic = monotonic
        self._recent: dict[str, deque[float]] = {}

    async def on_event(self, room_id: str, event: dict[str, Any], initial: bool) -> None:
        if initial or event.get("type") != "m.room.message":
            return
        sender = str(event.get("sender", ""))
        if sender == self.client.user_id:
            return
        content = event.get("content") or {}
        if content.get("msgtype") != "m.text" or not isinstance(content.get("body"), str):
            return
        if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
            return  # edits
        tokens = self.syntax.tokenize(_strip_reply_fallback(content["body"]))
        if not tokens:
            return

        event_id = str(event.get("event_id", ""))
        in_help_room = room_id == await self.services.get_setting(HELP_ROOM_KEY)
        reply = await self.handle(room_id, sender, event_id, tokens)
        if not reply:
            return
        try:
            if in_help_room:
                await self._reply_privately(room_id, sender, event_id, reply)
            else:
                await self.client.send_notice(room_id, reply, reply_to=event_id)
        except (MatrixError, MatrixConnectionError) as e:
            log.warning("Couldn't reply in %s: %s", room_id, e)

    async def _reply_privately(self, room_id: str, sender: str, event_id: str, reply: str) -> None:
        await self.cleanup.schedule(room_id, event_id)
        try:
            await self.dms.send(sender, reply)
        except (MatrixError, MatrixConnectionError) as e:
            log.warning("Couldn't send a direct message to %s: %s", sender, e)
            notice = await self.client.send_notice(
                room_id,
                "I couldn't send you a direct message. Please try again in a few minutes.",
                reply_to=event_id,
            )
            await self.cleanup.schedule(room_id, notice)
            return
        await self.client.react(room_id, event_id, DONE)

    def _too_many(self, sender: str) -> bool:
        now = self._monotonic()
        for user in [u for u, times in self._recent.items() if now - times[-1] >= PER_SECONDS]:
            del self._recent[user]
        times = self._recent.setdefault(sender, deque(maxlen=MAX_COMMANDS))
        if len(times) == MAX_COMMANDS and now - times[0] < PER_SECONDS:
            return True
        times.append(now)
        return False

    async def handle(self, room_id: str, sender: str, event_id: str, tokens: list[str]) -> str:
        """Run a command; returns the reply text ("" = stay silent)."""
        if await self.dms.is_direct(room_id):
            return ""
        command_room = await self.services.get_setting(COMMAND_ROOM_KEY)
        help_room = await self.services.get_setting(HELP_ROOM_KEY)
        is_admin = await self.services.is_admin(sender)

        if room_id in (command_room, help_room) and not is_admin and self._too_many(sender):
            log.warning("Ignoring commands from %s: too many", sender)
            return ""

        async def record(result: str) -> None:
            await self.services.log_command(sender, room_id, " ".join(tokens), result)

        if room_id == command_room:
            if not is_admin:
                await record("not an admin")
                return ""
            where = Where.COMMAND_ROOM | Where.ANY_ROOM
        elif room_id == help_room:
            where = Where.HELP_ROOM | (Where.ANY_ROOM if is_admin else Where(0))
        elif is_admin:
            where = Where.ANY_ROOM
        else:
            return ""

        match = self.registry.match(tokens, where)
        if match is None:
            if where & (Where.COMMAND_ROOM | Where.HELP_ROOM):
                await record("unknown command")
                return f"Unknown command '{tokens[0]}'. Send !help for a list."
            return ""  # stay quiet in ordinary rooms
        command, rest = match
        ctx = Context(
            sender=sender, room_id=room_id, event_id=event_id, is_admin=is_admin, where=where
        )
        try:
            args = command.bind(rest)
            reply = await command.handler(ctx, args)
        except UsageError as e:
            await record("wrong usage")
            return f"Usage: {self.syntax.render(command)} ({e})"
        except ServiceError as e:
            await record(f"refused: {e}")
            return str(e)
        except Exception:
            log.exception("Command %r from %s failed", command.name, sender)
            await record("failed")
            return "Something went wrong. The details are in the bot's log."
        await record("ok")
        log.info("%s ran '%s' in %s", sender, command.name, room_id)
        return reply


def _strip_reply_fallback(body: str) -> str:
    """Remove the '> quoted' lines clients put in front of replies."""
    lines = body.splitlines()
    while lines and lines[0].startswith(">"):
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines)
