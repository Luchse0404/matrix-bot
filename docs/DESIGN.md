# matrix-bot — Design

Status: **agreed**, being built

A Matrix bot that adds Discord-like **roles** on top of Matrix power levels and
room membership. It works with any homeserver and uses a SQLite database as the
single source of truth.

---

## 1. Goals

- Model roles like Discord: users have roles, and each role grants access to
  rooms and a power level (PL) in each of them.
- The **database is authoritative**. The bot keeps reconciling every managed
  room towards what the database says, and reverts any manual drift.
- Work with any homeserver. Use only the standard client-server API: no admin
  APIs and no appservice registration.
- Keep API traffic low: batch changes and respect rate limits.
- Ship as one Docker image for `linux/amd64` and `linux/arm64`.

Out of scope: end-to-end encryption (the bot is a normal user, and managed rooms
are not encrypted, or at least the bot doesn't need to read them).

## 2. Power hierarchy

| Who                    | PL  | Managed by bot |
|------------------------|-----|----------------|
| Owners (you + friend)  | 100 | no             |
| Bot                    | 90  | –              |
| Everyone else          | 0–89| yes            |

- The bot only assigns levels from **0 to 89**. If it gave someone 90, that
  person would be equal to the bot, and the bot could never lower them again.
- The bot never touches users with PL ≥ 90. Matrix wouldn't allow it anyway.
- **Room requirement:** the bot can only change power levels if sending
  `m.room.power_levels` requires **≤ 90**. New rooms default to 100, so lower it
  when giving the bot PL 90 (Element: *Room settings → Roles & Permissions →
  Change permissions*). The bot logs a warning for rooms where this is missing.
- **Room version 12+:** room creators have unlimited power and are not listed in
  the power levels at all. The bot recognises creators (including
  `additional_creators`), never touches them and never adds them to the list.

## 3. Spaces

- **Management space**: a flat list with every managed room and subspace as a
  direct child. Only owners and the bot are members. It's used to find rooms and
  as the bot's working area.
- **Root space**: the public, organised space where users live. Its tree
  (subspaces → rooms) is stored in the database and kept in place by the bot.
  Anyone can join it.
- **Command room**: a room where *bot controllers* give chat commands.
- **Help room**: a public room in the root space where the bot listens to
  **everyone**, for self-service commands such as `!reinvite`. It answers by
  direct message, see section 8.

## 4. Data model (SQLite)

```
users            user_id PK, display_name, first_seen, left_root_at NULL
roles            id PK, name UNIQUE, description, color, is_default BOOL
user_roles       user_id FK, role_id FK                      PK(user_id, role_id)
templates        id PK, name UNIQUE, power_levels JSON       -- thresholds, see §6
rooms            room_id PK, name, is_space BOOL, template_id FK NULL,
                 managed BOOL
room_roles       room_id FK, role_id FK, power_level 0..89   PK(room_id, role_id)
observed_levels  room_id FK, user_id, power_level, seen_at   PK(room_id, user_id)
                 -- every PL actually present in each room, including 90/100,
                 -- refreshed from sync; used for display only
hierarchy        child_id PK FK(rooms), parent_id FK(rooms) NULL, position
                 -- root-space tree; NULL parent = explicitly taken out
controllers      user_id PK                                  -- who may command the bot
settings         key PK, value                               -- root/mgmt/command room ids, grace days, …
bans             user_id PK, reason, banned_by, created_at, expires_at NULL
                 -- applied to every managed room; NULL expires_at = permanent
direct_rooms     user_id PK, room_id UNIQUE, created_at     -- bot's DMs (replies, login links)
pending_deletions  event_id PK, room_id, sent_at           -- help room commands to delete
web_sessions     token_hash PK, user_id, created_at, expires_at
audit_log        id, ts, actor, action, details JSON
```

The rules follow directly from these tables:

- **Access**: user *U* belongs in room *R* if *U* has at least one role with a
  `room_roles` row for *R*.
- **Power level**: *U*'s PL in *R* is the **highest** `power_level` among *U*'s
  roles that have a row for *R*. Levels are set per room, with no inheritance
  from spaces.
- **Open rooms** are simply rooms that have a `room_roles` row for the default
  role. They need no special flag.

## 5. User lifecycle

| Event | Bot reaction |
|-------|--------------|
| New user joins the root space | Create the `users` row and give them the **default role**. They're invited to all open rooms. |
| User leaves a managed room (not the root space) | **Re-invite** them straight away, with no backoff. |
| User **rejects** that invite | No further automatic invite (prevents a loop). The user can write `!reinvite` in the help room to be invited to all rooms they're entitled to. |
| User leaves the root space (also: rejects the root invite, or is kicked from it by someone other than the bot) | Set `left_root_at` and **kick** them from every managed room and subspace. They lose all access. |
| User rejoins the root space within 7 days | Clear `left_root_at`. Their roles are still there, so their access is restored. |
| 7 days after leaving | Delete their `user_roles` (and the `users` row). The grace period is `GRACE_DAYS`. |
| User is on the ban list | **Ban** them in the root space and every managed room. Removing them from the list unbans them everywhere and invites them back where their roles allow. Their roles are kept. |
| Timed ban expires | Housekeeping (once a minute) deletes the ban; the bot then lifts it everywhere as above. |
| User is in a room without a matching role | Kick them (unless their PL ≥ 90). |

How it works:
- The lifecycle is **state-driven**: whenever the root space's members change,
  and after every start, the member list is compared with the `users` table. So
  joins and leaves that happen while the bot is offline are picked up too.
- A `leave` sent by the bot itself (an unban or a revoked invite) is never
  treated as leaving.
- A default role named `everyone` is created at startup if no default role
  exists.
- **Timed bans:** a ban can have an expiry time. Only admins (the controllers
  listed in the web UI) can ban, with `!ban <@user> [duration] [reason]`. Bans a
  moderator makes by hand in a single room stay untouched by the bot.
- **Ban message:** a banned user gets a direct message with the reason, duration
  and end date (time zone under **Settings**, default `Europe/Berlin`). It is
  sent in the background and may fail; the ban applies either way. Users who
  were never registered in the community don't get one, and there is no message
  when a ban ends.

## 6. Room templates

A template holds everything in `m.room.power_levels` *except* `users`:
`events_default`, `state_default`, `users_default`, `invite`, `kick`, `ban`,
`redact`, `notifications`, `events{}`. Each room points to one template, for
example *Announcement*, *Discussion* or *Staff*. The bot builds the full
power-levels event from the template and the `users` map worked out from the
database.

## 7. Reconciler (the core)

The reconciler is the only part that writes to Matrix. Everything else (chat
commands, the web UI, sync events) just marks rooms as **dirty**.

```
DB change / Matrix event ──► dirty-room set ──► debounce (≈5 s) ──► reconcile(room)
                                                    ▲
                      periodic full sweep (≈15 min) ┘
```

`reconcile(room)`:
1. Work out the desired state from the database: the member set, and the
   `power_levels` content built from the template and computed user levels.
   Entries for users with PL ≥ 90 are kept as they are.
2. Read the current state from the sync cache.
3. Compare them and send, in this order:
   - **at most one** `m.room.power_levels` event, which covers every user change
     in that room;
   - unbans, bans, kicks and invites.

After each successful action the bot updates its cache straight away, so a
second pass before the server echoes the change doesn't repeat it. Failed
actions are logged and skipped; the next pass tries again.

**Bans:** the bot bans everyone on the ban list and lifts only bans it placed
itself. Bans a moderator makes by hand in a single room are left alone.

Rate limiting:
- All writes take a token from one token bucket (`WRITE_RATE_PER_SECOND`,
  `WRITE_BURST`).
- A `429 M_LIMIT_EXCEEDED` with a wait of up to 30 s pauses **all** requests
  for exactly that long, then retries.
- Longer waits usually come from a narrow limit, such as how many invites one
  user may receive. Those don't block the bot: only that action is deferred,
  and the room is checked again once the wait is over.
- Because of the debounce, a bulk change (for example 50 users getting a role)
  becomes one power-levels event per affected room.

Sync: the bot runs its own `/sync` loop and processes events strictly in order.
On startup it does a full sync, then reads the state of every managed room
directly, because homeservers may serve a cached initial sync for a short while
after a restart.

Room hierarchy: after each batch the reconciler also keeps the space links in
line with the `hierarchy` table (`matrix_bot/reconcile/hierarchy.py`):
- In every space of the tree (the root space plus every subspace reachable from
  it), `m.space.child` events match the rows, with `order` set from the
  position (zero-padded, so it sorts as text).
- Managed child rooms get an `m.space.parent` (canonical) for their parent.
  Links to other spaces of the tree are removed when a room moves.
- The management space gets every managed room and subspace as a flat child list.
  It is **add-only**, with one exception: the root space and the management space
  stay separate, so links between the two are removed.
- Positions count 1, 2, 3, … in every space. Moving a room shifts the others,
  leaving a space closes the gap, and duplicates are renumbered.
- Choosing another root space stops managing the previous one. Otherwise it would
  be an ordinary managed space without roles, and everyone would be kicked.

Safety rules, so a fresh setup can't wipe an existing structure:
- Rooms the bot doesn't know are never removed from a space.
- A known room without a row that appears as a child of a tree space is
  **imported**: a row is created for it instead of removing it. This happens
  automatically when the root space is set up, and later when admins add rooms
  in their client.
- Only rows decide removals: a room with a row under another parent, or a row
  with no parent (`!space remove`), is removed from the other tree spaces and
  isn't imported again.

Batches handle the root space first, because that's where people join and where
bans matter most.

## 8. Interfaces

The backend offers one service layer (`matrix_bot/services.py`). Both interfaces
use only that layer: every change is written to the database, recorded in the
audit log, and the affected rooms are marked for the reconciler.

Commands are plain `!` messages, which work in every Matrix client. The syntax
sits behind a small interface (`CommandSyntax`) and all commands are described
in a registry, so another syntax or client-side command menus (MSC4391, still a
proposal) can be added later without changing the commands. Replies are
`m.notice` messages sent as replies to the command.

Rooms are named by ID, alias or a unique part of their name (quote names with
spaces). Role names are case-insensitive; users are full Matrix IDs.

### Setup (admins, any room)
```
!setup command | help | root | management   # run inside the room in question
```

### Command room (admins only; others are ignored silently)
```
!help [command]                   !status            !sync [room]
!role list | info <role> | create <name> [description] | rename <old> <new>
!role delete <role> confirm       !role default <role>
!give <@user> <role…>             !take <@user> <role…>          !user info <@user>
!room list | info <room> | manage <room> | unmanage <room>
!room grant <room…> <role> [level]                 !room revoke <room…> <role>
!room template <room> <template|none>              !templates
!ban <@user> [duration] [reason]  !unban <@user>    !bans          !admins
!room create <name> [space]       !space create <name> [space]
!space tree                       !space add <space> <room…>     !space remove <room…>
!space order <room> <position>
```
Admins are added and removed in the web UI only; `!admins` just lists them.
`BOT_INITIAL_CONTROLLERS` only seeds the first admins while there are none, so a
removed admin doesn't come back on the next restart.

### Help room (everyone)
```
!help        !myroles        !reinvite   # once every 10 minutes per user
```
- **Private replies:** the bot answers by direct message and marks the command
  with ✅. If the message can't be delivered, it only says so in the help room,
  without any personal details.
- **Deletion:** commands are deleted from the help room after a time set under
  **Settings** (default `1h`, `0` = never). Changing it also applies to commands
  already sent. Pending deletions survive a restart.
- **Direct message rooms are read-only for the user:** sending anything, changing
  the room and inviting all need level 100, which only the bot has. The bot
  accepts no commands there, not even from admins. Older DM rooms where the user
  can write are replaced on the next message. Before creating a room, the bot looks
  for an existing one: created by itself, named "Role bot", read-only, with only
  that user. So a lost database doesn't lead to a second chat. If the homeserver
  can't be asked, the message fails instead. If a user leaves, they're invited
  to the same room again instead of a new one.
- **Flood protection:** users who aren't admins get five commands per minute;
  anything beyond that is ignored.

### Command log
Every command in the command room and help room is recorded in the audit log as
`command`, with the sender, text, room and result (`ok`, `refused`, `wrong usage`,
`unknown command`, `not an admin`, `failed`). It stays there after the message
is deleted. Commands ignored by the flood protection only appear in the bot's
log output.

### Web UI
- FastAPI with server-rendered Jinja2 pages and plain HTML forms. No JavaScript
  build step and no external resources (CDNs, fonts), so it works offline.
- Runs **locally** by default (`http://localhost:8080`). It can be published
  behind a reverse proxy (nginx); `WEB_BASE_URL` sets the public address used in
  login links, and cookies are only marked `Secure` when that address is HTTPS.
- **Login:** the admin enters their Matrix ID, and the bot sends a **one-time
  link** (valid 15 minutes) by DM. Every request gets the same answer, so the page
  doesn't reveal who is an admin, and links are sent at most once a minute per
  user. Opening the link shows a confirmation page; only its **Log in** button
  uses the link. Homeservers and clients fetch links for URL previews, so a link
  that logged in on GET would be used up before the admin clicks it.
- After login, an `HttpOnly`, `SameSite=Lax` session cookie (plus `Secure`
  behind HTTPS) keeps the admin signed in for **30 days**, not extended by use.
  Sessions are stored server-side (hashed) and end as soon as the user is
  removed as admin.
- Every form carries a CSRF token derived from the session.
- DM rooms are kept in `direct_rooms` and never registered as community rooms.
- Pages: overview (status and problems), **access grid** (managed rooms × roles,
  edit many power levels at once), roles, users (role checkboxes), rooms,
  bans, templates (JSON editor with validation), admins, settings (root /
  command / help room / management space), **spaces** (the tree: move rooms
  between spaces, order them, take them out, create rooms and subspaces) and
  the audit log.

## 9. Adding rooms

- **Adopt**: a controller invites the bot into an existing room and gives it
  PL 90. The bot joins, registers the room (unmanaged until it's set up) and
  adds it to the management space.
- Subspaces are treated exactly like rooms: same role access, re-invites,
  templates and kicks.
- **Create**: the web UI or chat can create new rooms and subspaces, optionally
  inside a space. They are invite-only, managed straight away, and every admin
  is invited.
  - By default they use **room version 11**, with the admins at PL 100 and the
    bot at 90, and "change permissions" set to 90.
  - Room version 12 makes the creator (here the bot) all-powerful, which would
    break "owners above the bot". If `NEW_ROOM_VERSION` is set to 12 or later,
    the admins are added as additional creators instead, so they keep full
    control, but nobody can outrank the bot in those rooms.

- **Leaving a room:** the bot compares its list with the rooms it is really in at
  startup, whenever it leaves a room, and about once a minute (homeservers may send
  no event when a server admin deletes a room). Rooms without any
  setup (roles, template, place in a space, special role) are dropped. Others are
  kept and shown separately, so an accidental kick doesn't lose the setup.
  Removing such a room by hand also takes it out of the spaces.

## 10. Bot account and language

- The bot is a normal Matrix account. It logs in with either
  `MATRIX_ACCESS_TOKEN` or `MATRIX_USER_ID` + `MATRIX_PASSWORD`. After a
  password login it stores the token and device ID in the database, so restarts
  don't create new devices.
- All chat replies and the web UI are in English.

## 11. Tech stack and layout

- Python 3.12, a small built-in Matrix client on `httpx` (no E2EE), FastAPI +
  uvicorn, SQLAlchemy 2 (async, aiosqlite), Alembic. `mautrix` was dropped: it
  hides the server's retry time on rate limits and runs event handlers
  concurrently, which breaks an ordered state cache.
- One process: the Matrix sync loop, the reconciler and the web server run as
  asyncio tasks. SQLite runs in WAL mode on a mounted volume `/data`.
- Docker: `python:3.12-slim`. GitHub Actions builds the image for amd64 and
  arm64 with `buildx` and publishes it to `ghcr.io`.

```
matrix_bot/
  config.py        # env/YAML config
  db/              # models, session, alembic migrations
  services.py      # roles, users, rooms, bans, status – business logic
  lifecycle.py     # root-space membership, grace period, ban expiry
  matrix/          # client + rate limiter, state cache, sync loop, login
  reconcile/       # snapshot (DB), plan (pure rules), reconciler (worker)
  commands/        # framework (syntax, registry), built-in commands, dispatcher
  web/             # FastAPI app, templates, auth
  __main__.py
Dockerfile
docker-compose.yml
.github/workflows/docker.yml
```

## 12. Build phases (all built)

1. Project skeleton, config, database models and migrations, Docker
   multi-arch build and CI.
2. Matrix client, sync cache, reconciler (power levels and membership), rate
   limiter.
3. User lifecycle: default role, re-invites, leaving the root space, 7-day
   cleanup.
4. Chat commands.
5. Web UI and login.
6. Templates and root-space hierarchy management.

## 13. Open points

None at the moment.
