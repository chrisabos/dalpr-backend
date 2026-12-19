from __future__ import annotations

import hashlib
import hmac
import secrets

from fastapi import Depends, HTTPException, Request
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


def current_user(request: Request, db: Session = Depends(get_db)):
    """Who is calling: an API key (devices, integrations, the admin key) or a portal session cookie."""
    return _caller(request, db, None)


def _caller(request: Request, db: Session, want: Role | None):
    x_api_key = request.headers.get("x-api-key")
    if x_api_key:
        return _user_for_key(x_api_key, request, db)
    from . import accounts
    sess = accounts.session_for(db, request.cookies.get(accounts.COOKIE))
    if sess is None:
        raise HTTPException(401, "sign in required")
    if not sess.mfa_passed:
        raise HTTPException(401, "finish signing in")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("x-csrf-token", "")
        if not hmac.compare_digest(sent, sess.csrf_token):
            raise HTTPException(403, "missing or wrong CSRF token")
    user = accounts.acting_user(db, sess.account, want)
    if user is None:
        if want is not None and accounts.acting_user(db, sess.account) is not None:
            raise HTTPException(403, f"{want.value} role required")
        raise HTTPException(401, "this account is turned off")
    return user


def _user_for_key(x_api_key: str, request: Request, db: Session):
    if hmac.compare_digest(x_api_key, settings.admin_api_key):
        return _Admin()
    from . import accounts
    from .db import utcnow
    device = accounts.device_for_key(db, x_api_key)
    if device is not None:
        user = db.get(User, device.contributor_id)
        if user is None or not user.active:
            raise HTTPException(401, "invalid api key")
        device.last_seen_at = utcnow()
        version = request.headers.get("x-device-version")
        if version:
            device.software_version = version[:32]
        user.device = device
        return user
    user = db.execute(select(User).where(User.api_key_hash == hash_key(x_api_key))).scalar_one_or_none()
    if user is None or not user.active:
        raise HTTPException(401, "invalid api key")
    return user


def require_role(role: Role):
    def dep(request: Request, db: Session = Depends(get_db)):
        # A portal session acts in the portal this endpoint belongs to, when the account opens it.
        user = _caller(request, db, role)
        if user.role != role:
            raise HTTPException(403, f"{role.value} role required")
        return user
    return dep
