from __future__ import annotations

from datetime import datetime, timezone

import os

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import settings


def utcnow() -> datetime:
    """Naive UTC timestamp (portable across SQLite and Postgres)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


def make_engine(url: str):
    kwargs = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_pre_ping"] = True
    return create_engine(url, **kwargs)


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind=None) -> None:
    from . import models  # noqa: F401  (register tables)

    bind = bind or engine
    Base.metadata.create_all(bind)
    if bind.dialect.name == "postgresql":
        apply_postgres_hardening(bind)


HARDENING_SQL = os.path.join(os.path.dirname(__file__), "..", "sql", "postgres_hardening.sql")


def apply_postgres_hardening(bind) -> None:
    """Make audit_log and ledger_entries append-only at the database level (idempotent)."""
    with open(HARDENING_SQL) as f:
        sql = f.read()
    with bind.begin() as conn:
        # Serialize concurrent startups so two workers don't race on DROP/CREATE TRIGGER.
        conn.execute(text("SELECT pg_advisory_xact_lock(424242)"))
        # Raw DBAPI cursor with no parameters, so the '%' in RAISE isn't read as a placeholder.
        conn.connection.dbapi_connection.cursor().execute(sql)
