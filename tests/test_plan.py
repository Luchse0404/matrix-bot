"""The rules from docs/DESIGN.md §5/§7, tested against the pure planner."""

from __future__ import annotations

from matrix_bot.matrix.state import RoomState
from matrix_bot.reconcile.plan import RoomSpec, Snapshot, plan_room
from tests.fakes import BOT, OWNER, member, power_levels

ROOM = "!room:example.org"
ROOT = "!root:example.org"
ALICE, BOB, CAROL, EVE = (f"@{n}:example.org" for n in ("alice", "bob", "carol", "eve"))
MEMBER_ROLE, MOD_ROLE = 1, 2


def room_state(*events, users=None, room_id=ROOM, **pl_extra) -> RoomState:
    state = RoomState(room_id)
    base_users = {OWNER: 100, BOT: 90}
    base_users.update(users or {})
    state.apply(power_levels(base_users, **pl_extra))
    for e in (member(OWNER, "join"), member(BOT, "join"), *events):
        state.apply(e)
    return state


def snap(*, user_roles=None, departed=(), bans=None, rooms=None, max_level=89) -> Snapshot:
    return Snapshot(
        bot_id=BOT,
        max_level=max_level,
        root_space_id=ROOT,
        rooms=rooms or {},
        user_roles={u: frozenset(r) for u, r in (user_roles or {}).items()},
        departed=frozenset(departed),
        bans=bans or {},
    )


SPEC = RoomSpec(ROOM, grants={MEMBER_ROLE: 0, MOD_ROLE: 50})


def test_users_with_access_are_invited_and_get_their_level():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}, BOB: {MEMBER_ROLE, MOD_ROLE}, CAROL: set()})
    plan = plan_room(SPEC, s, room_state())
    assert plan.invites == [ALICE, BOB]  # carol has no role for this room
    assert plan.power_levels["users"] == {OWNER: 100, BOT: 90, BOB: 50}
    assert plan.kicks == []


def test_highest_level_wins_and_is_capped():
    spec = RoomSpec(ROOM, grants={MEMBER_ROLE: 20, MOD_ROLE: 60})
    s = snap(user_roles={ALICE: {MEMBER_ROLE, MOD_ROLE}}, max_level=55)
    plan = plan_room(spec, s, room_state(member(ALICE, "join")))
    assert plan.power_levels["users"][ALICE] == 55


def test_nothing_to_do_when_in_sync():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}, BOB: {MOD_ROLE}})
    state = room_state(member(ALICE, "join"), member(BOB, "join"), users={BOB: 50})
    assert plan_room(SPEC, s, state).empty


def test_manual_level_changes_are_reverted():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}})
    state = room_state(member(ALICE, "join"), users={ALICE: 75, EVE: 30})
    plan = plan_room(SPEC, s, state)
    assert plan.power_levels["users"] == {OWNER: 100, BOT: 90}


def test_users_without_access_are_kicked_but_never_owners():
    s = snap(user_roles={})
    state = room_state(member(EVE, "join"), member(CAROL, "invite", sender=OWNER))
    plan = plan_room(SPEC, s, state)
    assert [u for u, _ in plan.kicks] == [CAROL, EVE]  # pending invites are revoked too


def test_user_who_left_is_reinvited():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}})
    state = room_state(member(ALICE, "join"), member(ALICE, "leave"))
    assert plan_room(SPEC, s, state).invites == [ALICE]


def test_rejected_invite_is_not_repeated_unless_forced():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}})
    state = room_state(member(ALICE, "invite", sender=BOT), member(ALICE, "leave"))
    assert plan_room(SPEC, s, state).invites == []
    assert plan_room(SPEC, s, state, force_invite=frozenset({ALICE})).invites == [ALICE]


def test_rejected_invite_detected_from_unsigned_prev_content():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}})
    state = room_state(member(ALICE, "leave", prev="invite"))
    assert plan_room(SPEC, s, state).invites == []


