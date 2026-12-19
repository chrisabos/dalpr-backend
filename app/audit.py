"""Tamper-evident audit log.

Each row stores sha256(prev_hash || canonical row body). Verification replays the
chain; any edited, inserted or deleted row breaks it. On Postgres, also apply
sql/postgres_hardening.sql so the DB role cannot UPDATE/DELETE audit rows at all.
"""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import utcnow
from .models import AuditLog

GENESIS = "0" * 64


def _body(at, actor_id, actor_role, action, target, detail) -> str:
    return json.dumps(
        {"at": at.isoformat(), "actor_id": actor_id, "actor_role": actor_role, "action": action,
         "target": target, "detail": detail},
        sort_keys=True, separators=(",", ":"), default=str,
    )


def record(db: Session, *, action: str, actor=None, target: str | None = None, detail: dict | None = None) -> AuditLog:
    detail = dict(detail or {})
    by = getattr(actor, "portal_account", None)
    if by is not None and "by_account" not in detail:
        # A portal session acts for its agency or driver record; name the person who did it.
        detail["by_account"], detail["by_email"] = by.id, by.email
    last = db.execute(select(AuditLog).order_by(AuditLog.seq.desc()).limit(1).with_for_update()).scalar_one_or_none()
    prev = last.hash if last else GENESIS
    at = utcnow()
    actor_id = getattr(actor, "id", None)
    actor_role = getattr(getattr(actor, "role", None), "value", None)
    h = hashlib.sha256((prev + _body(at, actor_id, actor_role, action, target, detail)).encode()).hexdigest()
    row = AuditLog(at=at, actor_id=actor_id, actor_role=actor_role, action=action, target=target,
                   detail=detail, prev_hash=prev, hash=h)
    db.add(row)
    db.flush()
    return row


def verify_chain(db: Session) -> tuple[bool, int | None]:
    """Returns (ok, first_bad_seq)."""
    prev = GENESIS
    for row in db.execute(select(AuditLog).order_by(AuditLog.seq)).scalars():
        expected = hashlib.sha256(
            (prev + _body(row.at, row.actor_id, row.actor_role, row.action, row.target, row.detail)).encode()
        ).hexdigest()
        if row.prev_hash != prev or row.hash != expected:
            return False, row.seq
        prev = row.hash
    return True, None
