# End-to-end check against a real Synapse

Not part of `pytest`; needs Docker.

```sh
tests/e2e/run_synapse.sh /tmp/mb-e2e/synapse

MATRIX_HOMESERVER=http://localhost:8008 MATRIX_USER_ID=@bot:localhost MATRIX_PASSWORD=pw \
BOT_INITIAL_CONTROLLERS=@owner:localhost DATA_DIR=/tmp/mb-e2e/bot WEB_PORT=8090 \
RECONCILE_DEBOUNCE_SECONDS=1 python -m matrix_bot &

python tests/e2e/check_reconciler.py /tmp/mb-e2e/bot/matrix-bot.db 12   # room version 12
python tests/e2e/check_reconciler.py /tmp/mb-e2e/bot/matrix-bot.db 11   # room version 11
python tests/e2e/check_lifecycle.py /tmp/mb-e2e/bot/matrix-bot.db       # ~2 minutes
python tests/e2e/check_commands.py                                     # ~3 minutes
python tests/e2e/check_help_room.py /tmp/mb-e2e/bot/matrix-bot.db      # ~2 minutes
python tests/e2e/check_gone_rooms.py /tmp/mb-e2e/bot/matrix-bot.db "<stop>" "<start>" "<server admin token>"
python tests/e2e/check_spaces.py                                       # ~2 minutes
python tests/e2e/check_self.py /tmp/mb-e2e/bot/matrix-bot.db "<restart command>"
```

`check_reconciler.py` creates a room as `@owner`, lets the bot join, configures roles directly in
the database and checks invites, kicks, re-invites, rejected invites, power-level drift,
the ban list and observed power levels. `check_lifecycle.py` sets up a public
root space and an open room, then checks joining, leaving, returning within the
grace period and a timed ban that expires. `check_commands.py` does everything
through chat messages: setup, roles, room grants, the help room commands and a
timed ban. `check_spaces.py` imports an existing space structure, creates rooms
and subspaces, moves and removes rooms, and checks that rooms the bot doesn't know
are left alone. `check_self.py` tries to make the bot kick, ban, demote or remove
itself (no role with access, the bot on the ban list or marked as departed, a low
role for the bot, and a stale invite replayed after a quick restart); it needs a
shell command that restarts the bot. Later phases will replace the direct database
writes with chat commands.
