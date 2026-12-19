# matrix-bot

Discord-like **roles** for Matrix. A bot keeps power levels, room access, bans
and the space hierarchy in line with a SQLite database, which is the single
source of truth. It works with any homeserver and uses only the normal client
API.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the full design.

> **Status:** all six phases are built: role-based power levels and access, the
> user lifecycle, timed bans, chat commands, the web UI and space hierarchy
> management. Next step: testing on a live homeserver.

## Running with Docker

Images are published for `linux/amd64` and `linux/arm64`:

```sh
cp .env.example .env        # fill in the homeserver, bot account and controllers
mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
docker compose up -d
```

The web UI listens on `http://127.0.0.1:8080` (health check: `/healthz`). To
reach it from elsewhere, put nginx in front and set `WEB_BASE_URL` to the
public `https://` address.

### Bot account

Create a normal Matrix account for the bot, then set either
`MATRIX_ACCESS_TOKEN`, or `MATRIX_PASSWORD` to let the bot log in by itself.
In every room the bot should manage:

1. Give the bot power level **90**. The owners keep **100**.
2. Lower the level needed to **change permissions** (`m.room.power_levels`)
   to **90**. New rooms require 100, so without this the bot can't change
   anyone's level. In Element: *Room settings → Roles & Permissions*.
3. Invite the bot from an account listed as a controller. It joins
   automatically and registers the room as *unmanaged*; invites from anyone
   else are rejected.

In room version 12 (the default in new Synapse versions), whoever creates a room
has unlimited power and isn't listed in the power levels. The bot handles this.

### First steps in chat

1. Create a room for admins, invite the bot, and send `!setup command` there.
2. In your community space (with the bot at level 90), send `!setup root`.
3. Optionally create a public help room and send `!setup help` there.
4. Create roles and give them rooms, for example:
   ```
   !role create members
   !room grant "General" "Events" members 0
   !room manage General
   !give @alice:example.org members
   ```
5. Optionally create a space for admins only, invite the bot and send
   `!setup management` there: every managed room is added to it.
6. `!space tree` shows the root space's structure (rooms already in it were
   imported at `!setup root`); `!room create "Book club" Community` creates a
   managed room inside a space.
7. `!help` lists every command; `!status` shows rooms with problems.

### Rate limits

Homeservers limit how fast an account may send events. With Synapse's defaults
the bot manages about one action every five seconds after a short burst, so a
ban across 50 rooms takes a few minutes. The bot always waits as long as the
server asks. If you run the homeserver yourself, you can lift the limit for the
bot account, for example with Synapse's admin API:

```sh
curl -X POST -H "Authorization: Bearer <admin token>" \
  https://matrix.example.org/_synapse/admin/v1/users/@rolebot:example.org/override_ratelimit \
  -d '{"messages_per_second": 0, "burst_count": 0}'
```

### Web UI

Open `http://127.0.0.1:8080` on the machine running the bot and enter your
Matrix ID. If you're an admin, the bot sends you a login link by DM (accept its
invite first). The link works once and expires after 15 minutes; after logging
in you stay signed in for 30 days.

The **access grid** shows every managed room against every role, so you can set
many power levels at once. Admins are added and removed under **Admins**.

To use it from elsewhere, put nginx in front and set `WEB_BASE_URL`:

```nginx
server {
    listen 443 ssl;
    server_name bot.example.org;
    # ssl_certificate ...;
    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

```sh
WEB_BASE_URL=https://bot.example.org   # in .env; cookies become Secure
```

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
```

Change the schema in `matrix_bot/db/models.py`, then generate a migration:

```sh
mkdir -p data && alembic upgrade head
alembic revision --autogenerate -m "describe the change"
```

Migrations run automatically when the bot starts.

`tests/e2e/` has end-to-end checks against a throwaway Synapse in Docker.

## License

AGPL-3.0-or-later
