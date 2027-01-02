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
    add_missing_columns(bind)
    if bind.dialect.name == "postgresql":
        apply_postgres_hardening(bind)


# Columns added to existing tables after launch: (table, column, SQL type and default). create_all
# only makes missing tables, so these are added here to databases made before them.
ADDED_COLUMNS = [
    ("sightings", "gps_locked", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("sightings", "gps_fix_age_s", "FLOAT"),
    ("sightings", "bundle_id", "VARCHAR(32)"),
    ("training_frames", "drive", "VARCHAR(32)"),
    ("training_frames", "light", "VARCHAR(8)"),
    ("training_frames", "gain", "FLOAT"),
    ("training_frames", "shutter_us", "INTEGER"),
    ("training_frames", "focus_m", "FLOAT"),
    ("training_frames", "finds", "JSON"),
    ("training_frames", "plates", "JSON"),
    # Bundles from before day and night were tested apart were only driven after dark.
    ("tuning_bundles", "light", "VARCHAR(8) NOT NULL DEFAULT 'night'"),
    ("sightings", "look", "VARCHAR(8)"),
    ("tuning_bundles", "past_looks", "JSON"),
    ("tuning_bundles", "received", "INTEGER NOT NULL DEFAULT 0"),
    ("tuning_state", "void_round", "INTEGER NOT NULL DEFAULT 0"),
    ("tuning_counts", "steps", "JSON"),
    ("tuning_reviews", "unreadable", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("tuning_reviews", "look", "VARCHAR(8)"),
    ("sightings", "checked_at", "TIMESTAMP"),
]


def add_missing_columns(bind) -> None:
    from sqlalchemy import inspect

    insp = inspect(bind)
    tables = set(insp.get_table_names())
    with bind.begin() as conn:
        for table, column, ddl in ADDED_COLUMNS:
            if table in tables and column not in {c["name"] for c in insp.get_columns(table)}:
                if bind.dialect.name == "sqlite":
                    ddl = ddl.replace("TRUE", "1").replace("FALSE", "0")
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))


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
