# matrix-bot

Discord-like **roles** for Matrix. A bot keeps power levels, room access, bans
and the space hierarchy in line with a SQLite database, which is the single
source of truth. It works with any homeserver and uses only the normal client
API.

See [`docs/DESIGN.md`](docs/DESIGN.md) for the full design.

> **Status:** phase 1 of 6 (skeleton, database, Docker). The bot doesn't touch
> Matrix yet.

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
Give the bot power level **90** in every room it should manage. The owners keep
**100**.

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

## License

AGPL-3.0-or-later
