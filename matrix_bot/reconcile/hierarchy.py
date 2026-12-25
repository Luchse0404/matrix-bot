"""Space hierarchy planning (pure, like plan.py).

The `hierarchy` table is the tree of the root space: each row puts a room under one
parent space, with a position. The bot keeps `m.space.child` events in every space of
the tree (and `m.space.parent` in managed child rooms) in line with it. The management
space gets every managed room as a flat child list.

Safety rules, so a fresh setup never wipes an existing space structure:
- Rooms the bot doesn't know (not in `rooms`) are never removed from a space.
- A known room without a row that shows up as a child of a tree space is imported
  (a row is created for it) instead of removed.
- Only rows decide removals: a room with a row under another parent, or a detached
  row (parent NULL), is removed from the other spaces of the tree.
- The management space and the root space stay separate: neither is ever put inside
  the other, and links between them are removed.
- Apart from that, the management space is add-only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from matrix_bot.matrix.state import RoomState

JSON = dict[str, Any]
StateOp = tuple[str, str, str, JSON]  # (room_id, event type, state key, content)


@dataclass(frozen=True)
class Tree:
    root: str | None
    management: str | None
    parent_of: dict[str, str | None]  # child -> parent (None = detached)
    position: dict[str, int]
    is_space: dict[str, bool]  # every known room
    managed: frozenset[str]

    @property
    def known(self) -> set[str]:
        return set(self.is_space)

    def spaces(self) -> set[str]:
        """The root space plus every space reachable from it through rows."""
        if not self.root:
            return set()
        children: dict[str, list[str]] = {}
        for child, parent in self.parent_of.items():
            if parent:
                children.setdefault(parent, []).append(child)
        found, todo = {self.root}, [self.root]
        while todo:
            for child in children.get(todo.pop(), []):
                if self.is_space.get(child) and child not in found:
                    found.add(child)
                    todo.append(child)
        return found

    def children_of(self, space: str) -> list[str]:
        kids = [c for c, p in self.parent_of.items() if p == space]
        return sorted(kids, key=lambda c: (self.position.get(c, 0), c))

    def renumbered(self) -> dict[str, int]:
        """Positions that must change so every space counts 1, 2, 3, … without gaps."""
        changes: dict[str, int] = {}
        for parent in {p for p in self.parent_of.values() if p}:
            for position, child in enumerate(self.children_of(parent), start=1):
                if self.position.get(child) != position:
                    changes[child] = position
        return changes

    def descendants(self, room_id: str) -> set[str]:
        found: set[str] = set()
        todo = [room_id]
        while todo:
            for child in self.children_of(todo.pop()):
                if child not in found:
                    found.add(child)
                    todo.append(child)
        return found


def order_key(position: int) -> str:
    """m.space.child "order": compared as strings, so zero-pad."""
    return f"{max(position, 0):04d}"


def _joined(state: RoomState | None, bot: str) -> bool:
    return state is not None and state.membership(bot) == "join"


def find_imports(
    tree: Tree, cache: Callable[[str], RoomState | None], bot: str
) -> list[tuple[str, str, int]]:
    """Known rooms without a row that are children of a tree space: (child, parent, pos)."""
    imports: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    for space in sorted(tree.spaces()):
        state = cache(space)
        if not _joined(state, bot):
            continue
        assert state is not None
        # New rooms go after the ones already placed, in the order clients show them.
        position = max((tree.position.get(c, 0) for c in tree.children_of(space)), default=0)
        for child, _ in sorted(state.children.items(), key=_client_order):
            if (
                child in tree.parent_of
                or child in seen
                or child not in tree.known
                or child in (space, tree.root, tree.management)
            ):
                continue
            seen.add(child)
            position += 1
            imports.append((child, space, position))
    return imports


def _client_order(item: tuple[str, JSON]) -> tuple[bool, str, str]:
    """Children with an "order" come first, compared as text; then by room ID."""
    child, content = item
    order = content.get("order")
    return (False, order, child) if isinstance(order, str) else (True, "", child)


def plan_tree(tree: Tree, cache: Callable[[str], RoomState | None], bot: str) -> list[StateOp]:
    server = bot.split(":", 1)[1]
    ops: list[StateOp] = []
    spaces = tree.spaces()

    for space in sorted(spaces):
        state = cache(space)
        if not _joined(state, bot):
            continue
        assert state is not None
        wanted = {c: order_key(tree.position.get(c, 0)) for c in tree.children_of(space)}
        for child, order in wanted.items():
            current = state.children.get(child)
            if current is None or current.get("order") != order:
                content = dict(current or {})
                content.setdefault("via", [server])
                content["order"] = order
                ops.append((space, "m.space.child", child, content))
        for child in sorted(state.children):
            if child not in wanted and (child in tree.parent_of or child == tree.management):
                ops.append((space, "m.space.child", child, {}))  # moved, detached, management

    for child, parent in sorted(tree.parent_of.items()):
        if child not in tree.managed:
            continue  # only touch rooms the bot manages
        state = cache(child)
        if not _joined(state, bot):
            continue
        assert state is not None
        if parent in spaces and parent not in state.parents:
            ops.append((child, "m.space.parent", parent, {"via": [server], "canonical": True}))
        for other in sorted(state.parents):
            if other != parent and other in spaces:
                ops.append((child, "m.space.parent", other, {}))

    mgmt = cache(tree.management) if tree.management else None
    if tree.management and _joined(mgmt, bot):
        assert mgmt is not None
        for room_id in sorted((tree.managed | spaces) - {tree.management, tree.root}):
            if room_id not in mgmt.children:
                ops.append((tree.management, "m.space.child", room_id, {"via": [server]}))
        if tree.root and tree.root in mgmt.children:
            ops.append((tree.management, "m.space.child", tree.root, {}))
    return ops
