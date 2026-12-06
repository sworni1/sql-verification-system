"""Service database only. Initialization is an explicit CLI operation."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, String, UniqueConstraint, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def identifier() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    hashed_password: Mapped[str]
    role: Mapped[str] = mapped_column(default="analyst")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=True)


class LoginSession(Base):
    __tablename__ = "sessions"
    token: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Setting(Base):
    __tablename__ = "settings"
    __table_args__ = (UniqueConstraint("kind", "name"),)
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    kind: Mapped[str]
    name: Mapped[str]
    version: Mapped[int] = mapped_column(default=1)
    config: Mapped[dict[str, Any]] = mapped_column(JSON)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("author_id", "key"),)
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    author_id: Mapped[str]
    actor_id: Mapped[str]
    parent_id: Mapped[str | None]
    connection_id: Mapped[str]
    key: Mapped[str | None]
    fingerprint: Mapped[str]
    status: Mapped[str] = mapped_column(default="queued")
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    request: Mapped[dict[str, Any]] = mapped_column(JSON)
    trace: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class SettingRevision(Base):
    __tablename__ = "setting_revisions"
    __table_args__ = (UniqueConstraint("setting_id", "version"),)
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    setting_id: Mapped[str]
    version: Mapped[int]
    config: Mapped[dict[str, Any]] = mapped_column(JSON)
    actor_id: Mapped[str]
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Review(Base):
    __tablename__ = "reviews"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    job_id: Mapped[str]
    actor_id: Mapped[str]
    conclusion: Mapped[str]
    child_id: Mapped[str | None]
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Audit(Base):
    __tablename__ = "audit"
    id: Mapped[str] = mapped_column(primary_key=True, default=identifier)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    author_id: Mapped[str]
    actor_id: Mapped[str]
    object_id: Mapped[str]
    decision: Mapped[str]
    versions: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)


class Store:
    def __init__(self, url: str):
        self.engine = create_engine(url, pool_pre_ping=True)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self) -> None:
        Base.metadata.create_all(self.engine)

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        with self.sessions() as session, session.begin():
            yield session


def audit(session: Session, author: str, actor: str, obj: str,
          decision: str, versions: dict[str, Any] | None = None) -> None:
    session.add(Audit(author_id=author, actor_id=actor, object_id=obj,
                      decision=decision, versions=versions or {}))
    session.flush()