def test_kicked_user_who_regains_access_is_invited():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}})
    state = room_state(member(ALICE, "leave", sender=BOT, prev="join"))
    assert plan_room(SPEC, s, state).invites == [ALICE]


def test_departed_users_are_kicked_with_reason():
    s = snap(user_roles={}, departed={ALICE})
    plan = plan_room(SPEC, s, room_state(member(ALICE, "join")))
    assert plan.kicks == [(ALICE, "Left the community space")]


def test_ban_list_is_applied_and_lifted():
    s = snap(user_roles={ALICE: {MEMBER_ROLE}}, bans={EVE: "spam"})
    state = room_state(
        member(EVE, "join"),
        member(ALICE, "ban", sender=BOT),  # placed by the bot, alice no longer on the list
        member(CAROL, "ban", sender=OWNER),  # manual ban by a moderator stays
    )
    plan = plan_room(SPEC, s, state)
    assert plan.bans == [(EVE, "spam")]
    assert plan.unbans == [ALICE]
    assert plan.invites == [ALICE]  # unbanned and invited in the same pass
    assert plan.kicks == []  # eve is banned, not kicked


def test_root_space_invites_everyone_but_kicks_nobody():
    spec = RoomSpec(ROOT, is_space=True, grants={MOD_ROLE: 50})
    s = snap(user_roles={ALICE: {MEMBER_ROLE}, BOB: {MOD_ROLE}})
    state = room_state(member(EVE, "join"), room_id=ROOT)  # unknown user: left alone
    plan = plan_room(spec, s, state)
    assert plan.invites == [ALICE, BOB]
    assert plan.kicks == []
    assert plan.power_levels["users"] == {OWNER: 100, BOT: 90, BOB: 50}


def test_template_is_applied_except_values_above_the_bot():
    template = {"events_default": 50, "kick": 95, "events": {"m.room.name": 75}}
    spec = RoomSpec(ROOM, template=template, grants={})
    state = room_state(events={"m.room.tombstone": 100, "m.room.topic": 50})
    plan = plan_room(spec, snap(), state)
    pl = plan.power_levels
    assert pl["events_default"] == 50
    assert "kick" not in pl  # 95 > bot level: left at the current (default) value
    assert pl["events"] == {"m.room.name": 75, "m.room.tombstone": 100}  # tombstone kept


def test_bot_without_permission_only_warns():
    s = snap(user_roles={ALICE: {MOD_ROLE}})
    state = room_state(users={BOT: 40}, kick=50, invite=50)
    plan = plan_room(SPEC, s, state)
    assert plan.empty
    assert plan.warnings


def v12_room(*events, users=None) -> RoomState:
    """Room v12: the owner is the creator and is not listed in `users`."""
    state = RoomState(ROOM)
    state.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": OWNER,
            "content": {"room_version": "12"},
        }
    )
    state.apply(power_levels({BOT: 90, **(users or {})}))
    for e in (member(OWNER, "join"), member(BOT, "join"), *events):
        state.apply(e)
    return state


def test_v12_creators_are_untouchable_and_never_listed():
    s = snap(user_roles={OWNER: {MOD_ROLE}, ALICE: {MOD_ROLE}})
    plan = plan_room(SPEC, s, v12_room(member(ALICE, "join")))
    assert plan.power_levels["users"] == {BOT: 90, ALICE: 50}  # no OWNER entry
    assert plan.kicks == [] and plan.invites == []


def test_v12_creator_without_role_is_not_kicked():
    plan = plan_room(SPEC, snap(), v12_room())
    assert plan.kicks == []


def test_creator_privilege_by_room_version():
    old = RoomState(ROOM)
    old.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": OWNER,
            "content": {"room_version": "11"},
        }
    )
    assert old.creators == frozenset()
    new = RoomState(ROOM)
    new.apply(
        {
            "type": "m.room.create",
            "state_key": "",
            "sender": OWNER,
            "content": {"room_version": "12", "additional_creators": [ALICE]},
        }
    )
    assert new.creators == {OWNER, ALICE}
