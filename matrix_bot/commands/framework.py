"""Command definitions, parsing and dispatch rules, independent of the chat syntax.

The syntax (how a message becomes a command name plus arguments) sits behind the
`CommandSyntax` interface. Today that is `BangSyntax` ("!role create mods"). Command
metadata lives in the `Registry`, so it can also be published for clients later
(e.g. MSC4391 command descriptions) without touching the handlers.
"""

from __future__ import annotations

import enum
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol


class Where(enum.Flag):
    """Rooms a command is available in."""

    COMMAND_ROOM = enum.auto()  # admins only
    HELP_ROOM = enum.auto()  # everyone
    ANY_ROOM = enum.auto()  # admins only; for !setup before a command room exists


class UsageError(Exception):
    """The command was called with the wrong arguments; the reply shows the usage."""


@dataclass(frozen=True)
class Arg:
    name: str
    optional: bool = False
    rest: bool = False  # takes all remaining words (joined with spaces)
    many: bool = False  # takes one or more words, as a list

    def usage(self) -> str:
        label = f"{self.name}…" if self.many else self.name
        return f"[{label}]" if self.optional else f"<{label}>"


@dataclass
class Context:
    sender: str
    room_id: str
    event_id: str
    is_admin: bool
    where: Where


Handler = Callable[[Context, dict[str, "str | list[str] | None"]], Awaitable[str]]


@dataclass
class Command:
    name: str  # may contain spaces: "role create"
    summary: str
    handler: Handler
    args: list[Arg] = field(default_factory=list)
    where: Where = Where.COMMAND_ROOM
    details: str = ""

    @property
    def words(self) -> list[str]:
        return self.name.split()

    def bind(self, tokens: list[str]) -> dict[str, str | list[str] | None]:
        """Map argument tokens to argument names, or raise UsageError."""
        values: dict[str, str | list[str] | None] = {}
        i = 0
        for n, arg in enumerate(self.args):
            remaining = tokens[i:]
            if arg.rest:
                values[arg.name] = " ".join(remaining) if remaining else None
                i = len(tokens)
            elif arg.many:
                # Leave enough words for the required arguments after this one.
                after = sum(1 for a in self.args[n + 1 :] if not a.optional)
                take = len(remaining) - after
                values[arg.name] = remaining[:take] if take > 0 else None
                i += max(take, 0)
            else:
                values[arg.name] = remaining[0] if remaining else None
                i += 1 if remaining else 0
            if values[arg.name] is None and not arg.optional:
                raise UsageError(f"missing {arg.usage()}")
        if i < len(tokens):
            raise UsageError(f"unexpected '{' '.join(tokens[i:])}'")
        return values


class CommandSyntax(Protocol):
    """How chat text maps to command tokens, and how commands are written in help."""

    def tokenize(self, text: str) -> list[str] | None:
        """Tokens of a command message, or None if the text isn't a command."""
        ...

    def render(self, command: Command) -> str:
        """The command as a user types it, for help texts."""
        ...


class BangSyntax:
    """Commands start with "!"; arguments are words, "quotes" keep spaces together."""

    prefix = "!"

    def tokenize(self, text: str) -> list[str] | None:
        text = text.strip()
        if not text.startswith(self.prefix) or len(text) == len(self.prefix):
            return None
        if text[len(self.prefix)].isspace():
            return None
        try:
            return shlex.split(text[len(self.prefix) :])
        except ValueError:  # unbalanced quotes: fall back to plain words
            return text[len(self.prefix) :].split()

    def render(self, command: Command) -> str:
        parts = [self.prefix + command.name, *(a.usage() for a in command.args)]
        return " ".join(parts)


class Registry:
    def __init__(self) -> None:
        self.commands: list[Command] = []

    def add(self, command: Command) -> Command:
        self.commands.append(command)
        return command

    def available(self, where: Where) -> list[Command]:
        return [c for c in self.commands if c.where & where]

    def match(self, tokens: list[str], where: Where) -> tuple[Command, list[str]] | None:
        """Longest command name matching the first tokens (case-insensitive)."""
        lowered = [t.lower() for t in tokens]
        best: tuple[Command, list[str]] | None = None
        for command in self.available(where):
            words = command.words
            if lowered[: len(words)] == words and (best is None or len(words) > len(best[0].words)):
                best = (command, tokens[len(words) :])
        return best

    def find(self, name: str, where: Where) -> Command | None:
        name = " ".join(name.lower().split())
        return next((c for c in self.available(where) if c.name == name), None)

    def group(self, first_word: str, where: Where) -> list[Command]:
        return [c for c in self.available(where) if c.words[0] == first_word.lower()]
