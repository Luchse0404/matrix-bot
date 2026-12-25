"""Web UI: server-rendered pages and plain HTML forms (no JavaScript build, no CDN).

Every form posts back and is redirected to a page (POST-redirect-GET); the result is
shown as a short message. All changes go through Services, like chat commands.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import text

from matrix_bot import __version__
from matrix_bot.db import Database
from matrix_bot.services import (
    ServiceError,
    Services,
    format_timedelta,
    parse_duration,
)
from matrix_bot.web.auth import Auth

log = logging.getLogger(__name__)

COOKIE = "mb_session"
TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@dataclass
class WebDeps:
    db: Database
    services: Services | None = None  # None: only /healthz (used by early tests)
    auth: Auth | None = None
    cookie_secure: bool = False
    session_days: int = 30


class LoginRequired(Exception):
    pass


class CsrfFailed(Exception):
    pass


def create_app(deps: WebDeps | Database) -> FastAPI:
    if isinstance(deps, Database):
        deps = WebDeps(db=deps)
    app = FastAPI(
        title="matrix-bot", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    db = deps.db

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        async with db.session() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ok", "version": __version__}

    if deps.services is None or deps.auth is None:
        return app
    services, auth = deps.services, deps.auth

    TEMPLATES.env.filters["ago"] = lambda dt: _ago(dt, services.clock())
    TEMPLATES.env.filters["left"] = lambda dt: format_timedelta(dt - services.clock())
    TEMPLATES.env.filters["label"] = lambda room_id, name=None: services.room_label(room_id, name)
    TEMPLATES.env.filters["is_gone"] = services.is_gone
    TEMPLATES.env.filters["q"] = lambda value: quote(str(value), safe="")

    # ------------------------------------------------------------------ helpers

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired) -> Response:
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed) -> Response:
        return HTMLResponse("Form expired. Go back, reload the page and try again.", 400)

    async def admin(request: Request) -> tuple[str, str]:
        session = request.cookies.get(COOKIE)
        user = await auth.session_user(session)
        if user is None or session is None:
            raise LoginRequired
        return user, session

    async def form(request: Request, session: str) -> dict[str, Any]:
        data = await request.form()
        if not auth.check_csrf(session, str(data.get("csrf") or "")):
            raise CsrfFailed
        return {k: (data.getlist(k) if len(data.getlist(k)) > 1 else v) for k, v in data.items()}

    def page(request: Request, tpl: str, user: str, session: str, **context: Any) -> Response:
        return TEMPLATES.TemplateResponse(
            request,
            tpl,
            {
                "user": user,
                "csrf": auth.csrf_token(session),
                "msg": request.query_params.get("msg"),
                "error": request.query_params.get("error"),
                "version": __version__,
                **context,
            },
        )

    def back(path: str, *, msg: str = "", error: str = "") -> Response:
        params = {k: v for k, v in (("msg", msg), ("error", error)) if v}
        sep = "&" if "?" in path else "?"
        return RedirectResponse(path + (sep + urlencode(params) if params else ""), 303)

    async def run(path: str, action) -> Response:  # type: ignore[no-untyped-def]
        try:
            change = await action
        except ServiceError as e:
            return back(path, error=str(e))
        message = change.message
        if change.rooms:
            message += f" Updating {change.room_count}."
        return back(path, msg=message)

    # ------------------------------------------------------------------ login

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request) -> Response:
        sent = request.query_params.get("sent") == "1"
        return TEMPLATES.TemplateResponse(request, "login.html", {"sent": sent})

    @app.post("/login")
    async def login_request(request: Request) -> Response:
        data = await request.form()
        user_id = str(data.get("user_id") or "")
        try:
            await auth.request_link(user_id)
        except Exception:
            log.exception("Sending a login link to %r failed", user_id)
        return RedirectResponse("/login?sent=1", 303)  # same answer for everyone

    @app.get("/login/{token}", response_class=HTMLResponse)
    async def login_confirm(request: Request, token: str) -> Response:
        user = await auth.link_user(token)
        return TEMPLATES.TemplateResponse(
            request, "login_confirm.html", {"token": token, "link_user": user}
        )

    @app.post("/login/{token}")
    async def login_redeem(request: Request, token: str) -> Response:
        session = await auth.redeem(token)
        if session is None:
            return RedirectResponse(f"/login/{quote(token, safe='')}", 303)
        response = RedirectResponse("/", 303)
        response.set_cookie(
            COOKIE,
            session,
            max_age=deps.session_days * 86400,
            httponly=True,
            secure=deps.cookie_secure,
            samesite="lax",
            path="/",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        user, session = await admin(request)
        await form(request, session)
        await auth.logout(session)
        response = RedirectResponse("/login", 303)
        response.delete_cookie(COOKIE, path="/")
        return response

    # ------------------------------------------------------------------ dashboard

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        user, session = await admin(request)
        return page(
            request,
            "dashboard.html",
            user,
            session,
            status=await services.status(),
            roles=await services.list_roles(),
        )

    @app.post("/sync")
    async def sync_all(request: Request) -> Response:
        user, session = await admin(request)
        await form(request, session)
        return back("/", msg=services.sync().message)

    # ------------------------------------------------------------------ roles

    @app.get("/roles", response_class=HTMLResponse)
    async def roles(request: Request) -> Response:
        user, session = await admin(request)
        return page(request, "roles.html", user, session, roles=await services.list_roles())

    @app.post("/roles")
    async def role_create(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        return await run(
            "/roles",
            services.create_role(
                str(f.get("name", "")).strip(), str(f.get("description", "")).strip(), user
            ),
        )

    @app.get("/roles/{name}", response_class=HTMLResponse)
    async def role(request: Request, name: str) -> Response:
        user, session = await admin(request)
        try:
            info = await services.role_info(name)
        except ServiceError as e:
            return back("/roles", error=str(e))
        return page(request, "role.html", user, session, info=info)

    @app.post("/roles/{name}")
    async def role_update(request: Request, name: str) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        action = f.get("action")
        here = f"/roles/{quote(name, safe='')}"
        if action == "rename":
            new = str(f.get("new_name", "")).strip()
            try:
                change = await services.rename_role(name, new, user)
            except ServiceError as e:
                return back(here, error=str(e))
            return back(f"/roles/{quote(new, safe='')}", msg=change.message)
        if action == "describe":
            return await run(
                here,
                services.set_role_description(name, str(f.get("description", "")).strip(), user),
            )
        if action == "default":
            return await run(here, services.set_default_role(name, user))
        if action == "delete":
            if f.get("confirm") != name:
                return back(here, error="Type the role's name to confirm the deletion.")
            return await run("/roles", services.delete_role(name, user))
        if action == "add_member":
            return await run(
                here, services.give_roles(str(f.get("user_id", "")).strip(), [name], user)
            )
        if action == "remove_member":
            return await run(here, services.take_roles(str(f.get("user_id", "")), [name], user))
        return back(here, error="Unknown action.")

    # ------------------------------------------------------------------ users

    @app.get("/users", response_class=HTMLResponse)
    async def users(request: Request) -> Response:
        user, session = await admin(request)
        query = request.query_params.get("q", "").strip()
        return page(
            request,
            "users.html",
            user,
            session,
            users=await services.list_users(query),
            query=query,
        )

    @app.get("/users/{user_id}", response_class=HTMLResponse)
    async def user_page(request: Request, user_id: str) -> Response:
        user, session = await admin(request)
        try:
            info = await services.user_info(user_id)
        except ServiceError as e:
            return back("/users", error=str(e))
        return page(
            request, "user.html", user, session, info=info, all_roles=await services.list_roles()
        )

    @app.post("/users/{user_id}")
    async def user_update(request: Request, user_id: str) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        here = f"/users/{quote(user_id, safe='')}"
        wanted = set(_as_list(f.get("roles")))
        try:
            current = set((await services.user_info(user_id)).roles)
        except ServiceError as e:
            return back("/users", error=str(e))
        messages = []
        try:
            if add := sorted(wanted - current):
                messages.append((await services.give_roles(user_id, add, user)).message)
            if remove := sorted(current - wanted):
                messages.append((await services.take_roles(user_id, remove, user)).message)
        except ServiceError as e:
            return back(here, error=str(e))
        return back(here, msg=" ".join(messages) or "Nothing changed.")

    # ------------------------------------------------------------------ rooms

    @app.get("/rooms", response_class=HTMLResponse)
    async def rooms(request: Request) -> Response:
        user, session = await admin(request)
        managed, unmanaged = await services.list_rooms()
        return page(
            request,
            "rooms.html",
            user,
            session,
            managed=managed,
            unmanaged=unmanaged,
            gone=await services.gone_rooms(),
        )

    @app.get("/rooms/{room_id}", response_class=HTMLResponse)
    async def room(request: Request, room_id: str) -> Response:
        user, session = await admin(request)
        try:
            info = await services.room_info(room_id)
        except ServiceError as e:
            return back("/rooms", error=str(e))
        return page(
            request,
            "room.html",
            user,
            session,
            info=info,
            gone=services.is_gone(room_id),
            from_tree=request.query_params.get("from") == "tree",
            all_roles=await services.list_roles(),
            templates=await services.list_templates(),
            max_level=services.max_level,
        )

    @app.post("/rooms/{room_id}")
    async def room_update(request: Request, room_id: str) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        here = f"/rooms/{quote(room_id, safe='')}"
        if request.query_params.get("from") == "tree":
            here += "?from=tree"  # keep the way back to the Spaces page
        action = f.get("action")
        if action == "forget":
            try:
                change = await services.forget_room(room_id, user)
            except ServiceError as e:
                return back(here, error=str(e))
            from_tree = request.query_params.get("from") == "tree"
            return back("/tree" if from_tree else "/rooms", msg=change.message)
        if action in ("manage", "unmanage"):
            return await run(here, services.set_managed(room_id, action == "manage", user))
        if action == "template":
            return await run(here, services.set_template(room_id, str(f.get("template")), user))
        if action == "grant":
            try:
                level = int(str(f.get("level") or "0"))
            except ValueError:
                return back(here, error="The level must be a number.")
            return await run(here, services.grant([room_id], str(f.get("role")), level, user))
        if action == "revoke":
            return await run(here, services.revoke([room_id], str(f.get("role")), user))
        if action == "sync":
            return back(here, msg=services.sync(room_id).message)
        return back(here, error="Unknown action.")

    # ------------------------------------------------------------------ grid

    @app.get("/grid", response_class=HTMLResponse)
    async def grid(request: Request) -> Response:
        user, session = await admin(request)
        return page(
            request,
            "grid.html",
            user,
            session,
            grid=await services.grid(),
            max_level=services.max_level,
        )

    @app.post("/grid")
    async def grid_save(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        wanted: dict[tuple[str, int], int | None] = {}
        for key, value in f.items():
            if not key.startswith("g|"):
                continue
            room_id, _, role_id = key[2:].rpartition("|")
            value = str(value).strip()
            try:
                wanted[(room_id, int(role_id))] = int(value) if value else None
            except ValueError:
                return back("/grid", error=f"'{value}' is not a number.")
        return await run("/grid", services.set_grid(wanted, user))

    # ------------------------------------------------------------------ bans

    @app.get("/bans", response_class=HTMLResponse)
    async def bans(request: Request) -> Response:
        user, session = await admin(request)
        return page(request, "bans.html", user, session, bans=await services.list_bans())

    @app.post("/bans")
    async def bans_update(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        if f.get("action") == "unban":
            return await run("/bans", services.unban(str(f.get("user_id")), user))
        duration_text = str(f.get("duration", "")).strip()
        try:
            duration = parse_duration(duration_text) if duration_text else None
        except ServiceError as e:
            return back("/bans", error=str(e))
        return await run(
            "/bans",
            services.ban(
                str(f.get("user_id", "")).strip(), duration, str(f.get("reason", "")).strip(), user
            ),
        )

    # ------------------------------------------------------------------ admins

    @app.get("/admins", response_class=HTMLResponse)
    async def admins(request: Request) -> Response:
        user, session = await admin(request)
        return page(request, "admins.html", user, session, admins=await services.list_admins())

    @app.post("/admins")
    async def admins_update(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        target = str(f.get("user_id", "")).strip()
        if f.get("action") == "remove":
            return await run("/admins", services.remove_admin(target, user))
        return await run("/admins", services.add_admin(target, user))

    # ------------------------------------------------------------------ templates

    @app.get("/templates", response_class=HTMLResponse)
    async def templates(request: Request) -> Response:
        user, session = await admin(request)
        return page(
            request, "templates.html", user, session, templates=await services.list_templates()
        )

    @app.get("/templates/new", response_class=HTMLResponse)
    async def template_new(request: Request) -> Response:
        user, session = await admin(request)
        return page(request, "template.html", user, session, template=None, body=EXAMPLE_TEMPLATE)

    @app.get("/templates/{template_id}", response_class=HTMLResponse)
    async def template_edit(request: Request, template_id: int) -> Response:
        user, session = await admin(request)
        try:
            template = await services.get_template(template_id)
        except ServiceError as e:
            return back("/templates", error=str(e))
        return page(
            request,
            "template.html",
            user,
            session,
            template=template,
            body=json.dumps(template.power_levels, indent=2, sort_keys=True),
        )

    @app.post("/templates")
    async def template_save(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        template_id = int(f["template_id"]) if f.get("template_id") else None
        if f.get("action") == "delete" and template_id is not None:
            return await run("/templates", services.delete_template(template_id, user))
        try:
            change = await services.save_template(
                str(f.get("name", "")), str(f.get("body", "")), user, template_id
            )
        except ServiceError as e:
            # Keep what was typed: re-render instead of redirecting.
            template = await services.get_template(template_id) if template_id else None
            return page(
                request,
                "template.html",
                user,
                session,
                template=template,
                body=str(f.get("body", "")),
                name=str(f.get("name", "")),
                error=str(e),
            )
        return back("/templates", msg=change.message)

    # ------------------------------------------------------------------ space tree

    @app.get("/tree", response_class=HTMLResponse)
    async def tree(request: Request) -> Response:
        user, session = await admin(request)
        return page(request, "tree.html", user, session, view=await services.tree())

    @app.post("/tree")
    async def tree_update(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        action = f.get("action")
        room_id = str(f.get("room_id", ""))
        if action == "move":
            parent = str(f.get("parent_id", ""))
            if not parent:
                return await run("/tree", services.space_remove([room_id], user))
            return await run("/tree", services.space_add(parent, [room_id], user))
        if action == "order":
            try:
                position = int(str(f.get("position", "")))
            except ValueError:
                return back("/tree", error="The position must be a number.")
            return await run("/tree", services.space_order(room_id, position, user))
        if action == "create":
            return await run(
                "/tree",
                services.create_room(
                    str(f.get("name", "")),
                    str(f.get("parent_id", "")) or None,
                    f.get("kind") == "space",
                    user,
                ),
            )
        return back("/tree", error="Unknown action.")

    # ------------------------------------------------------------------ settings / audit

    @app.get("/settings", response_class=HTMLResponse)
    async def settings(request: Request) -> Response:
        user, session = await admin(request)
        managed, unmanaged = await services.list_rooms()
        return page(
            request,
            "settings.html",
            user,
            session,
            status=await services.status(),
            rooms=managed + unmanaged,
            delete_after=await services.help_delete_text(),
            timezone=await services.timezone(),
        )

    @app.post("/settings")
    async def settings_update(request: Request) -> Response:
        user, session = await admin(request)
        f = await form(request, session)
        kind, room_id = str(f.get("kind", "")), str(f.get("room_id", ""))
        if kind == "help_delete_after":
            value = str(f.get("value", ""))
            return await run("/settings", services.set_help_delete_after(value, user))
        if kind == "timezone":
            return await run("/settings", services.set_timezone(str(f.get("value", "")), user))
        if not room_id:
            return back("/settings", error="Choose a room.")
        return await run("/settings", services.setup_room(kind, room_id, user))

    @app.get("/audit", response_class=HTMLResponse)
    async def audit(request: Request) -> Response:
        user, session = await admin(request)
        action = request.query_params.get("action", "").strip()
        actor = request.query_params.get("actor", "").strip()
        return page(
            request,
            "audit.html",
            user,
            session,
            entries=await services.audit_log(200, action, actor),
            action=action,
            actor=actor,
        )

    return app


EXAMPLE_TEMPLATE = """{
  "events_default": 0,
  "state_default": 50,
  "invite": 0,
  "kick": 50,
  "ban": 50,
  "redact": 50,
  "events": {
    "m.room.name": 50,
    "m.room.topic": 50
  }
}"""


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    return [str(v) for v in value] if isinstance(value, list) else [str(value)]


def _ago(dt: datetime | None, now: datetime) -> str:
    if dt is None:
        return ""
    return format_timedelta(now - dt) + " ago"
