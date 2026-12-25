# matrix-bot

Discord-like **roles** for Matrix. A bot keeps power levels, room access, bans
and the space hierarchy in line with a SQLite database, which is the single
source of truth. It works with any homeserver and uses only the normal client
API.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the full design.

> **Status:** all six phases are built: role-based power levels and access, the
> user lifecycle, timed bans, chat commands, the web UI and space hierarchy
> management. A first round of testing on a live homeserver is done.

## Disclaimer

- **Made with AI:** the code, tests and documentation in this repository were
  largely written by an AI assistant (Claude Code), directed and tried out by a
  human. They have not had a full manual code review or a security audit.
- **No guaranteed maintenance:** this is a hobby project. There is no promise of
  updates, bug or security fixes, support, or answers to issues and pull requests.
- **Use at your own risk:** the bot can kick and ban people and change
  permissions in every room it manages. Try it in a separate test space first
  and back up the `data` folder. The software comes without any warranty, see
  the [license](LICENSE).

## Running with Docker

Images are published for `linux/amd64` and `linux/arm64`:

```sh
git clone https://github.com/Luchse0404/matrix-bot.git
cd matrix-bot
cp .env.example .env        # a hidden file (ls -a); fill in homeserver, bot account, admins
mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
docker compose up -d
docker compose logs -f matrix-bot            # "Initial sync done" means it's running
```

To **build the image yourself** instead of downloading it, comment out `image:`
and activate `build: .` in `docker-compose.yml`, then run
`docker compose up -d --build`. Repeat that after every `git pull`.

If the homeserver runs on the same machine, use its normal address in
`MATRIX_HOMESERVER`: inside the container, `localhost` is the container itself.

The web UI listens on `http://127.0.0.1:8080` (health check: `/healthz`). See
[Web UI](#web-ui) for reaching it from other devices.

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
2. Invite the bot to your community space, give it level 90, and choose the space
   in the web UI under **Settings → Root space**. (`!setup root` does the same,
   but many clients can't send messages in a space.) Levels below 90 that were
   set by hand in that space are reset, because levels come from roles.
3. Optionally create a public help room and send `!setup help` there. The bot
   answers by direct message in a room where users can't write, marks the command
   with ✅ and deletes it after an hour (adjustable under **Settings**). To
   delete commands, it needs at least the level for deleting messages (50).

   The command and help rooms must be **unencrypted**, because the bot can't read
   encrypted messages. Encryption can't be turned off again later, and some
   clients enable it by default for new private rooms.
4. Create roles and give them rooms, for example:
   ```
   !role create members
   !room grant "General" "Events" members 0
   !room manage General
   !give @alice:example.org members
   ```
   Give a role access *before* managing a room: in a managed room, everyone
   below level 90 without such a role is kicked.
5. Optionally create a space for admins only, invite the bot and choose it under
   **Settings → Management space**: every managed room and subspace is added to
   it. It stays separate from the root space.
6. `!space tree` shows the root space's structure (rooms already in it were
   imported when you chose it); `!room create "Book club" Community` creates a
   managed room inside a space.
7. `!ban @user:example.org 7d spam` bans someone everywhere. They get the reason,
   duration and end date by direct message; set the time zone under **Settings**.
8. `!help` lists every command; `!status` shows rooms with problems.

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

Under **Spaces** you arrange the rooms of the root space. Moving a room to another
position shifts the others. The order follows the Matrix specification, and
clients such as Sable show it. Element's room list may show a different order.

#### From other devices

Login links always use the address in `WEB_BASE_URL`, not the one in your
browser. Otherwise somebody could request a link in your name that leads to
their own site.

For a quick test in a network you trust (the connection isn't encrypted), change
the port in `docker-compose.yml` to `"8080:8080"` and set the machine's address:

```sh
WEB_BASE_URL=http://192.168.1.50:8080   # in .env
```

For everything else, put nginx in front and set `WEB_BASE_URL` to the public
`https://` address:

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
