"""Database schema. See docs/DESIGN.md §4 for the meaning of each table."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from matrix_bot.db.base import Base, utcnow

MATRIX_ID = String(255)


class UTCDateTime(TypeDecorator[datetime]):
    """Stores naive UTC in SQLite, always returns timezone-aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetimes are not allowed; use UTC-aware values")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- users / roles


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(255))
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Set when the user leaves the root space; roles are deleted after the grace period.
    left_root_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)

    # Read-only convenience; role assignments are written as UserRole objects.
    roles: Mapped[list[Role]] = relationship(
        secondary="user_roles", viewonly=True, lazy="selectin", order_by="Role.name"
    )


class Role(Base):
    __tablename__ = "roles"
    __table_args__ = (
        # At most one default ("universal") role.
        Index(
            "uq_roles_single_default",
            "is_default",
            unique=True,
            sqlite_where="is_default = 1",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    color: Mapped[str | None] = mapped_column(String(7))  # "#rrggbb", display only
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    users: Mapped[list[User]] = relationship(secondary="user_roles", viewonly=True, lazy="selectin")
    room_grants: Mapped[list[RoomRole]] = relationship(
        back_populates="role", cascade="all, delete-orphan", passive_deletes=True
    )


class UserRole(Base):
    __tablename__ = "user_roles"

    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True
    )
    role_id: Mapped[int] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    granted_by: Mapped[str | None] = mapped_column(MATRIX_ID)

    # These relationships tell the unit of work to insert users and roles before the
    # links that point to them. Without them the insert order is arbitrary and SQLite
    # can reject a link whose user is created in the same flush.
    user: Mapped[User] = relationship()
    role: Mapped[Role] = relationship()


# --------------------------------------------------------------------------- rooms


class Template(Base):
    """Everything in m.room.power_levels except the `users` map."""

    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    power_levels: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Room(Base):
    __tablename__ = "rooms"

    room_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    is_space: Mapped[bool] = mapped_column(Boolean, default=False)
    # Unmanaged rooms are known (e.g. adopted) but not yet reconciled.
    managed: Mapped[bool] = mapped_column(Boolean, default=False)
    template_id: Mapped[int | None] = mapped_column(
        ForeignKey("templates.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    template: Mapped[Template | None] = relationship(lazy="selectin")
    role_grants: Mapped[list[RoomRole]] = relationship(
        back_populates="room",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )


class RoomRole(Base):
    """Role R grants access to room X with power level P."""

    __tablename__ = "room_roles"
    __table_args__ = (
        CheckConstraint("power_level >= 0 AND power_level <= 89", name="power_level_range"),
    )

    room_id: Mapped[str] = mapped_column(
        ForeignKey("rooms.room_id", ondelete="CASCADE"), primary_key=True
    )
    role_id: Mapped[int] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    power_level: Mapped[int] = mapped_column(Integer, default=0)

    room: Mapped[Room] = relationship(back_populates="role_grants")
    role: Mapped[Role] = relationship(back_populates="room_grants", lazy="selectin")


class ObservedLevel(Base):
    """Power levels actually present in a room (including 90/100). Display only."""

    __tablename__ = "observed_levels"

    room_id: Mapped[str] = mapped_column(
        ForeignKey("rooms.room_id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True, index=True)
    power_level: Mapped[int] = mapped_column(Integer)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Hierarchy(Base):
    """Tree of the root space. Each child has at most one parent.

    `parent_id` NULL means the room was explicitly taken out of the tree: the bot removes
    it from every space in the tree and doesn't re-import it. Rooms without a row are
    left alone (and imported if they show up as a child of a space in the tree).
    """

    __tablename__ = "hierarchy"
    __table_args__ = (CheckConstraint("parent_id <> child_id", name="no_self_parent"),)

    child_id: Mapped[str] = mapped_column(
        ForeignKey("rooms.room_id", ondelete="CASCADE"), primary_key=True
    )
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("rooms.room_id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)


# --------------------------------------------------------------------------- moderation / admin


class Ban(Base):
    __tablename__ = "bans"

    user_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    banned_by: Mapped[str | None] = mapped_column(MATRIX_ID)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # None = permanent. Expired bans are removed and lifted automatically.
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)


class DirectRoom(Base):
    """The bot's DM room with a user (login links). Not registered as a community room."""

    __tablename__ = "direct_rooms"

    user_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    room_id: Mapped[str] = mapped_column(MATRIX_ID, unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Controller(Base):
    """User IDs allowed to command the bot and log into the web UI."""

    __tablename__ = "controllers"

    user_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    added_by: Mapped[str | None] = mapped_column(MATRIX_ID)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class PendingDeletion(Base):
    """Help room messages the bot deletes after the configured time."""

    __tablename__ = "pending_deletions"

    event_id: Mapped[str] = mapped_column(MATRIX_ID, primary_key=True)
    room_id: Mapped[str] = mapped_column(MATRIX_ID)
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class LoginToken(Base):
    """One-time login links sent by DM. Only the SHA-256 of the token is stored."""

    __tablename__ = "login_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(MATRIX_ID, index=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class WebSession(Base):
    """Cookie sessions (30 days). Only the SHA-256 of the cookie value is stored."""

    __tablename__ = "web_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(MATRIX_ID, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(MATRIX_ID)  # user ID, or "system"
    action: Mapped[str] = mapped_column(String(64), index=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
