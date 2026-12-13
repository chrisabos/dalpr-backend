from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal
from .models import Role, User


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_api_key() -> str:
    return "alpr_" + secrets.token_urlsafe(32)


def get_session_factory():
    """Overridable in tests; used by background jobs that outlive the request session."""
    return SessionLocal


def get_db():
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


class _Admin:
    id = "admin"
    role = Role.admin


def current_user(x_api_key: str = Header(...), db: Session = Depends(get_db)):
    if hmac.compare_digest(x_api_key, settings.admin_api_key):
        return _Admin()
    user = db.execute(select(User).where(User.api_key_hash == hash_key(x_api_key))).scalar_one_or_none()
    if user is None or not user.active:
        raise HTTPException(401, "invalid api key")
    return user


def require_role(role: Role):
    def dep(user=Depends(current_user)):
        if user.role != role:
            raise HTTPException(403, f"{role.value} role required")
        return user
    return dep
