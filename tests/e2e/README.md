# End-to-end check against a real Synapse

Not part of `pytest`; needs Docker.

```sh
tests/e2e/run_synapse.sh /tmp/mb-e2e/synapse

MATRIX_HOMESERVER=http://localhost:8008 MATRIX_USER_ID=@bot:localhost MATRIX_PASSWORD=pw \
BOT_INITIAL_CONTROLLERS=@owner:localhost DATA_DIR=/tmp/mb-e2e/bot WEB_PORT=8090 \
RECONCILE_DEBOUNCE_SECONDS=1 python -m matrix_bot &

python tests/e2e/check_reconciler.py /tmp/mb-e2e/bot/matrix-bot.db 12   # room version 12
python tests/e2e/check_reconciler.py /tmp/mb-e2e/bot/matrix-bot.db 11   # room version 11
```

The script creates a room as `@owner`, lets the bot join, configures roles directly in
the database and checks invites, kicks, re-invites, rejected invites, power-level drift,
the ban list and observed power levels. Later phases will replace the direct database
writes with chat commands.
