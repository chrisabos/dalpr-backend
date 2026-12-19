"""Web portal sign-in: accounts, passwords, authenticator-app codes, sessions, invite links and
device pairing.

One sign-in system serves all three portals (agency, driver, operator console), and one account can
open several of them: its first portal is Account.role/user_id, and AccountPortal rows link more. Each
request acts in the portal its endpoint belongs to (see acting_user). A browser holds a
random session token in an HttpOnly cookie; the server stores only its hash. Changing requests made
with the cookie must also carry the session's CSRF token in an X-CSRF-Token header.

No third-party crypto: passwords use scrypt and the codes are standard TOTP (RFC 6238), both from the
Python standard library.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import audit, notify
from .config import settings
from .db import utcnow
from .models import Account, AccountPortal, AccountToken, Device, PairingRequest, PortalRole, Role, User, WebSession
from .services import ServiceError

COOKIE = "dalpr_session"
ISSUER = "Distributed ALPR"
AGENCY_ROLES = (PortalRole.agency_admin, PortalRole.officer)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ---------------------------------------------------------------- passwords

_SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=64 * 1024 * 1024, **_SCRYPT)
    return "scrypt${n}${r}${p}$".format(**_SCRYPT) + base64.b64encode(salt).decode() + "$" + base64.b64encode(dk).decode()


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        # Same work as a real check, so a missing account can't be told apart by timing.
        hash_password(password)
        return False
    try:
        _, n, r, p, salt, dk = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=32, maxmem=64 * 1024 * 1024)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, base64.b64decode(dk))


def check_password_rules(password: str, email: str = "") -> None:
    if len(password) < settings.portal_min_password_length:
        raise ServiceError(422, "weak_password", f"use at least {settings.portal_min_password_length} characters")
    if len(password) > 256:
        raise ServiceError(422, "weak_password", "password is too long")
    low = password.lower()
    if email and email.split("@")[0].lower() in low and len(email.split("@")[0]) >= 4:
        raise ServiceError(422, "weak_password", "don't use your email address in your password")
    if len(set(password)) < 5:
        raise ServiceError(422, "weak_password", "that password is too easy to guess")


# ---------------------------------------------------------------- authenticator codes (TOTP)

def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_at(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def _match_totp(secret: str, code: str, last_step: int | None, now: float | None = None) -> int | None:
    """Returns the matching time step (30 s window, one step of clock drift either way), or None.
    A step at or before ``last_step`` is refused, so a code can't be replayed."""
    code = "".join(ch for ch in str(code) if ch.isdigit())
    if len(code) != 6:
        return None
    step = int((now if now is not None else time.time()) // 30)
    for s in (step - 1, step, step + 1):
        if (last_step is None or s > last_step) and hmac.compare_digest(totp_at(secret, s), code):
            return s
    return None


def otpauth_uri(account: Account, secret: str) -> str:
    return (f"otpauth://totp/{quote(ISSUER)}:{quote(account.email)}?secret={secret}"
            f"&issuer={quote(ISSUER)}&algorithm=SHA1&digits=6&period=30")


def mfa_required(account: Account) -> bool:
    """True when any portal the account opens needs the second step."""
    return any(role.value in settings.portal_mfa_roles for role, _ in memberships(account))


# ---------------------------------------------------------------- portals an account opens

# portal key -> (path, name). The agency portal serves both agency roles.
PORTALS = {"agency": ("/portal/", "Agency portal"), "driver": ("/portal/driver/", "Driver portal"),
           "admin": ("/portal/admin/", "Operator console")}
# Which portal roles can act with each API role.
_ROLES_FOR = {Role.buyer: AGENCY_ROLES, Role.contributor: (PortalRole.driver,), Role.admin: (PortalRole.staff,)}


def portal_key(role: PortalRole) -> str:
    return {PortalRole.driver: "driver", PortalRole.staff: "admin"}.get(role, "agency")


def portal_path(role: PortalRole) -> str:
    return PORTALS[portal_key(role)][0]


def memberships(acct: Account) -> list[tuple[PortalRole, str | None]]:
    """(role, user_id) for every portal the account opens, its first portal first."""
    return [(acct.role, acct.user_id)] + [(p.role, p.user_id) for p in acct.extra_portals]


def membership(acct: Account, key: str) -> tuple[PortalRole, str | None] | None:
    return next(((r, u) for r, u in memberships(acct) if portal_key(r) == key), None)


def portal_list(acct: Account) -> list[dict]:
    out = []
    for role, user_id in memberships(acct):
        key = portal_key(role)
        out.append({"portal": key, "path": PORTALS[key][0], "name": PORTALS[key][1], "role": role.value,
                    "user_id": user_id})
    return out


def link_portal(db: Session, acct: Account, role: PortalRole, user_id: str | None, *, actor=None) -> AccountPortal:
    """Lets an existing account open one more portal with the same sign-in."""
    if membership(acct, portal_key(role)) is not None:
        raise ServiceError(409, "portal_linked", f"this account already opens the {PORTALS[portal_key(role)][1].lower()}")
    if (role == PortalRole.staff) != (user_id is None):
        raise ServiceError(422, "bad_link", "staff links have no user; every other portal needs one")
    needed_mfa = mfa_required(acct)
    row = AccountPortal(account_id=acct.id, role=role, user_id=user_id,
                        created_by=getattr(actor, "id", None))
    acct.extra_portals.append(row)
    db.flush()
    if mfa_required(acct) and not needed_mfa and not acct.totp_secret:
        # The new portal needs an authenticator app: sign them out so the next sign-in asks for one.
        _end_sessions(db, acct.id)
    audit.record(db, action="account.portal_linked", actor=actor, target=acct.id,
                 detail={"portal": portal_key(role), "role": role.value, "user_id": user_id})
    return row


def unlink_portal(db: Session, acct: Account, key: str, *, actor=None) -> None:
    """Takes one portal away from an account that opens others; the account keeps the rest."""
    found = membership(acct, key)
    if found is None:
        raise ServiceError(404, "portal_not_linked", "this account doesn't open that portal")
    if not acct.extra_portals:
        raise ServiceError(409, "last_portal", "this is the account's only portal; turn the account off instead")
    if portal_key(acct.role) == key:
        # The first portal is going: the next linked one takes its place.
        nxt = acct.extra_portals[0]
        acct.role, acct.user_id = nxt.role, nxt.user_id
        acct.extra_portals.remove(nxt)
    else:
        acct.extra_portals.remove(next(p for p in acct.extra_portals if portal_key(p.role) == key))
    db.flush()
    _end_sessions(db, acct.id)
    audit.record(db, action="account.portal_unlinked", actor=actor, target=acct.id,
                 detail={"portal": key, "role": found[0].value, "user_id": found[1]})


# ---------------------------------------------------------------- accounts and links


def create_account(db: Session, *, email: str, role: PortalRole, user_id: str | None, name: str | None = None,
                   password: str | None = None, created_by: str | None = None) -> Account:
    email = email.strip().lower()
    if "@" not in email or len(email) > 320:
        raise ServiceError(422, "invalid_email", "enter a valid email address")
    if db.execute(select(Account).where(Account.email == email)).scalar_one_or_none():
        raise ServiceError(409, "email_taken", "an account with this email already exists")
    if password is not None:
        check_password_rules(password, email)
    acct = Account(email=email, role=role, user_id=user_id, name=(name or "").strip() or None,
                   password_hash=hash_password(password) if password else None, created_by=created_by)
    db.add(acct)
    db.flush()
    return acct


def issue_link(db: Session, account: Account, kind: str, *, clear_mfa: bool = False, actor=None) -> str:
    """Creates a one-time set-password link, emails it, and returns it (so the person who asked for
    it can pass it on if email isn't set up). Older unused links for the account stop working."""
    for old in db.execute(select(AccountToken).where(AccountToken.account_id == account.id,
                                                     AccountToken.used_at.is_(None))).scalars():
        old.used_at = utcnow()
    token = secrets.token_urlsafe(32)
    valid = timedelta(days=settings.invite_valid_days) if kind == "invite" else timedelta(hours=settings.reset_valid_hours)
    db.add(AccountToken(id=_sha(token), account_id=account.id, kind=kind, clear_mfa=clear_mfa,
                        expires_at=utcnow() + valid))
    url = f"{settings.public_base_url}{portal_path(account.role)}#{'invite' if kind == 'invite' else 'reset'}={token}"
    audit.record(db, action=f"account.{kind}_link", actor=actor, target=account.id,
                 detail={"clear_mfa": clear_mfa, "expires_hours": int(valid.total_seconds() // 3600)})
    subject = "Your sign-in invitation" if kind == "invite" else "Reset your password"
    lead = ("You've been invited to the Distributed ALPR portal." if kind == "invite"
            else "Someone asked to reset the password for this account. If it wasn't you, ignore this email.")
    try:
        notify.notifier.send_email(to=account.email, subject=subject,
                                   body=f"{lead}\n\nOpen this link to set your password (it works once):\n{url}\n")
    except Exception:  # noqa: BLE001  the link is still returned to whoever asked for it
        pass
    return url


def accept_link(db: Session, token: str, password: str) -> Account:
    row = db.get(AccountToken, _sha(token or ""))
    if row is None or row.used_at is not None or row.expires_at < utcnow():
        raise ServiceError(400, "link_invalid", "this link has expired or was already used; ask for a new one")
    acct = db.get(Account, row.account_id)
    if acct is None or not acct.active:
        raise ServiceError(400, "link_invalid", "this account is turned off")
    check_password_rules(password, acct.email)
    acct.password_hash = hash_password(password)
    acct.failed_logins, acct.locked_until = 0, None
    if row.clear_mfa:
        acct.totp_secret = acct.totp_pending_secret = None
        acct.totp_last_step = None
    row.used_at = utcnow()
    _end_sessions(db, acct.id)
    audit.record(db, action="account.password_set", actor=acct, target=acct.id,
                 detail={"via": row.kind, "mfa_cleared": row.clear_mfa})
    return acct


def request_reset(db: Session, email: str) -> None:
    """Self-service reset. Says nothing about whether the email has an account."""
    acct = db.execute(select(Account).where(Account.email == (email or "").strip().lower())).scalar_one_or_none()
    if acct is not None and acct.active and acct.password_hash:
        issue_link(db, acct, "reset", actor=acct)  # MFA stays on: a reset link alone can't sign in


# ---------------------------------------------------------------- sessions

def _end_sessions(db: Session, account_id: str, keep: str | None = None) -> None:
    for s in db.execute(select(WebSession).where(WebSession.account_id == account_id)).scalars():
        if s.id != keep:
            db.delete(s)


def login(db: Session, email: str, password: str) -> tuple[WebSession, str]:
    acct = db.execute(select(Account).where(Account.email == (email or "").strip().lower())).scalar_one_or_none()
    now = utcnow()
    if acct is not None and acct.locked_until and acct.locked_until > now:
        verify_password(password, None)
        raise ServiceError(429, "locked", "too many failed attempts; try again later")
    ok = verify_password(password, acct.password_hash if acct else None)
    if acct is None or not ok or not acct.active:
        if acct is not None:
            _failed(db, acct, "password")
        raise ServiceError(401, "bad_login", "email or password is wrong")
    acct.failed_logins, acct.locked_until = 0, None
    token = secrets.token_urlsafe(32)
    sess = WebSession(id=_sha(token), account_id=acct.id, csrf_token=secrets.token_urlsafe(24),
                      mfa_passed=False, expires_at=now + timedelta(hours=settings.portal_session_hours))
    db.add(sess)
    # Without a second step to do, the password alone completes sign-in.
    if not acct.totp_secret and not mfa_required(acct):
        _signed_in(db, acct, sess)
    db.flush()
    return sess, token


def _failed(db: Session, acct: Account, what: str) -> None:
    acct.failed_logins = (acct.failed_logins or 0) + 1
    locked = acct.failed_logins >= settings.portal_max_failed_logins
    if locked:
        acct.locked_until = utcnow() + timedelta(minutes=settings.portal_lockout_minutes)
        acct.failed_logins = 0
    audit.record(db, action="account.login_failed", actor=acct, target=acct.id, detail={"step": what, "locked": locked})


def _signed_in(db: Session, acct: Account, sess: WebSession) -> None:
    sess.mfa_passed = True
    acct.last_login_at = utcnow()
    audit.record(db, action="account.login", actor=acct, target=acct.id, detail={"mfa": bool(acct.totp_secret)})


def session_for(db: Session, token: str | None) -> WebSession | None:
    if not token:
        return None
    sess = db.get(WebSession, _sha(token))
    if sess is None:
        return None
    now = utcnow()
    acct = sess.account
    idle = timedelta(minutes=settings.portal_idle_minutes)
    if sess.expires_at < now or sess.last_seen_at + idle < now or acct is None or not acct.active:
        db.delete(sess)
        db.flush()
        return None
    sess.last_seen_at = now
    return sess


def stage(sess: WebSession) -> str:
    """signed_in, mfa (enter a code) or mfa_setup (must add an authenticator app first)."""
    if sess.mfa_passed:
        return "signed_in"
    return "mfa" if sess.account.totp_secret else "mfa_setup"


def verify_mfa(db: Session, sess: WebSession, code: str) -> None:
    acct = sess.account
    if not acct.totp_secret:
        raise ServiceError(409, "mfa_not_set", "set up an authenticator app first")
    if acct.locked_until and acct.locked_until > utcnow():
        raise ServiceError(429, "locked", "too many failed attempts; try again later")
    step = _match_totp(acct.totp_secret, code, acct.totp_last_step)
    if step is None:
        _failed(db, acct, "mfa")
        raise ServiceError(401, "bad_code", "that code didn't match; check the time on your phone and try again")
    acct.totp_last_step, acct.failed_logins = step, 0
    if not sess.mfa_passed:
        _signed_in(db, acct, sess)


def start_mfa_setup(db: Session, sess: WebSession) -> dict:
    acct = sess.account
    if acct.totp_secret and not sess.mfa_passed:
        raise ServiceError(409, "mfa_set", "enter a code from your authenticator app")
    acct.totp_pending_secret = new_totp_secret()
    return {"secret": acct.totp_pending_secret, "otpauth_uri": otpauth_uri(acct, acct.totp_pending_secret)}


def finish_mfa_setup(db: Session, sess: WebSession, code: str) -> None:
    acct = sess.account
    if not acct.totp_pending_secret:
        raise ServiceError(409, "mfa_not_started", "start authenticator setup first")
    step = _match_totp(acct.totp_pending_secret, code, None)
    if step is None:
        raise ServiceError(401, "bad_code", "that code didn't match; check the time on your phone and try again")
    acct.totp_secret, acct.totp_pending_secret, acct.totp_last_step = acct.totp_pending_secret, None, step
    audit.record(db, action="account.mfa_enabled", actor=acct, target=acct.id)
    _end_sessions(db, acct.id, keep=sess.id)
    if not sess.mfa_passed:
        _signed_in(db, acct, sess)


def disable_mfa(db: Session, sess: WebSession, code: str) -> None:
    acct = sess.account
    if mfa_required(acct):
        raise ServiceError(403, "mfa_required", "your role must keep an authenticator app")
    verify_mfa(db, sess, code)
    acct.totp_secret = acct.totp_pending_secret = None
    audit.record(db, action="account.mfa_disabled", actor=acct, target=acct.id)


def change_password(db: Session, sess: WebSession, current: str, new: str) -> None:
    acct = sess.account
    if not verify_password(current, acct.password_hash):
        _failed(db, acct, "password_change")
        raise ServiceError(401, "bad_login", "current password is wrong")
    check_password_rules(new, acct.email)
    acct.password_hash = hash_password(new)
    _end_sessions(db, acct.id, keep=sess.id)
    audit.record(db, action="account.password_changed", actor=acct, target=acct.id)


def logout(db: Session, token: str | None) -> None:
    sess = db.get(WebSession, _sha(token)) if token else None
    if sess is not None:
        db.delete(sess)


# ---------------------------------------------------------------- who a session acts as

class StaffActor:
    """Operator console sessions act with the admin role, recorded under the staff member's own id."""
    role = Role.admin
    portal_role = PortalRole.staff

    def __init__(self, account: Account):
        self.id = account.id
        self.portal_account = account


def acting_user(db: Session, acct: Account, want: Role | None = None):
    """Who a signed-in account acts as. ``want`` is the API role the endpoint needs: an account that
    opens several portals acts as its agency for agency endpoints, its driver record for driver
    endpoints and as staff for the console. Without ``want``, its first portal."""
    for role, user_id in memberships(acct):
        if want is not None and role not in _ROLES_FOR.get(want, ()):
            continue
        if role == PortalRole.staff:
            return StaffActor(acct)
        user = db.get(User, user_id) if user_id else None
        if user is None or not user.active:
            continue
        user.portal_account = acct  # audit.record adds who did it to every entry
        user.portal_role = role
        return user
    return None


def account_view(acct: Account) -> dict:
    return {"account_id": acct.id, "email": acct.email, "name": acct.name, "role": acct.role.value,
            "mfa_enabled": bool(acct.totp_secret), "mfa_required": mfa_required(acct), "active": acct.active,
            "invite_pending": acct.password_hash is None, "created_at": acct.created_at,
            "last_login_at": acct.last_login_at, "portals": portal_list(acct)}


# ---------------------------------------------------------------- devices and pairing

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I


def _new_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))


def normalize_code(code: str) -> str:
    return "".join(ch for ch in (code or "").upper() if ch.isalnum())


def start_pairing(db: Session, hardware_id: str | None, software_version: str | None) -> dict:
    now = utcnow()
    while True:
        code = _new_code()
        clash = db.execute(select(PairingRequest).where(PairingRequest.code == code,
                                                        PairingRequest.expires_at > now)).first()
        if not clash:
            break
    token = secrets.token_urlsafe(32)
    req = PairingRequest(code=code, poll_token_hash=_sha(token), hardware_id=hardware_id,
                         software_version=software_version,
                         expires_at=now + timedelta(minutes=settings.pairing_code_minutes))
    db.add(req)
    db.flush()
    return {"code": f"{code[:4]}-{code[4:]}", "poll_token": token, "expires_at": req.expires_at, "poll_seconds": 5}


def claim_pairing(db: Session, contributor: User, code: str, name: str | None) -> Device | PairingRequest:
    acct = getattr(contributor, "portal_account", None)
    now = utcnow()
    if acct is not None:
        if acct.pair_window_start is None or acct.pair_window_start < now - timedelta(hours=1):
            acct.pair_window_start, acct.pair_failures = now, 0
        if acct.pair_failures >= settings.max_pair_failures_per_hour:
            raise ServiceError(429, "too_many_attempts", "too many wrong codes; wait an hour and try again")
    req = db.execute(select(PairingRequest).where(PairingRequest.code == normalize_code(code),
                                                  PairingRequest.expires_at > now,
                                                  PairingRequest.claimed_by.is_(None))).scalar_one_or_none()
    if req is None:
        if acct is not None:
            acct.pair_failures += 1
        audit.record(db, action="device.pair_failed", actor=contributor, target=contributor.id)
        raise ServiceError(404, "bad_code", "that code isn't valid; check the code on the device, or restart pairing on it")
    req.claimed_by, req.claimed_at = contributor.id, now
    req.claimed_name = (name or "").strip()[:64] or None
    audit.record(db, action="device.pair_claimed", actor=contributor, target=req.id,
                 detail={"hardware_id": req.hardware_id})
    return req


def poll_pairing(db: Session, poll_token: str) -> dict:
    req = db.execute(select(PairingRequest).where(PairingRequest.poll_token_hash == _sha(poll_token or ""))
                     ).scalar_one_or_none()
    now = utcnow()
    if req is None or req.device_id is not None:
        raise ServiceError(404, "unknown", "unknown or already used pairing request")
    if req.claimed_by is None:
        if req.expires_at < now:
            return {"status": "expired"}
        return {"status": "pending"}
    owner = db.get(User, req.claimed_by)
    count = len(db.execute(select(Device.id).where(Device.contributor_id == req.claimed_by)).all())
    key = "alpr_dev_" + secrets.token_urlsafe(32)
    dev = Device(contributor_id=req.claimed_by, hardware_id=req.hardware_id, software_version=req.software_version,
                 name=req.claimed_name or f"Camera {count + 1}", api_key_hash=_sha(key))
    db.add(dev)
    db.flush()
    req.device_id = dev.id
    audit.record(db, action="device.paired", actor=owner, target=dev.id, detail={"hardware_id": req.hardware_id})
    return {"status": "paired", "api_key": key, "device_id": dev.id, "device_name": dev.name}


def device_for_key(db: Session, key: str) -> Device | None:
    if not key.startswith("alpr_dev_"):
        return None
    dev = db.execute(select(Device).where(Device.api_key_hash == _sha(key))).scalar_one_or_none()
    return dev if dev is not None and dev.revoked_at is None else None


def device_view(d: Device, metrics: dict | None = None) -> dict:
    """``metrics``: today / last 7 days / all time from app.metrics.summary, when the caller has them."""
    return {"metrics": metrics, "device_id": d.id, "name": d.name, "hardware_id": d.hardware_id, "software_version": d.software_version,
            "paired_at": d.created_at, "last_seen_at": d.last_seen_at, "last_upload_at": d.last_upload_at,
            "last_state": d.last_jurisdiction,
            "uploads_today": d.uploads_24h if d.uploads_24h_day == utcnow().date().isoformat() else 0,
            "revoked": d.revoked_at is not None}


# ---------------------------------------------------------------- camera setup from a phone
#
# A camera flashed with home Wi-Fi (set in Raspberry Pi Imager) boots online and checks in, saying
# where its setup page is on the home network. A driver on the same home connection opens the
# portal, gets a pairing code and a link to that page, and types the code there. The camera then
# redeems the code for its own key. The phone never sees the key. Changing the hotspot later goes
# through a short-lived setup link the portal makes for the camera's owner.

def same_connection(a: str | None, b: str | None) -> bool:
    """True when two callers come from the same home internet connection: the same IPv4 address
    (behind the router's NAT) or the same IPv6 /64."""
    import ipaddress
    try:
        x, y = ipaddress.ip_address(a or ""), ipaddress.ip_address(b or "")
    except ValueError:
        return False
    if x.version != y.version:
        return False
    if x.version == 4:
        return x == y
    return ipaddress.ip_network(f"{x}/64", strict=False) == ipaddress.ip_network(f"{y}/64", strict=False)


def check_lan_url(url: str) -> str:
    """A camera's setup page must be plain http on a private address or a .local name, so the portal
    never links a driver anywhere else."""
    import ipaddress
    from urllib.parse import urlsplit
    u = urlsplit((url or "").strip())
    host = u.hostname or ""
    ok_host = host.endswith(".local")
    if not ok_host:
        try:
            ip = ipaddress.ip_address(host)
            ok_host = ip.version == 4 and ip.is_private and not ip.is_loopback
        except ValueError:
            ok_host = False
    if u.scheme != "http" or not ok_host or u.path not in ("", "/") or u.query or u.fragment or u.username:
        raise ServiceError(422, "bad_lan_url", "setup page must be http:// on a private address or a .local name")
    try:
        port = u.port
    except ValueError:
        raise ServiceError(422, "bad_lan_url", "bad port")
    return f"http://{host}" + (f":{port}" if port and port != 80 else "") + "/"


def camera_checkin(db: Session, hardware_id: str, public_ip: str, lan_url: str, software_version: str | None):
    from .models import CameraCheckin
    lan_url = check_lan_url(lan_url)
    row = db.get(CameraCheckin, hardware_id)
    if row is None:
        row = CameraCheckin(hardware_id=hardware_id, public_ip=public_ip, lan_url=lan_url)
        db.add(row)
    row.public_ip, row.lan_url, row.software_version, row.seen_at = public_ip, lan_url, software_version, utcnow()
    return row


def nearby_cameras(db: Session, public_ip: str) -> list[dict]:
    """Unpaired cameras that checked in recently from the caller's own internet connection."""
    from .models import CameraCheckin
    since = utcnow() - timedelta(minutes=settings.camera_checkin_minutes)
    paired = {h for (h,) in db.execute(select(Device.hardware_id).where(Device.revoked_at.is_(None),
                                                                         Device.hardware_id.is_not(None)))}
    out = []
    for c in db.execute(select(CameraCheckin).where(CameraCheckin.seen_at >= since)
                        .order_by(CameraCheckin.seen_at.desc()).limit(500)).scalars():
        if c.hardware_id in paired or not same_connection(c.public_ip, public_ip):
            continue
        out.append({"setup_url": c.lan_url, "seen_at": c.seen_at, "software_version": c.software_version,
                    "camera": c.hardware_id[-6:]})
    return out


def issue_setup_code(db: Session, contributor: User) -> dict:
    from .models import SetupCode
    now = utcnow()
    while True:
        code = _new_code()
        taken = db.execute(select(SetupCode.id).where(SetupCode.code == code, SetupCode.expires_at > now)).first()
        clash = db.execute(select(PairingRequest.id).where(PairingRequest.code == code,
                                                           PairingRequest.expires_at > now)).first()
        if not taken and not clash:
            break
    row = SetupCode(code=code, contributor_id=contributor.id,
                    expires_at=now + timedelta(minutes=settings.pairing_code_minutes))
    db.add(row)
    db.flush()
    audit.record(db, action="device.setup_code", actor=contributor, target=row.id)
    return {"code": f"{code[:4]}-{code[4:]}", "expires_at": row.expires_at}


def redeem_setup_code(db: Session, code: str, hardware_id: str | None, software_version: str | None,
                      name: str | None, public_ip: str) -> dict:
    """The camera trades a portal-issued code for its own key. A camera this driver had paired before
    with the same hardware (it was reflashed) is retired, so the portal doesn't list it twice."""
    from .models import RedeemFailure, SetupCode
    now = utcnow()
    fails = db.scalar(select(func_count()).select_from(RedeemFailure).where(
        RedeemFailure.public_ip == public_ip, RedeemFailure.created_at > now - timedelta(hours=1))) or 0
    if fails >= settings.max_redeem_failures_per_hour:
        raise ServiceError(429, "too_many_attempts", "too many wrong codes; wait an hour and try again")
    row = db.execute(select(SetupCode).where(SetupCode.code == normalize_code(code), SetupCode.expires_at > now,
                                             SetupCode.used_at.is_(None))).scalar_one_or_none()
    if row is None:
        db.add(RedeemFailure(public_ip=public_ip))
        raise ServiceError(404, "bad_code", "that code isn't valid or has expired; get a new one in the driver portal")
    owner = db.get(User, row.contributor_id)
    if owner is None or not owner.active:
        raise ServiceError(404, "bad_code", "that code isn't valid or has expired; get a new one in the driver portal")
    retired = []
    if hardware_id:
        for old in db.execute(select(Device).where(Device.contributor_id == owner.id, Device.hardware_id == hardware_id,
                                                   Device.revoked_at.is_(None))).scalars():
            old.revoked_at = now
            retired.append(old)
    count = len(db.execute(select(Device.id).where(Device.contributor_id == owner.id)).all())
    key = "alpr_dev_" + secrets.token_urlsafe(32)
    default_name = retired[0].name if retired else f"Camera {count + 1}"
    dev = Device(contributor_id=owner.id, hardware_id=hardware_id, software_version=software_version,
                 name=(name or "").strip()[:64] or default_name, api_key_hash=_sha(key))
    db.add(dev)
    db.flush()
    row.used_at, row.device_id = now, dev.id
    for old in retired:
        audit.record(db, action="device.retired", actor=owner, target=old.id, detail={"replaced_by": dev.id})
    audit.record(db, action="device.paired", actor=owner, target=dev.id,
                 detail={"hardware_id": hardware_id, "via": "setup_code"})
    return {"status": "paired", "api_key": key, "device_id": dev.id, "device_name": dev.name}


def make_setup_link(db: Session, device: Device) -> dict:
    """A link that opens this paired camera's setup page for the next few minutes."""
    from .models import CameraCheckin, CameraSetupLink
    seen = db.get(CameraCheckin, device.hardware_id) if device.hardware_id else None
    if seen is None or seen.seen_at < utcnow() - timedelta(minutes=settings.camera_checkin_minutes):
        raise ServiceError(409, "camera_not_home", "the camera hasn't checked in from home Wi-Fi recently; "
                           "turn it on near home Wi-Fi and try again in a minute")
    token = secrets.token_urlsafe(24)
    link = CameraSetupLink(device_id=device.id, token_hash=_sha(token),
                           expires_at=utcnow() + timedelta(minutes=settings.setup_link_minutes))
    db.add(link)
    return {"url": f"{seen.lan_url}?t={quote(token)}", "expires_at": link.expires_at}


def check_setup_link(db: Session, device: Device, token: str) -> bool:
    from .models import CameraSetupLink
    link = db.execute(select(CameraSetupLink).where(CameraSetupLink.token_hash == _sha(token or ""))
                      ).scalar_one_or_none()
    return link is not None and link.device_id == device.id and link.expires_at > utcnow()


def func_count():
    from sqlalchemy import func
    return func.count()
