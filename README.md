# matrix-bot

Discord-like **roles** for Matrix. You give people roles, and the roles decide
which rooms they are in and which power level they have there. The bot keeps
rooms, bans and the structure of your space in line with its SQLite database,
which is the single source of truth. It works with any homeserver and only uses
the normal client API.

**Contents:** [Features](#features) · [Disclaimer](#disclaimer) ·
[Installation](#installation) · [Setup](#setup) · [How it behaves](#how-it-behaves) ·
[Web UI](#web-ui) · [Commands](#commands) · [Configuration](#configuration) ·
[Troubleshooting](#troubleshooting) · [Development](#development)

## Features

- **Roles:** a role gives access to rooms, with a power level per room. With
  several roles, the highest level counts.
- **Automatic access:** people are invited to the rooms of their roles and
  removed from rooms they have no role for. Levels changed by hand are reset.
- **Default role:** everyone who joins your space gets it, and with it access to
  the open rooms.
- **Bans everywhere at once**, permanent or for a time, with a direct message
  to the banned person.
- **Spaces:** arrange rooms and subspaces, and optionally keep a separate
  management space that lists every managed room.
- **Web UI** for everything, including an access grid of all rooms and roles.
- **Chat commands** for admins, and a help room for everyone with private replies.
- **Audit log** of every change and command.
- **Rate limits respected:** changes are collected and sent in batches.

The design and the reasoning behind it are in [`docs/DESIGN.md`](docs/DESIGN.md).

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

## Installation

You need Docker and a normal Matrix account for the bot. Images are published for
`linux/amd64` and `linux/arm64`.

```sh
git clone https://github.com/Luchse0404/matrix-bot.git
cd matrix-bot
cp .env.example .env                         # a hidden file, see it with ls -a
nano .env                                    # fill in the required settings
mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
docker compose up -d
docker compose logs -f matrix-bot            # "Initial sync done" means it's running
```

These settings are required in `.env`:

| Setting | Meaning |
|---|---|
| `MATRIX_HOMESERVER` | Address of the bot's homeserver, e.g. `https://matrix.example.org` |
| `MATRIX_USER_ID` | The bot's account, e.g. `@rolebot:example.org` |
| `MATRIX_PASSWORD` or `MATRIX_ACCESS_TOKEN` | One of the two. With a password, the bot logs in once and stores its own token. |
| `BOT_INITIAL_CONTROLLERS` | The first admins, separated by commas. Only used while there are no admins; afterwards you manage them in the web UI. |

If the homeserver runs on the same machine, use its normal address: inside the
container, `localhost` is the container itself.

> **One community, one instance, one bot account.** Each instance manages exactly
> one community (one root space) and needs its own bot account. Don't let two
> instances use the same account: they can reject each other's invites, which
> makes the bot leave the room, and they endlessly overwrite each other's changes
> in rooms both manage. For another community, set up a second instance with its
> own account, `.env`, `data` folder and port, and never manage the same room
> with both.

**Building the image yourself:** comment out `image:` and activate `build: .` in
`docker-compose.yml`, then run `docker compose up -d --build`.

### Updating and backups

Everything the bot knows is in the `data` folder. Stop the bot before you copy it:

```sh
docker compose stop
sudo cp -a data data-backup

git pull
docker compose pull && docker compose up -d   # published image
docker compose up -d --build                  # or: your own build
```

The database is updated automatically at startup.

## Setup

### 1. Let the bot into your rooms

In your community space and every room the bot should manage:

1. Invite the bot **from an admin's account**. It joins by itself. Invites from
   anyone else are rejected.
2. Give the bot power level **90**. You, the owners, keep **100**.
3. Lower the level needed to **change permissions** to **90**. New rooms require
   100, so without this the bot can't change anyone's level. In Element: *Room
   settings → Roles & Permissions*.

The bot never touches people with level 90 or higher. In room version 12,
whoever creates a room has unlimited power instead of level 100; the bot knows
that and leaves them alone too.

### 2. Log in to the web UI

Open `http://127.0.0.1:8080` on the machine running the bot and enter your Matrix
ID. The bot sends you a login link by direct message; accept its invite first.
See [Web UI](#web-ui) for access from other devices.

### 3. Choose the special rooms

Under **Settings**. The bot must already be in the room.

| Room | Purpose |
|---|---|
| **Root space** | Your community space. Whoever joins it becomes a member. Rooms already in it are imported into the **Spaces** page. |
| **Command room** | A private room where admins send commands. Leave it unmanaged, or give a role access first. |
| **Help room** (optional) | Commands for everyone. Give the bot at least the level for deleting messages (usually 50). |
| **Management space** (optional) | A space for admins. Every managed room and subspace is added to it. It stays separate from the root space. |

- The command and help rooms must be **unencrypted**, because the bot can't read
  encrypted messages. Encryption can't be turned off again, and some clients
  turn it on by default for new private rooms. Other rooms may be encrypted.
- In the root space, levels below 90 that were set by hand are reset, because
  levels come from roles.

### 4. Create roles and manage rooms

In the web UI, or in the command room:

```
!role create members
!room grant "General" "Events" members 0
!room manage General
!room manage Events
!give @alice:example.org members
```

> **Give a role access before you manage a room.** In a managed room, everyone
> below level 90 without a matching role is kicked.

To open a room to everyone, give the default role `everyone` access to it.

## How it behaves

| What happens | What the bot does |
|---|---|
| Someone joins the root space | Gives them the default role and invites them to its rooms |
| Someone gets or loses a role | Updates their rooms and levels within seconds |
| Someone leaves a managed room | Invites them back |
| They reject that invite | Leaves it at that, until they send `!reinvite` in the help room |
| Someone leaves the root space | Removes them from every managed room. Their roles are deleted after 7 days; if they return earlier, everything is restored. |
| A level is changed by hand | Resets it to what the roles say |
| Someone is banned | Bans them in the root space and every managed room, and sends members the reason, duration and end date |
| A ban ends or is lifted | Unbans them everywhere and invites them back. Their roles are kept. |
| The bot is removed from a room, or the room is deleted | Drops the room from its list. If roles or a place in a space are set up, it's kept under **Rooms → The bot is no longer in**, until you invite the bot again or remove it. |
| A moderator bans someone by hand in one room | Leaves that ban alone |

Every managed room is also checked in full every 15 minutes.

**Direct messages** from the bot (login links, replies, ban messages) arrive in a
room where only the bot can write. It accepts no commands there.

## Web UI

| Page | What you can do |
|---|---|
| **Overview** | Status, and rooms where the bot is missing permissions |
| **Access grid** | Every managed room against every role: set many levels at once |
| **Roles** | Create, rename, describe and delete roles, choose the default role |
| **Users** | Roles, rooms, actual levels and ban status of a person |
| **Rooms** | Manage or stop managing a room, give roles access, set a template |
| **Spaces** | Arrange the root space: move, sort, take out and create rooms and subspaces |
| **Bans** | Ban for a time or permanently, and lift bans |
| **Templates** | Reusable permission settings for rooms, such as who may send messages, invite or kick |
| **Admins** | Add and remove admins. Only admins can log in, use commands and ban. |
| **Settings** | Special rooms, when help room commands are deleted (default `1h`, `0` = never), time zone for ban messages (default `Europe/Berlin`) |
| **Audit log** | Every change and command, with who did it |

Login links work once and expire after 15 minutes. You stay logged in for 30 days.

**Room order:** moving a room to another position shifts the others. The order
follows the Matrix specification, and clients such as Sable show it. Element's
room list may show a different order.

### From other devices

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

## Commands

Rooms can be named by ID, alias or a unique part of their name, and users by
their full Matrix ID. Put names with spaces in quotes. `<…>` is required, `[…]`
is optional.

### Command room (admins only)

| Command | What it does |
|---|---|
| `!help [command]` | List commands, or explain one |
| `!status` | Overview, pending updates and rooms with problems |
| `!sync [room]` | Check one room or all rooms right now |
| `!role list` | All roles |
| `!role info <role>` | Members and rooms of a role |
| `!role create <name> [description]` | Create a role |
| `!role rename <old> <new>` | Rename a role |
| `!role delete <role> confirm` | Delete a role |
| `!role default <role>` | Choose the role new members get |
| `!give <@user> <role…>` | Give one or more roles |
| `!take <@user> <role…>` | Take one or more roles |
| `!user info <@user>` | Roles, rooms, levels and ban status |
| `!room list` | Managed and unmanaged rooms |
| `!room info <room>` | Roles, template and problems of a room |
| `!room manage <room>` | Start managing a room |
| `!room unmanage <room>` | Stop managing it; nothing in the room changes |
| `!room forget <room>` | Delete a room the bot is no longer in, with its setup |
| `!room grant <room…> <role> [level]` | Give a role access to rooms (level 0 to 89, default 0) |
| `!room revoke <room…> <role>` | Remove that access |
| `!room template <room> <template>` | Set a template, or `none` |
| `!templates` | List templates |
| `!room create <name> [space]` | Create a managed room |
| `!space create <name> [space]` | Create a managed subspace |
| `!space tree` | Show the structure of the root space |
| `!space add <space> <room…>` | Put rooms into a space |
| `!space remove <room…>` | Take rooms out of the structure |
| `!space order <room> <position>` | Move a room to a position, starting at 1 |
| `!ban <@user> [duration] [reason]` | Ban everywhere, e.g. `!ban @eve:example.org 7d spam`. Durations: `30m`, `12h`, `7d`, `2w` |
| `!unban <@user>` | Lift a ban everywhere |
| `!bans` | List bans with reason and time left |
| `!admins` | List admins |

Admins can also send `!setup <command|help|root|management>` in any room the bot is
in, instead of choosing it under **Settings**. Many clients can't send messages in
a space, so use the web UI for the two spaces.

### Help room (everyone)

| Command | What it does |
|---|---|
| `!help` | What the bot does |
| `!myroles` | Your roles and rooms |
| `!reinvite` | Get invited again to every room your roles allow (every 10 minutes) |

The bot answers by direct message, marks the command with ✅ and deletes it after
the time set under **Settings**. People who aren't admins get five commands per
minute.

## Configuration

Optional settings in `.env`. Run `docker compose up -d` after a change.

| Setting | Default | Meaning |
|---|---|---|
| `WEB_BASE_URL` | `http://localhost:8080` | Address used in login links |
| `WEB_PORT` | `8080` | Port inside the container. To use another port on your machine, change the left number in `docker-compose.yml` instead. |
| `SESSION_DAYS` | `30` | How long you stay logged in |
| `LOGIN_LINK_MINUTES` | `15` | How long a login link works |
| `GRACE_DAYS` | `7` | When roles are deleted after someone leaves the root space |
| `MAX_POWER_LEVEL` | `89` | Highest level a role can give |
| `NEW_ROOM_VERSION` | `11` | Version of rooms the bot creates. In 12 and later, the bot as creator would have unlimited power. |
| `RECONCILE_DEBOUNCE_SECONDS` | `5` | How long changes are collected before they're applied |
| `FULL_SWEEP_MINUTES` | `15` | How often every managed room is checked in full |
| `WRITE_RATE_PER_SECOND` | `1.0` | The bot's own speed limit for changes |
| `WRITE_BURST` | `10` | Changes it may send at once before that limit applies |
| `SYNC_TIMEOUT_SECONDS` | `30` | How long it waits for new events per request |
| `LOG_LEVEL` | `INFO` | `DEBUG` shows more |

### Homeserver rate limits

The bot waits as long as the homeserver asks, so slow invites or bans usually come
from there. By default, Synapse lets one person receive about 5 invites at once and
then one every 5 to 6 minutes. A user's own homeserver may limit invites as well.

If you run Synapse yourself, you can exempt the bot. Run this inside the Synapse
container, with the access token of a **server admin**:

```sh
curl -X POST -H "Authorization: Bearer <admin token>" \
  "http://localhost:8008/_synapse/admin/v1/users/@rolebot:example.org/override_ratelimit" \
  -d '{"messages_per_second": 0, "burst_count": 0}'
```

`0` means no limit. The same address with `-X DELETE` undoes it.

## Troubleshooting

- **The bot doesn't join:** the invite must come from an admin listed under
  **Admins**.
- **The bot doesn't answer:** check that the room is unencrypted and set as the
  command or help room. Commands from people who aren't admins are ignored in the
  command room. Messages sent while the bot was offline aren't answered.
- **Levels aren't changed:** see the **Overview** page or `!status`. Usually
  "change permissions" still requires 100.
- **"Configuration error" in the log:** a value in `.env` is missing or invalid.
- **"unable to open database file":** run `sudo chown 1000:1000 data`.
- **Health check:** `http://127.0.0.1:8080/healthz`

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
