"""Turns incoming messages into command calls and sends the replies.

Rules:
- The command room accepts admin commands from admins; others are ignored silently.
- The help room accepts public commands from everyone.
- Any room accepts `!setup` from admins, so the first command room can be chosen.
- Messages from the initial sync (sent while the bot was offline), edits and the bot's
  own messages are ignored.
"""

from __future__ import annotations

import logging
from typing import Any

from matrix_bot.commands.framework import CommandSyntax, Context, Registry, UsageError, Where
from matrix_bot.matrix.client import MatrixClient, MatrixError
from matrix_bot.reconcile.snapshot import COMMAND_ROOM_KEY, HELP_ROOM_KEY
from matrix_bot.services import ServiceError, Services

log = logging.getLogger(__name__)


class Dispatcher:
    def __init__(
        self,
        registry: Registry,
        syntax: CommandSyntax,
        services: Services,
        client: MatrixClient,
    ) -> None:
        self.registry = registry
        self.syntax = syntax
        self.services = services
        self.client = client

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

        reply = await self.handle(room_id, sender, str(event.get("event_id", "")), tokens)
        if reply:
            try:
                await self.client.send_notice(room_id, reply, reply_to=event.get("event_id"))
            except MatrixError as e:
                log.warning("Couldn't reply in %s: %s", room_id, e)

    async def handle(self, room_id: str, sender: str, event_id: str, tokens: list[str]) -> str:
        """Run a command; returns the reply text ("" = stay silent)."""
        command_room = await self.services.get_setting(COMMAND_ROOM_KEY)
        help_room = await self.services.get_setting(HELP_ROOM_KEY)
        is_admin = await self.services.is_admin(sender)

        if room_id == command_room:
            if not is_admin:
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
            return f"Usage: {self.syntax.render(command)} ({e})"
        except ServiceError as e:
            return str(e)
        except Exception:
            log.exception("Command %r from %s failed", command.name, sender)
            return "Something went wrong. The details are in the bot's log."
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
