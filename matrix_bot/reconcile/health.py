"""Detect rooms where the bot can't do its job (for !status and !room info)."""

from __future__ import annotations

from matrix_bot.matrix.state import RoomState


def room_problems(state: RoomState | None, bot_id: str) -> list[str]:
    if state is None or state.membership(bot_id) != "join":
        return ["the bot is not in this room"]
    problems: list[str] = []
    bot_level = state.user_level(bot_id)
    needed = state.required_for_state("m.room.power_levels")
    if bot_level < needed:
        problems.append(
            f"the bot (level {bot_level}) can't change power levels: "
            f"'change permissions' needs {needed}, lower it to {bot_level} or less"
        )
    for action in ("invite", "kick", "ban"):
        required = state.pl_value(action)
        if bot_level < required:
            problems.append(f"the bot (level {bot_level}) can't {action}: needs {required}")
    return problems
