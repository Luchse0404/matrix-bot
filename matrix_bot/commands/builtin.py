"""The bot's commands: argument handling and reply formatting on top of Services."""

from __future__ import annotations

from matrix_bot.commands.framework import (
    Arg,
    Command,
    CommandSyntax,
    Context,
    Registry,
    UsageError,
    Where,
)
from matrix_bot.services import (
    Change,
    ServiceError,
    Services,
    format_timedelta,
    looks_like_duration,
    parse_duration,
)

CR, HR, ANY = Where.COMMAND_ROOM, Where.HELP_ROOM, Where.ANY_ROOM

GROUPS = {
    "role": "Roles",
    "give": "Users",
    "take": "Users",
    "user": "Users",
    "room": "Rooms",
    "space": "Spaces",
    "ban": "Bans",
    "unban": "Bans",
    "bans": "Bans",
}


def _reply(change: Change) -> str:
    if change.rooms:
        return f"{change.message}\n→ updating {change.room_count}."
    return change.message


def build_registry(services: Services, syntax: CommandSyntax) -> Registry:
    reg = Registry()
    s = services

    def cmd(name, summary, *args, where=CR, details=""):  # type: ignore[no-untyped-def]
        def decorator(fn):  # type: ignore[no-untyped-def]
            reg.add(Command(name, summary, fn, list(args), where, details))
            return fn

        return decorator

    # ------------------------------------------------------------------ setup

    @cmd(
        "setup",
        "Use this room as the command room, help room, root space or management space",
        Arg("command|help|root|management"),
        where=ANY,
        details="Run it inside the room in question. Works in any room, so the first "
        "command room can be set up.",
    )
    async def setup(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        kind = a["command|help|root|management"].lower()
        return _reply(await s.setup_room(kind, ctx.room_id, ctx.sender))

    # ------------------------------------------------------------------ help

    def help_text(where: Where, topic: str | None) -> str:
        if topic:
            exact = reg.find(topic, where)
            commands = [exact] if exact else reg.group(topic.split()[0], where)
            if not commands:
                return f"No command '{topic}'. Try {syntax.render(_HELP)}."
            lines = []
            for c in commands:
                lines.append(f"{syntax.render(c)}\n  {c.summary}")
                if c.details:
                    lines.append(f"  {c.details}")
            return "\n".join(lines)
        lines = []
        last_group = None
        for c in reg.available(where):
            group = GROUPS.get(c.words[0], "General")
            if group != last_group:
                lines.append(f"\n{group}:")
                last_group = group
            lines.append(f"  {syntax.render(c)} — {c.summary}")
        return "Commands:" + "\n".join(lines)

    @cmd("help", "List commands, or explain one", Arg("command", optional=True, rest=True))
    async def admin_help(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return help_text(CR | ANY, a["command"])

    _HELP = reg.commands[-1]  # used by help_text for "try !help"

    @cmd("help", "What this bot does and what you can ask it", where=HR)
    async def public_help(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return (
            "This bot manages roles: your roles decide which rooms you're in and what you "
            "can do there.\nSend commands in the help room. I answer here, where only you can "
            "read it; you can't write in this room.\n" + help_text(HR, None)
        )

    @cmd("status", "Managed rooms, pending updates and rooms with problems")
    async def status(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        st = await s.status()
        lines = [
            f"Root space: {st.root or 'not set (web UI: Settings)'}",
            f"Command room: {st.command_room or 'not set'}",
            f"Help room: {st.help_room or 'not set (use !setup help)'}",
            f"Management space: {st.management or 'not set (web UI: Settings)'}",
            f"Rooms: {st.managed} managed, {st.unmanaged} not managed",
            f"Waiting for update: {st.pending}",
        ]
        if st.problems:
            lines.append("Problems:")
            for room, problems in st.problems.items():
                lines.extend(f"- {room}: {p}" for p in problems)
        else:
            lines.append("No problems found.")
        return "\n".join(lines)

    @cmd(
        "sync",
        "Check one room, or all managed rooms, right now",
        Arg("room", optional=True, rest=True),
    )
    async def sync(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        room_id = (await s.resolve_room(a["room"])).room_id if a["room"] else None
        return s.sync(room_id).message

    # ------------------------------------------------------------------ roles

    @cmd("role list", "All roles with member and room counts")
    async def role_list(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        roles = await s.list_roles()
        if not roles:
            return "No roles yet. Create one with !role create <name>."
        lines = ["Roles:"]
        for r in roles:
            default = " (default)" if r.role.is_default else ""
            lines.append(f"- {r.role.name}{default}: {r.members} members, {r.rooms} rooms")
        return "\n".join(lines)

    @cmd("role info", "Members of a role and the rooms it gives access to", Arg("role"))
    async def role_info(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        info = await s.role_info(a["role"])
        lines = [f"Role '{info.role.name}'" + (" (default role)" if info.role.is_default else "")]
        if info.role.description:
            lines.append(info.role.description)
        lines.append(f"Rooms ({len(info.grants)}):")
        lines.extend(
            f"- {s.room_label(g.room_id, g.room_name)}: level {g.level}" for g in info.grants
        )
        lines.append(f"Members ({len(info.members)}):")
        lines.extend(f"- {m}" for m in info.members[:50])
        if len(info.members) > 50:
            lines.append(f"… and {len(info.members) - 50} more")
        return "\n".join(lines)

    @cmd("role create", "Create a role", Arg("name"), Arg("description", optional=True, rest=True))
    async def role_create(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.create_role(a["name"], a["description"] or "", ctx.sender))

    @cmd("role rename", "Rename a role", Arg("old"), Arg("new"))
    async def role_rename(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.rename_role(a["old"], a["new"], ctx.sender))

    @cmd(
        "role delete",
        "Delete a role (add 'confirm')",
        Arg("role"),
        Arg("confirm", optional=True),
        details="Everyone loses the role and its room access. This can't be undone, so "
        "the command only runs with the word 'confirm' at the end.",
    )
    async def role_delete(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        if (a["confirm"] or "").lower() != "confirm":
            info = await s.role_info(a["role"])
            return (
                f"Deleting '{info.role.name}' removes it from {len(info.members)} members and "
                f"{len(info.grants)} rooms. To do it, send: !role delete {info.role.name} confirm"
            )
        return _reply(await s.delete_role(a["role"], ctx.sender))

    @cmd("role default", "Make a role the universal role for new users", Arg("role"))
    async def role_default(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.set_default_role(a["role"], ctx.sender))

    # ------------------------------------------------------------------ users

    @cmd("give", "Give roles to a user", Arg("@user"), Arg("role", many=True))
    async def give(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.give_roles(a["@user"], a["role"], ctx.sender))

    @cmd("take", "Take roles from a user", Arg("@user"), Arg("role", many=True))
    async def take(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.take_roles(a["@user"], a["role"], ctx.sender))

    @cmd("user info", "Roles, rooms, power levels and ban status of a user", Arg("@user"))
    async def user_info(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        info = await s.user_info(a["@user"])
        if info.user is None and info.ban is None:
            return f"{info.user_id} is not known to the bot."
        lines = [
            info.user_id
            + (f" ({info.user.display_name})" if info.user and info.user.display_name else "")
        ]
        lines.append("Roles: " + (", ".join(info.roles) or "none"))
        if info.removal_at:
            left = format_timedelta(info.removal_at - s.clock())
            lines.append(f"Left the root space; roles are deleted in {left}.")
        if info.ban:
            until = (
                f"for another {format_timedelta(info.ban.expires_at - s.clock())}"
                if info.ban.expires_at
                else "permanently"
            )
            lines.append(f"Banned {until} by {info.ban.banned_by}: {info.ban.reason or '-'}")
        lines.append(f"Rooms ({len(info.rooms)}):")
        for r in info.rooms:
            actual = r.actual_level if r.actual_level is not None else 0
            mismatch = "" if actual == r.level else f" (currently {actual})"
            lines.append(
                f"- {s.room_label(r.room_id, r.room_name)}: level {r.level}{mismatch}, "
                f"{r.membership or 'not in room'}"
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ rooms

    @cmd("room list", "Managed and unmanaged rooms")
    async def room_list(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        managed, unmanaged = await s.list_rooms()
        lines = [f"Managed ({len(managed)}):"]
        lines.extend(f"- {s.room_label(r.room_id, r.name)}" for r in managed)
        lines.append(f"Not managed ({len(unmanaged)}):")
        lines.extend(f"- {s.room_label(r.room_id, r.name)}" for r in unmanaged)
        if gone := await s.gone_rooms():
            lines.append(f"The bot is no longer in ({len(gone)}), see !room forget:")
            lines.extend(f"- {s.room_label(r.room_id, r.name)}" for r in gone)
        return "\n".join(lines)

    @cmd("room info", "Roles, levels, template and problems of a room", Arg("room", rest=True))
    async def room_info(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        info = await s.room_info(a["room"])
        r = info.room
        lines = [s.room_label(r.room_id, r.name)]
        kind = "root space" if info.is_root else ("space" if r.is_space else "room")
        lines.append(
            f"{'Managed' if r.managed else 'Not managed'} {kind}, "
            f"{info.members if info.members is not None else '?'} members, "
            f"template: {info.template or 'none'}"
        )
        lines.append("Access:" if info.grants else "Access: no role yet")
        lines.extend(f"- {name}: level {level}" for name, level in info.grants)
        if info.problems:
            lines.append("Problems:")
            lines.extend(f"- {p}" for p in info.problems)
        return "\n".join(lines)

    @cmd("room manage", "Start managing a room", Arg("room", rest=True))
    async def room_manage(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.set_managed(a["room"], True, ctx.sender))

    @cmd("room unmanage", "Stop managing a room (nothing in it is changed)", Arg("room", rest=True))
    async def room_unmanage(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.set_managed(a["room"], False, ctx.sender))

    @cmd(
        "room forget",
        "Delete a room the bot is no longer in from its list",
        Arg("room", rest=True),
        details="Its role access and place in the spaces are deleted too.",
    )
    async def room_forget(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.forget_room(a["room"], ctx.sender))

    grant_args = Arg("room… role [level]", many=True)

    @cmd(
        "room grant",
        "Give a role access to rooms, at a power level (default 0)",
        grant_args,
        details="Example: !room grant #general #events member 0. Rooms are IDs, aliases or "
        "part of the name; put names with spaces in quotes.",
    )
    async def room_grant(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        words = list(a[grant_args.name])
        level = 0
        if len(words) >= 3 and words[-1].isdigit():
            level = int(words.pop())
        if len(words) < 2:
            raise UsageError("name at least one room and a role")
        return _reply(await s.grant(words[:-1], words[-1], level, ctx.sender))

    @cmd("room revoke", "Remove a role's access to rooms", Arg("room", many=True), Arg("role"))
    async def room_revoke(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.revoke(a["room"], a["role"], ctx.sender))

    @cmd(
        "room template",
        "Set a room's power-level template, or 'none'",
        Arg("room"),
        Arg("template"),
    )
    async def room_template(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.set_template(a["room"], a["template"], ctx.sender))

    @cmd("templates", "List power-level templates (edit them in the web UI)")
    async def templates(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        rows = await s.list_templates()
        if not rows:
            return "No templates yet. They're created in the web UI."
        return "Templates:\n" + "\n".join(f"- {t.name}" for t in rows)

    # ------------------------------------------------------------------ spaces

    async def create(ctx: Context, a, is_space: bool) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.create_room(a["name"], a["space"], is_space, ctx.sender))

    @cmd(
        "room create",
        "Create a managed room, optionally inside a space",
        Arg("name"),
        Arg("space", optional=True, rest=True),
        details='Put names with spaces in quotes: !room create "Book club" Community. '
        "Admins are invited and get level 100, the bot gets 90.",
    )
    async def room_create(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return await create(ctx, a, False)

    @cmd(
        "space create",
        "Create a managed subspace, optionally inside a space",
        Arg("name"),
        Arg("space", optional=True, rest=True),
    )
    async def space_create(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return await create(ctx, a, True)

    @cmd("space tree", "Show the root space's tree")
    async def space_tree(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        view = await s.tree()
        if not view.root:
            return "No root space yet. Choose one in the web UI under Settings."
        lines = [s.room_label(view.root)]
        for node in view.nodes:
            marker = "▸ " if node.is_space else "- "
            note = "" if node.managed else " (not managed)"
            lines.append(
                f"{'  ' * node.depth}{marker}{node.name or node.room_id}{note}  [{node.position}]"
            )
        if view.outside:
            lines.append(
                "Not in the tree: " + ", ".join(r.name or r.room_id for r in view.outside[:15])
            )
        if view.detached:
            lines.append("Taken out: " + ", ".join(r.name or r.room_id for r in view.detached[:15]))
        return "\n".join(lines)

    @cmd(
        "space add",
        "Put rooms (or subspaces) inside a space",
        Arg("space"),
        Arg("room", many=True),
        details="Moves them if they were somewhere else in the tree.",
    )
    async def space_add(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.space_add(a["space"], a["room"], ctx.sender))

    @cmd(
        "space remove",
        "Take rooms out of the tree",
        Arg("room", many=True),
        details="The bot removes them from every space of the tree and won't add them "
        "back until you use !space add.",
    )
    async def space_remove(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.space_remove(a["room"], ctx.sender))

    @cmd(
        "space order",
        "Set a room's position inside its space (lower comes first)",
        Arg("room"),
        Arg("position"),
    )
    async def space_order(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        if not a["position"].isdigit():
            raise UsageError("the position is a number")
        return _reply(await s.space_order(a["room"], int(a["position"]), ctx.sender))

    # ------------------------------------------------------------------ bans

    @cmd(
        "ban",
        "Ban a user everywhere, optionally for a time (30m, 12h, 7d, 2w)",
        Arg("@user"),
        Arg("duration] [reason", optional=True, rest=True),
        details="Without a duration the ban is permanent. Example: !ban @eve:example.org 7d spam",
    )
    async def ban(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        rest = (a["duration] [reason"] or "").split(maxsplit=1)
        duration = None
        if rest and looks_like_duration(rest[0]):
            duration = parse_duration(rest.pop(0))
        reason = " ".join(rest)
        return _reply(await s.ban(a["@user"], duration, reason, ctx.sender))

    @cmd("unban", "Lift a ban everywhere", Arg("@user"))
    async def unban(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return _reply(await s.unban(a["@user"], ctx.sender))

    @cmd("bans", "List bans with reason and time left")
    async def bans(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        rows = await s.list_bans()
        if not rows:
            return "Nobody is banned."
        lines = ["Bans:"]
        for b in rows:
            left = (
                f"{format_timedelta(b.expires_at - s.clock())} left"
                if b.expires_at
                else "permanent"
            )
            lines.append(f"- {b.user_id} ({left}, by {b.banned_by}): {b.reason or '-'}")
        return "\n".join(lines)

    @cmd("admins", "List admins (add or remove them in the web UI)")
    async def admins(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        rows = await s.list_admins()
        return "Admins:\n" + "\n".join(f"- {c.user_id}" for c in rows)

    # ------------------------------------------------------------------ help room

    @cmd("myroles", "Your roles and the rooms they give you", where=HR)
    async def myroles(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        info = await s.user_info(ctx.sender)
        if info.user is None:
            return "You're not registered yet. Join the community space first."
        lines = ["Your roles: " + (", ".join(info.roles) or "none")]
        lines.append("Your rooms:" if info.rooms else "No rooms yet.")
        lines.extend(f"- {s.room_label(r.room_id, r.room_name)}" for r in info.rooms)
        return "\n".join(lines)

    @cmd(
        "reinvite",
        "Get invited again to every room your roles allow",
        where=HR,
        details="Also works for rooms where you rejected an invite. Once every 10 minutes.",
    )
    async def reinvite(ctx: Context, a) -> str:  # type: ignore[no-untyped-def]
        return (await s.reinvite(ctx.sender)).message

    return reg


__all__ = ["ServiceError", "build_registry"]
