"""API for the web portals: sign-in, sign-up, agency user management, driver devices and pairing,
and the operator console's extra views. The portals' pages live in app/portal/."""
from __future__ import annotations

import csv
import io
import json
import secrets
from collections import defaultdict
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import accounts, applications, audit, checks, goals, metrics, pricing, scenes, services, taskings, tuning
from .auth import current_user, get_db, hash_key, new_api_key, require_role
from .config import settings
from .db import utcnow
from .models import (
    Account, AccountPortal, AuditLog, BuyerProfile, BuyerStatus, Device, DriverApplication, DriverHome, LedgerEntry,
    PairingRequest, Payout, PortalRole, Purchase,
    PurchaseStatus, Role, SelectDriver, Sighting, SuppressedPlate, Tasking, TaskingAlert, TaskingStatus, User,
)

router = APIRouter()
buyer = require_role(Role.buyer)
contributor = require_role(Role.contributor)
admin = require_role(Role.admin)


# ---------------------------------------------------------------- request bodies

class LoginIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)


class CodeIn(BaseModel):
    code: str = Field(max_length=16)


class PasswordChangeIn(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class AcceptIn(BaseModel):
    token: str = Field(max_length=128)
    password: str = Field(max_length=256)


class ForgotIn(BaseModel):
    email: str = Field(max_length=320)


class DriverSignupIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)
    name: str | None = Field(default=None, max_length=128)
    home_state: str = Field(min_length=2, max_length=2)


class ApplicationIn(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    email: str = Field(max_length=320)
    phone: str | None = Field(default=None, max_length=32)
    city: str = Field(min_length=2, max_length=80, description="The city they drive in most")
    state: str = Field(min_length=2, max_length=2)
    hours_per_week: int = Field(ge=1, le=100)
    driving: Literal[applications.DRIVING]
    note: str | None = Field(default=None, max_length=500)
    adult: Literal[True]


class ApplicationStatusIn(BaseModel):
    status: Literal["waitlist", "declined"]


class PlacesIn(BaseModel):
    limit: int | None = Field(ge=0, le=100_000)


class AgencySignupIn(BaseModel):
    organization_name: str = Field(min_length=2, max_length=256)
    organization_type: str = Field(max_length=64)
    ori: str = Field(min_length=3, max_length=32, description="The agency's ORI number")
    jurisdiction: str = Field(min_length=2, max_length=2)
    name: str = Field(min_length=2, max_length=128)
    email: str = Field(max_length=320)
    password: str = Field(max_length=256)


class NewAccountIn(BaseModel):
    email: str = Field(max_length=320)
    name: str | None = Field(default=None, max_length=128)
    role: str = "officer"


class LinkPortalIn(BaseModel):
    portal: str = Field(pattern="^(agency|driver|admin)$")
    role: str | None = Field(default=None, description="agency_admin or officer, for the agency portal")
    agency_id: str | None = Field(default=None, max_length=32, description="the agency's user id, for the agency portal")


class ResetIn(BaseModel):
    clear_mfa: bool = True


class PairIn(BaseModel):
    code: str = Field(max_length=16)
    name: str | None = Field(default=None, max_length=64)


class RenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class PairStartIn(BaseModel):
    hardware_id: str | None = Field(default=None, max_length=128)
    software_version: str | None = Field(default=None, max_length=32)


class PollIn(BaseModel):
    poll_token: str = Field(max_length=128)


class CheckinIn(BaseModel):
    hardware_id: str = Field(min_length=4, max_length=128)
    setup_url: str = Field(max_length=128)
    software_version: str | None = Field(default=None, max_length=32)


class RedeemIn(BaseModel):
    code: str = Field(max_length=16)
    hardware_id: str | None = Field(default=None, max_length=128)
    software_version: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=64)


class SetupTokenIn(BaseModel):
    token: str = Field(max_length=128)


class InviteIn(BaseModel):
    email: str | None = Field(default=None, max_length=320)
    name: str | None = Field(default=None, max_length=128)


# ---------------------------------------------------------------- helpers

def _browser_only(request: Request) -> None:
    """Sign-in requests made before there is a session must carry a custom header. A cross-site page
    can't add one without a CORS preflight, which this API never grants, so another site can't sign a
    visitor into an account of its choosing."""
    if request.headers.get("x-requested-with") != "dalpr-portal":
        raise HTTPException(400, "send X-Requested-With: dalpr-portal")


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(accounts.COOKIE, token, httponly=True, secure=settings.cookie_secure, samesite="strict",
                        path="/", max_age=settings.portal_session_hours * 3600)


def portal_session(request: Request, db: Session = Depends(get_db)):
    """A session at any stage (also one still waiting for its authenticator code)."""
    sess = accounts.session_for(db, request.cookies.get(accounts.COOKIE))
    if sess is None:
        raise HTTPException(401, "sign in required")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if not secrets.compare_digest(request.headers.get("x-csrf-token", ""), sess.csrf_token):
            raise HTTPException(403, "missing or wrong CSRF token")
    return sess


def signed_in_session(sess=Depends(portal_session)):
    if not sess.mfa_passed:
        raise HTTPException(401, "finish signing in")
    return sess


def _org(db: Session, acct: Account) -> dict | None:
    agency = accounts.membership(acct, "agency")
    if agency is None or not agency[1]:
        return None
    bp = db.get(BuyerProfile, agency[1])
    if bp is None:
        return None
    return {"organization_name": bp.organization_name, "jurisdiction": bp.jurisdiction, "status": bp.status.value,
            "law_enforcement": bp.organization_type in settings.law_enforcement_org_types}


def _session_view(db: Session, sess) -> dict:
    return {"stage": accounts.stage(sess), "csrf_token": sess.csrf_token, "account": accounts.account_view(sess.account),
            "portal": accounts.portal_path(sess.account.role), "organization": _org(db, sess.account),
            "idle_minutes": settings.portal_idle_minutes}


def _new_signin(db: Session, response: Response, email: str, password: str) -> dict:
    sess, token = accounts.login(db, email, password)
    _set_cookie(response, token)
    return _session_view(db, sess)


def _create_user(db: Session, email: str, role: Role, **kw) -> User:
    # Web sign-ups get a random API key nobody sees: agencies can issue a usable one later, and
    # drivers' cameras get their own keys when paired.
    user = User(email=email.strip().lower(), role=role, api_key_hash=hash_key(new_api_key()), **kw)
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        raise services.ServiceError(409, "email_taken", "an account with this email already exists")
    return user


# ---------------------------------------------------------------- sign-in

@router.post("/v1/auth/login")
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    _browser_only(request)
    try:
        return _new_signin(db, response, body.email, body.password)
    except services.ServiceError:
        db.commit()  # keep the failed-attempt count and its audit entry
        raise


@router.get("/v1/auth/me")
def me(sess=Depends(portal_session), db: Session = Depends(get_db)):
    return _session_view(db, sess)


@router.post("/v1/auth/mfa")
def mfa(body: CodeIn, sess=Depends(portal_session), db: Session = Depends(get_db)):
    try:
        accounts.verify_mfa(db, sess, body.code)
    except services.ServiceError:
        db.commit()
        raise
    return _session_view(db, sess)


@router.post("/v1/auth/mfa/setup")
def mfa_setup(sess=Depends(portal_session), db: Session = Depends(get_db)):
    return accounts.start_mfa_setup(db, sess)


@router.get("/v1/auth/mfa/qr.svg", include_in_schema=False)
def mfa_qr(sess=Depends(portal_session)):
    import segno

    acct = sess.account
    if not acct.totp_pending_secret:
        raise HTTPException(404, "start authenticator setup first")
    buf = io.BytesIO()
    segno.make(accounts.otpauth_uri(acct, acct.totp_pending_secret), error="m").save(
        buf, kind="svg", scale=5, border=2, dark="#1c2230", xmldecl=False)
    return Response(buf.getvalue(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store", "Content-Security-Policy": "default-src 'none'"})


@router.post("/v1/auth/mfa/enable")
def mfa_enable(body: CodeIn, sess=Depends(portal_session), db: Session = Depends(get_db)):
    accounts.finish_mfa_setup(db, sess, body.code)
    return _session_view(db, sess)


@router.post("/v1/auth/mfa/disable")
def mfa_disable(body: CodeIn, sess=Depends(signed_in_session), db: Session = Depends(get_db)):
    try:
        accounts.disable_mfa(db, sess, body.code)
    except services.ServiceError:
        db.commit()
        raise
    return _session_view(db, sess)


@router.post("/v1/auth/password")
def change_password(body: PasswordChangeIn, sess=Depends(signed_in_session), db: Session = Depends(get_db)):
    try:
        accounts.change_password(db, sess, body.current_password, body.new_password)
    except services.ServiceError as e:
        if e.code == "bad_login":
            db.commit()
        raise
    return {"ok": True}


@router.post("/v1/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    accounts.logout(db, request.cookies.get(accounts.COOKIE))
    response.delete_cookie(accounts.COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="strict")
    return {"ok": True}


@router.post("/v1/auth/accept")
def accept(body: AcceptIn, request: Request, db: Session = Depends(get_db)):
    """Set a password from an invite or reset link. The person then signs in as usual."""
    _browser_only(request)
    acct = accounts.accept_link(db, body.token, body.password)
    return {"ok": True, "email": acct.email, "portal": accounts.portal_path(acct.role)}


@router.post("/v1/auth/forgot")
def forgot(body: ForgotIn, request: Request, db: Session = Depends(get_db)):
    _browser_only(request)
    accounts.request_reset(db, body.email)
    return {"ok": True}


# ---------------------------------------------------------------- sign-up

@router.post("/v1/signup/driver", status_code=201)
def signup_driver(body: DriverSignupIn, request: Request, response: Response, db: Session = Depends(get_db)):
    _browser_only(request)
    if not settings.driver_signup_open:
        raise services.ServiceError(403, "apply_first", "driver accounts are by application; apply at /drive/")
    state = body.home_state.strip().upper()
    if state not in _driver_states():
        raise services.ServiceError(422, "state_not_open", "sign-up isn't open in your state yet")
    accounts.check_password_rules(body.password, body.email)
    user = _create_user(db, body.email, Role.contributor)
    db.add(DriverHome(user_id=user.id, state=state))
    acct = accounts.create_account(db, email=body.email, role=PortalRole.driver, user_id=user.id, name=body.name,
                                   password=body.password)
    audit.record(db, action="contributor.signup", actor=user, target=user.id, detail={"via": "web", "account": acct.id})
    return _new_signin(db, response, body.email, body.password)


@router.post("/v1/driver-applications", status_code=202)
def apply_to_drive(body: ApplicationIn, request: Request, db: Session = Depends(get_db)):
    """The form at /drive/. The answer is the same for a new and a known email."""
    _browser_only(request)
    state = body.state.strip().upper()
    if state not in _driver_states():
        raise services.ServiceError(422, "state_not_open", "applications aren't open in your state yet")
    applications.check_rate(_caller_ip(request))
    applications.submit(db, state=state, **body.model_dump(exclude={"state", "adult"}))
    return {"ok": True}


@router.post("/v1/signup/agency", status_code=201)
def signup_agency(body: AgencySignupIn, request: Request, response: Response, db: Session = Depends(get_db)):
    """An agency asks for access. Nothing works until the operator checks the agency and verifies it."""
    _browser_only(request)
    if body.organization_type not in settings.law_enforcement_org_types:
        raise services.ServiceError(422, "not_law_enforcement", "only law-enforcement agencies can sign up")
    accounts.check_password_rules(body.password, body.email)
    user = _create_user(db, body.email, Role.buyer)
    db.add(BuyerProfile(user_id=user.id, organization_name=body.organization_name.strip(),
                        organization_type=body.organization_type, license_number=body.ori.strip().upper(),
                        jurisdiction=body.jurisdiction.upper(), declared_purposes=["law_enforcement"]))
    acct = accounts.create_account(db, email=body.email, role=PortalRole.agency_admin, user_id=user.id,
                                   name=body.name, password=body.password)
    audit.record(db, action="buyer.signup", actor=user, target=user.id,
                 detail={"via": "web", "organization": body.organization_name, "ori": body.ori.upper(),
                         "declared_purposes": ["law_enforcement"], "account": acct.id})
    return _new_signin(db, response, body.email, body.password)


US_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
             "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()


def _driver_states() -> list[str]:
    """States where drivers may sign up: the launch states if set, else wherever collection is allowed."""
    from .jurisdiction import can_collect
    base = list(settings.launch_states) or US_STATES
    return [s for s in base if s in US_STATES and can_collect(s)]


@router.get("/v1/signup/options")
def signup_options():
    return {"agency_types": list(settings.law_enforcement_org_types),
            "min_password_length": settings.portal_min_password_length,
            "driver_states": _driver_states()}


# ---------------------------------------------------------------- agency: people, API key, audit, usage

def agency_admin(user=Depends(buyer)):
    """The agency's own API key, or an agency_admin's session. Officers can't manage the agency."""
    taskings.require_agency(user)
    acct = getattr(user, "portal_account", None)
    if acct is not None and getattr(user, "portal_role", acct.role) != PortalRole.agency_admin:
        raise HTTPException(403, "only an agency administrator can do this")
    return user


def agency_member(user=Depends(buyer)):
    taskings.require_agency(user)
    return user


def _agency_role(acct: Account, agency_id: str) -> PortalRole | None:
    m = accounts.membership(acct, "agency")
    return m[0] if m is not None and m[1] == agency_id else None


def _agency_account(db: Session, agency: User, account_id: str) -> Account:
    acct = db.get(Account, account_id)
    if acct is None or _agency_role(acct, agency.id) is None:
        raise HTTPException(404, "user not found")
    return acct


def _agency_view(acct: Account, agency_id: str) -> dict:
    """An agency sees only its own part of a shared sign-in: its role there, never the other portals."""
    v = accounts.account_view(acct)
    v["role"] = _agency_role(acct, agency_id).value
    v["mfa_required"] = True
    v["other_portals"] = len(v.pop("portals")) > 1
    return v


def _not_self(user, acct: Account) -> None:
    me = getattr(user, "portal_account", None)
    if me is not None and me.id == acct.id:
        raise HTTPException(409, "you can't do this to your own account")


@router.get("/v1/agency/users")
def agency_users(user=Depends(agency_admin), db: Session = Depends(get_db)):
    linked = select(AccountPortal.account_id).where(AccountPortal.user_id == user.id)
    rows = db.execute(select(Account).where((Account.user_id == user.id) | Account.id.in_(linked))
                      .order_by(Account.created_at)).scalars()
    return [_agency_view(a, user.id) for a in rows if _agency_role(a, user.id) is not None]


@router.post("/v1/agency/users", status_code=201)
def agency_add_user(body: NewAccountIn, user=Depends(agency_admin), db: Session = Depends(get_db)):
    if body.role not in ("officer", "agency_admin"):
        raise HTTPException(422, "role must be officer or agency_admin")
    existing = db.execute(select(Account).where(Account.email == body.email.strip().lower())).scalar_one_or_none()
    if existing is not None:
        # Someone who already signs in (for example as a driver) joins the agency with the same sign-in.
        if accounts.membership(existing, "agency") is not None:
            raise services.ServiceError(409, "email_taken", "this person already belongs to an agency")
        if not existing.active:
            raise services.ServiceError(409, "account_off", "this account is turned off; contact support")
        accounts.link_portal(db, existing, PortalRole(body.role), user.id, actor=user)
        audit.record(db, action="agency.user_added", actor=user, target=existing.id,
                     detail={"email": existing.email, "role": body.role, "linked_existing": True})
        try:
            from . import notify
            notify.notifier.send_email(
                to=existing.email, subject="You've been added to an agency portal",
                body=("Your Distributed ALPR sign-in now also opens your agency's portal. Sign in as usual "
                      f"and choose it: {settings.public_base_url}/signin/\n"))
        except Exception:  # noqa: BLE001
            pass
        return {"account": _agency_view(existing, user.id), "invite_url": None, "linked_existing": True}
    acct = accounts.create_account(db, email=body.email, role=PortalRole(body.role), user_id=user.id, name=body.name,
                                   created_by=getattr(getattr(user, "portal_account", None), "id", None))
    audit.record(db, action="agency.user_added", actor=user, target=acct.id,
                 detail={"email": acct.email, "role": acct.role.value})
    url = accounts.issue_link(db, acct, "invite", actor=user)
    return {"account": _agency_view(acct, user.id), "invite_url": url}


@router.post("/v1/agency/users/{account_id}/deactivate")
def agency_deactivate(account_id: str, user=Depends(agency_admin), db: Session = Depends(get_db)):
    acct = _agency_account(db, user, account_id)
    _not_self(user, acct)
    if len(accounts.memberships(acct)) > 1:
        # Their sign-in opens other portals too: take away only this agency.
        accounts.unlink_portal(db, acct, "agency", actor=user)
        return {"account_id": acct.id, "removed": True}
    _set_active(db, user, acct, False)
    return _agency_view(acct, user.id)


@router.post("/v1/agency/users/{account_id}/reactivate")
def agency_reactivate(account_id: str, user=Depends(agency_admin), db: Session = Depends(get_db)):
    acct = _agency_account(db, user, account_id)
    _set_active(db, user, acct, True)
    return _agency_view(acct, user.id)


@router.post("/v1/agency/users/{account_id}/reset")
def agency_reset(account_id: str, body: ResetIn, user=Depends(agency_admin), db: Session = Depends(get_db)):
    acct = _agency_account(db, user, account_id)
    _not_self(user, acct)
    if len(accounts.memberships(acct)) > 1:
        raise services.ServiceError(409, "shared_signin", "this person's sign-in also opens another portal; they can "
                                    "reset their own password from the sign-in page, or ask support")
    r = _reset(db, user, acct, body.clear_mfa)
    return {**r, "account": _agency_view(acct, user.id)}


def _set_active(db: Session, actor, acct: Account, active: bool) -> dict:
    acct.active = active
    if not active:
        accounts._end_sessions(db, acct.id)
    audit.record(db, action="account.reactivated" if active else "account.deactivated", actor=actor, target=acct.id)
    return accounts.account_view(acct)


def _reset(db: Session, actor, acct: Account, clear_mfa: bool) -> dict:
    accounts._end_sessions(db, acct.id)
    url = accounts.issue_link(db, acct, "invite" if acct.password_hash is None else "reset",
                              clear_mfa=clear_mfa, actor=actor)
    return {"account": accounts.account_view(acct), "link": url}


@router.post("/v1/agency/api-key")
def agency_api_key(user=Depends(agency_admin), db: Session = Depends(get_db)):
    """Issue a new API key for the agency's own systems (dispatch, CAD). The old key stops working."""
    key = new_api_key()
    u = db.get(User, user.id)
    u.api_key_hash = hash_key(key)
    audit.record(db, action="agency.api_key_rotated", actor=user, target=user.id)
    return {"api_key": key}


_EXPORT_FIELDS = ("time_utc", "action", "plate_or_target", "purpose", "case_reference", "by_email", "detail")


def _agency_audit_rows(db: Session, agency: User, days: int) -> list[dict]:
    since = utcnow() - timedelta(days=days)
    q = (select(AuditLog).where(AuditLog.actor_id == agency.id, AuditLog.at >= since)
         .order_by(AuditLog.seq.desc()).limit(20000))
    out = []
    for a in db.execute(q).scalars():
        d = dict(a.detail or {})
        out.append({"time_utc": a.at.isoformat(timespec="seconds"), "action": a.action, "plate_or_target": a.target,
                    "purpose": d.pop("purpose", None), "case_reference": d.pop("case_reference", None),
                    "by_email": d.pop("by_email", None),
                    "detail": json.dumps({k: v for k, v in d.items() if k != "by_account"}, sort_keys=True, default=str)})
    return out


@router.get("/v1/agency/audit")
def agency_audit(days: int = 90, format: str = "json", user=Depends(agency_admin), db: Session = Depends(get_db)):
    """Everything the agency's people and keys did, from the tamper-evident audit log."""
    days = min(max(days, 1), 366)
    rows = _agency_audit_rows(db, user, days)
    audit.record(db, action="agency.audit_export", actor=user, target=user.id,
                 detail={"days": days, "rows": len(rows), "format": format})
    if format != "csv":
        return rows
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=_EXPORT_FIELDS)
    w.writeheader()
    for r in rows:
        # Cells starting with = + - @ would run as formulas in a spreadsheet.
        w.writerow({k: ("'" + v if isinstance(v, str) and v[:1] in "=+-@" else v) for k, v in r.items()})
    name = f"audit-{utcnow().date().isoformat()}.csv"
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@router.get("/v1/agency/usage")
def agency_usage(user=Depends(agency_member), db: Session = Depends(get_db)):
    """Lookups and hotlist use by month, for the usage and billing page."""
    months: dict[str, dict] = defaultdict(lambda: {"lookups": 0, "refunded": 0, "amount_cents": 0})
    for p in db.execute(select(Purchase).where(Purchase.buyer_id == user.id)).scalars():
        m = months[p.created_at.strftime("%Y-%m")]
        if p.status == PurchaseStatus.refunded:
            m["refunded"] += 1
        else:
            m["lookups"] += 1
            m["amount_cents"] += p.price_cents
    alerts = defaultdict(int)
    q = select(TaskingAlert.created_at).join(Tasking, Tasking.id == TaskingAlert.tasking_id).where(Tasking.agency_id == user.id)
    for (at,) in db.execute(q):
        alerts[at.strftime("%Y-%m")] += 1
    keys = sorted(set(months) | set(alerts), reverse=True)
    active = db.scalar(select(func.count()).select_from(Tasking).where(
        Tasking.agency_id == user.id, Tasking.status == TaskingStatus.active))
    return {"months": [{"month": k, **months[k], "alerts": alerts.get(k, 0)} for k in keys],
            "active_hotlist": int(active or 0), "price_cents": pricing.quote().price_cents,
            "invoices": [], "billing_connected": False}


# ---------------------------------------------------------------- drivers: profile, devices, payouts

@router.get("/v1/me/profile")
def driver_profile(user=Depends(contributor)):
    acct = getattr(user, "portal_account", None)
    return {"email": acct.email if acct is not None else user.email, "payout_account_set": bool(user.payout_account_ref),
            "min_payout_cents": settings.min_payout_cents, "earnings_hold_days": settings.earnings_hold_days,
            "payout_setup_url": None}  # becomes the Stripe onboarding link once payouts are live


@router.get("/v1/me/devices")
def my_devices(user=Depends(contributor), db: Session = Depends(get_db)):
    rows = db.execute(select(Device).where(Device.contributor_id == user.id, Device.revoked_at.is_(None))
                      .order_by(Device.created_at)).scalars().all()
    m = metrics.summary(db, [d.id for d in rows])
    waiting = db.execute(select(PairingRequest).where(PairingRequest.claimed_by == user.id,
                                                      PairingRequest.device_id.is_(None),
                                                      PairingRequest.claimed_at > utcnow() - timedelta(hours=1))).scalars()
    return {"devices": [accounts.device_view(d, m.get(d.id)) for d in rows],
            "waiting": [{"name": r.claimed_name, "claimed_at": r.claimed_at} for r in waiting]}


@router.post("/v1/me/devices/pair", status_code=202)
def pair_device(body: PairIn, user=Depends(contributor), db: Session = Depends(get_db)):
    applications.check_can_pair(db, user)
    try:
        req = accounts.claim_pairing(db, user, body.code, body.name)
    except services.ServiceError:
        db.commit()  # keep the wrong-code count
        raise
    return {"status": "waiting_for_device", "name": req.claimed_name}


def _my_device(db: Session, user, device_id: str) -> Device:
    d = db.get(Device, device_id)
    if d is None or d.contributor_id != user.id or d.revoked_at is not None:
        raise HTTPException(404, "device not found")
    return d


@router.get("/v1/me/metrics")
def my_metrics(days: int = 30, user=Depends(contributor), db: Session = Depends(get_db)):
    """Miles, hours online and moving, and plates, for all this driver's cameras: totals and per day."""
    days = min(max(days, 1), 366)
    ids = list(db.scalars(select(Device.id).where(Device.contributor_id == user.id)))
    return {"last_7_days": metrics.by_contributor(db, [user.id], 7).get(user.id, metrics.EMPTY),
            "all_time": metrics.by_contributor(db, [user.id]).get(user.id, metrics.EMPTY),
            "daily": metrics.daily(db, ids, days)}


@router.get("/v1/me/goal")
def my_goal(user=Depends(contributor), db: Session = Depends(get_db)):
    """This month's driving goal, for select drivers only."""
    return goals.view(db, user.id)


@router.patch("/v1/me/devices/{device_id}")
def rename_device(device_id: str, body: RenameIn, user=Depends(contributor), db: Session = Depends(get_db)):
    d = _my_device(db, user, device_id)
    d.name = body.name.strip()
    return accounts.device_view(d)


@router.delete("/v1/me/devices/{device_id}")
def revoke_device(device_id: str, user=Depends(contributor), db: Session = Depends(get_db)):
    d = _my_device(db, user, device_id)
    d.revoked_at = utcnow()
    audit.record(db, action="device.revoked", actor=user, target=d.id)
    return {"ok": True}


def _caller_ip(request: Request) -> str:
    # uvicorn runs with --proxy-headers behind Caddy, so this is the caller's own address.
    return (request.client.host if request.client else "") or ""


@router.get("/v1/me/devices/nearby")
def nearby_cameras(request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """Unpaired cameras on the caller's home connection, with a link to each one's setup page."""
    return {"cameras": accounts.nearby_cameras(db, _caller_ip(request))}


@router.post("/v1/me/devices/setup-code", status_code=201)
def new_setup_code(request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """A code to type on the camera's setup page. The camera redeems it for its own key."""
    applications.check_can_pair(db, user)
    out = accounts.issue_setup_code(db, user)
    out["cameras"] = accounts.nearby_cameras(db, _caller_ip(request))
    return out


@router.post("/v1/me/devices/{device_id}/setup-link")
def device_setup_link(device_id: str, user=Depends(contributor), db: Session = Depends(get_db)):
    """Open a paired camera's setup page (to change its hotspot) for a few minutes."""
    d = _my_device(db, user, device_id)
    out = accounts.make_setup_link(db, d)
    audit.record(db, action="device.setup_link", actor=user, target=d.id)
    return out


@router.get("/v1/me/payouts")
def my_payouts(user=Depends(contributor), db: Session = Depends(get_db)):
    rows = db.execute(select(Payout).where(Payout.contributor_id == user.id).order_by(Payout.created_at.desc())
                      .limit(100)).scalars()
    return [{"payout_id": p.id, "amount_cents": p.amount_cents, "status": p.status.value, "created_at": p.created_at}
            for p in rows]


# ---------------------------------------------------------------- devices: pairing (no sign-in)

@router.post("/v1/pairing", status_code=201)
def pairing_start(body: PairStartIn, db: Session = Depends(get_db)):
    """A camera with no key asks to be paired. It shows the code to its owner and polls with the token."""
    open_now = db.scalar(select(func.count()).select_from(PairingRequest).where(
        PairingRequest.expires_at > utcnow(), PairingRequest.claimed_by.is_(None)))
    if open_now >= 5000:
        raise HTTPException(429, "pairing is busy; try again in a few minutes")
    return accounts.start_pairing(db, body.hardware_id, body.software_version)


@router.post("/v1/pairing/poll")
def pairing_poll(body: PollIn, db: Session = Depends(get_db)):
    return accounts.poll_pairing(db, body.poll_token)


@router.post("/v1/setup/checkin")
def setup_checkin(body: CheckinIn, request: Request, db: Session = Depends(get_db)):
    """A camera on home Wi-Fi says where its setup page is. No key needed: it may not have one yet."""
    accounts.camera_checkin(db, body.hardware_id, _caller_ip(request), body.setup_url, body.software_version)
    return {"ok": True, "checkin_seconds": 60}


@router.post("/v1/pairing/redeem")
def pairing_redeem(body: RedeemIn, request: Request, db: Session = Depends(get_db)):
    """A camera trades the code the driver typed on its setup page for its own key."""
    try:
        return accounts.redeem_setup_code(db, body.code, body.hardware_id, body.software_version, body.name,
                                          _caller_ip(request))
    except services.ServiceError:
        db.commit()  # keep the wrong-code count
        raise


@router.post("/v1/device/setup-link/verify")
def setup_link_verify(body: SetupTokenIn, user=Depends(contributor), db: Session = Depends(get_db)):
    """A paired camera checks a setup link before it opens its setup page."""
    device = getattr(user, "device", None)
    if device is None:
        raise HTTPException(403, "camera key required")
    if not accounts.check_setup_link(db, device, body.token):
        raise HTTPException(404, "this setup link is wrong or has expired; open a new one from the driver portal")
    return {"ok": True}


@router.post("/v1/device/metrics")
def device_metrics(body: metrics.MetricsIn, request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """A paired camera's daily miles driven, hours online/moving/reading and plates read (totals only)."""
    device = getattr(user, "device", None)
    if device is None and not request.headers.get("x-api-key"):
        raise HTTPException(403, "camera key required")
    if device is None:
        # A camera set up with `device register` carries its driver's key, not a camera key, so there is no
        # camera to file the totals under. Not 401/403: cameras treat those as a bad key and stop uploading
        # plates too. 409 makes them set metrics aside and retry later while sightings keep flowing.
        raise HTTPException(409, "camera not paired: run `dalpr pair` to record this camera's miles and hours")
    return {"ok": True, "days": metrics.record(db, device.id, body.days), **metrics.camera_settings()}


@router.post("/v1/device/tuning")
def device_tuning(body: tuning.DeviceTuningIn, request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """A paired camera sends its counts per settings bundle and gets the bundles to run (app/tuning.py)."""
    device = getattr(user, "device", None)
    if device is None and not request.headers.get("x-api-key"):
        raise HTTPException(403, "camera key required")
    if device is None:  # as for metrics: not 401/403, which would stop this camera's plate uploads
        raise HTTPException(409, "camera not paired: run `dalpr pair` to take part in tuning")
    tuning.record_counts(db, device.id, body)
    return tuning.plan(db, body.by_light)


# ---------------------------------------------------------------- operator console extras

@router.get("/v1/admin/overview")
def admin_overview(_=Depends(admin), db: Session = Depends(get_db)):
    from .models import SightingStatus
    day = utcnow() - timedelta(days=1)
    count = lambda q: int(db.scalar(q) or 0)  # noqa: E731
    return {
        "buyers_pending": count(select(func.count()).select_from(BuyerProfile).where(BuyerProfile.status == BuyerStatus.pending)),
        "flagged_sightings": count(select(func.count()).select_from(Sighting).where(Sighting.status == SightingStatus.flagged)),
        "sightings_to_check": checks.count(db, checks.needed()),
        "sightings_24h": count(select(func.count()).select_from(Sighting).where(Sighting.created_at >= day)),
        "purchases_24h": count(select(func.count()).select_from(Purchase).where(Purchase.created_at >= day)),
        "driver_applications_new": count(select(func.count()).select_from(DriverApplication).where(DriverApplication.status == "new")),
        "drivers": count(select(func.count()).select_from(User).where(User.role == Role.contributor)),
        "devices_seen_24h": count(select(func.count()).select_from(Device).where(Device.revoked_at.is_(None),
                                                                                Device.last_seen_at >= day)),
        "active_taskings": count(select(func.count()).select_from(Tasking).where(Tasking.status == TaskingStatus.active)),
    }


@router.get("/v1/admin/suppressions")
def admin_suppressions(_=Depends(admin), db: Session = Depends(get_db)):
    rows = db.execute(select(SuppressedPlate).order_by(SuppressedPlate.created_at.desc()).limit(2000)).scalars()
    return [{"plate": s.plate, "reason": s.reason, "created_at": s.created_at} for s in rows]


@router.get("/v1/admin/purchases")
def admin_purchases(plate: str | None = None, buyer_id: str | None = None, limit: int = 200,
                    _=Depends(admin), db: Session = Depends(get_db)):
    q = select(Purchase, BuyerProfile.organization_name).join(BuyerProfile, BuyerProfile.user_id == Purchase.buyer_id, isouter=True)
    if plate:
        q = q.where(Purchase.plate == services.normalize_plate(plate))
    if buyer_id:
        q = q.where(Purchase.buyer_id == buyer_id)
    q = q.order_by(Purchase.created_at.desc()).limit(min(max(limit, 1), 1000))
    return [{"purchase_id": p.id, "buyer_id": p.buyer_id, "organization_name": org, "plate": p.plate,
             "purpose": p.purpose, "case_reference": p.case_reference, "price_cents": p.price_cents,
             "status": p.status.value, "created_at": p.created_at} for p, org in db.execute(q)]


@router.get("/v1/admin/contributors")
def admin_contributors(_=Depends(admin), db: Session = Depends(get_db)):
    users = db.execute(select(User).where(User.role == Role.contributor).order_by(User.created_at.desc())
                       .limit(1000)).scalars().all()
    ids = [u.id for u in users]
    devices = defaultdict(list)
    for d in db.execute(select(Device).where(Device.contributor_id.in_(ids), Device.revoked_at.is_(None))).scalars():
        devices[d.contributor_id].append(d)
    sightings = dict(db.execute(select(Sighting.contributor_id, func.count()).where(Sighting.contributor_id.in_(ids))
                                .group_by(Sighting.contributor_id)).all())
    balances = dict(db.execute(select(LedgerEntry.account, func.sum(LedgerEntry.amount_cents))
                               .where(LedgerEntry.account.in_([f"contributor:{i}" for i in ids]))
                               .group_by(LedgerEntry.account)).all())
    week, ever = metrics.by_contributor(db, ids, 7), metrics.by_contributor(db, ids)
    selected = set(db.scalars(select(SelectDriver.user_id).where(SelectDriver.user_id.in_(ids))))
    month = goals.month_seconds(db, list(selected))
    out = []
    for u in users:
        ds = devices.get(u.id, [])
        seen = [d.last_seen_at for d in ds if d.last_seen_at]
        out.append({"user_id": u.id, "email": u.email, "active": u.active, "created_at": u.created_at,
                    "devices": len(ds), "last_seen_at": max(seen) if seen else None,
                    "sightings_kept": int(sightings.get(u.id, 0)),
                    "balance_cents": int(balances.get(f"contributor:{u.id}", 0) or 0),
                    "payout_account_set": bool(u.payout_account_ref),
                    "select_goal": {"seconds": month[u.id], "goal_hours": settings.select_goal_hours} if u.id in selected else None,
                    "last_7_days": week.get(u.id, metrics.EMPTY), "all_time": ever.get(u.id, metrics.EMPTY)})
    return out


@router.get("/v1/admin/contributors/{user_id}/metrics")
def admin_contributor_metrics(user_id: str, days: int = 30, _=Depends(admin), db: Session = Depends(get_db)):
    """One driver's daily miles and hours (for working out hourly pay), all their cameras."""
    days = min(max(days, 1), 366)
    ids = list(db.scalars(select(Device.id).where(Device.contributor_id == user_id)))
    return {"user_id": user_id, "daily": metrics.daily(db, ids, days),
            "by_device": {d.id: {"name": d.name, **v} for d in db.scalars(select(Device).where(Device.id.in_(ids)))
                          for v in [metrics.totals(db, [d.id], days).get(d.id, metrics.EMPTY)]}}


@router.put("/v1/admin/contributors/{user_id}/select")
def admin_select_driver(user_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    """Give a driver the monthly driving goal in their portal."""
    u = db.get(User, user_id)
    if u is None or u.role != Role.contributor:
        raise HTTPException(404, "driver not found")
    if db.get(SelectDriver, user_id) is None:
        db.add(SelectDriver(user_id=user_id, created_by=actor.id))
        audit.record(db, action="driver.selected", actor=actor, target=user_id)
    return {"ok": True}


@router.delete("/v1/admin/contributors/{user_id}/select")
def admin_unselect_driver(user_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    row = db.get(SelectDriver, user_id)
    if row is not None:
        db.delete(row)
        audit.record(db, action="driver.unselected", actor=actor, target=user_id)
    return {"ok": True}


# Scan map: counts per grid cell, never single reads. 3 decimal places of a degree is about 110 m.
HEATMAP_MAX_CELLS = 20000


@router.get("/v1/admin/sightings/heatmap")
def admin_heatmap(days: int = 7, digits: int = 3, _=Depends(admin), db: Session = Depends(get_db)):
    """Where plates were read: [lat, lon, count] per grid cell, rejected reads left out. days=0 means
    everything still kept (retention already purges old reads)."""
    from sqlalchemy import Numeric, cast
    from .models import SightingStatus
    digits = min(max(digits, 1), 3)
    lat = func.round(cast(Sighting.lat, Numeric(10, 6)), digits)
    lon = func.round(cast(Sighting.lon, Numeric(10, 6)), digits)
    q = select(lat, lon, func.count()).where(Sighting.status != SightingStatus.rejected)
    since = None
    if days > 0:
        since = utcnow() - timedelta(days=min(days, 3660))
        q = q.where(Sighting.observed_at >= since)
    q = q.group_by(lat, lon).order_by(func.count().desc()).limit(HEATMAP_MAX_CELLS + 1)
    rows = db.execute(q).all()
    cells = [[float(a), float(b), int(n)] for a, b, n in rows[:HEATMAP_MAX_CELLS]]
    return {"days": days, "digits": digits, "since": since, "cells": cells,
            "total": sum(c[2] for c in cells), "truncated": len(rows) > HEATMAP_MAX_CELLS}


@router.get("/v1/admin/map/states", include_in_schema=False)
def admin_map_states(request: Request, _=Depends(admin)):
    """State outlines for the scan map, from the boundary file the server already ships (no map tiles)."""
    from . import geo
    body, headers = geo.outlines_json(), {"Cache-Control": "private, max-age=86400", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        body, headers["Content-Encoding"] = _gzipped_outlines(), "gzip"
    return Response(body, media_type="application/json", headers=headers)


def _gzipped_outlines() -> bytes:
    import gzip
    from . import geo
    global _OUTLINES_GZ
    if _OUTLINES_GZ is None:
        _OUTLINES_GZ = gzip.compress(geo.outlines_json(), mtime=0)
    return _OUTLINES_GZ


_OUTLINES_GZ: bytes | None = None


@router.get("/v1/admin/sightings/recent")
def admin_recent_sightings(limit: int = 10, actor=Depends(admin), db: Session = Depends(get_db)):
    """The newest uploads, whatever their status, so staff can eyeball what cameras are sending.
    Shows plates with places and times, so each viewing is audited."""
    limit = min(max(limit, 1), 50)
    rows = db.execute(select(Sighting, User.email).join(User, User.id == Sighting.contributor_id, isouter=True)
                      .order_by(Sighting.created_at.desc(), Sighting.id.desc()).limit(limit)).all()
    out = _sighting_rows(db, rows)
    _audit_listed(db, "sightings.recent_viewed", actor, out)
    return out


def _sighting_rows(db: Session, rows) -> list[dict]:
    sightings = [s for s, _ in rows]
    marked, typed = checks.waiting(db, sightings), checks.typed(db, sightings)
    return [{"id": s.id, "plate": s.plate, "plate_region": s.plate_region, "observed_at": s.observed_at,
             "uploaded_at": s.created_at, "lat": s.lat, "lon": s.lon, "jurisdiction": s.jurisdiction,
             "confidence": s.confidence, "gps_locked": s.gps_locked, "gps_fix_age_s": s.gps_fix_age_s,
             "status": s.status.value, "reason": s.flag_reason,
             "needs_check": s.id in marked, "typed_plate": typed.get(s.id),
             "contributor_id": s.contributor_id, "driver_email": email,
             "photo_url": f"/v1/admin/sightings/{s.id}/photo" if s.image_ref else None,
             **scenes.link(db, s, f"/v1/admin/sightings/{s.id}/scene")} for s, email in rows]


def _audit_listed(db: Session, action: str, actor, out: list[dict]) -> None:
    audit.record(db, action=action, actor=actor, target=None,
                 detail={"count": len(out), "plates": [r["plate"] for r in out],
                         "sighting_ids": [r["id"] for r in out]})


@router.get("/v1/admin/sightings/to-check")
def admin_sightings_to_check(limit: int = 10, actor=Depends(admin), db: Session = Depends(get_db)):
    """How many reads wait for a check, and those that have no training image to label, newest first (app/checks.py).
    ``misread``: accepted reads whose image was already labeled with another plate."""
    rows = db.execute(select(Sighting, User.email).join(User, User.id == Sighting.contributor_id, isouter=True)
                      .where(checks.without_image()).order_by(Sighting.created_at.desc(), Sighting.id.desc())
                      .limit(min(max(limit, 1), 50))).all()
    out = _sighting_rows(db, rows)
    if out:  # the screen asks after every plate it saves, mostly for the counts
        _audit_listed(db, "sightings.to_check_viewed", actor, out)
    return {"total": checks.count(db, checks.needed()), "below": settings.check_below_confidence,
            "without_image": checks.count(db, checks.without_image()), "misread": checks.count(db, checks.misread()),
            "sightings": out}


@router.post("/v1/admin/buyers/{user_id}/invite", status_code=201)
def admin_invite_agency(user_id: str, body: InviteIn, actor=Depends(admin), db: Session = Depends(get_db)):
    """Give an agency (for example one set up through the API) its first portal administrator."""
    bp = db.get(BuyerProfile, user_id)
    if bp is None:
        raise HTTPException(404, "buyer not found")
    email = (body.email or bp.user.email).strip().lower()
    existing = db.execute(select(Account).where(Account.email == email)).scalar_one_or_none()
    if existing is not None:
        accounts.link_portal(db, existing, PortalRole.agency_admin, user_id, actor=actor)
        return {"account": accounts.account_view(existing), "invite_url": None, "linked_existing": True}
    acct = accounts.create_account(db, email=email, role=PortalRole.agency_admin, user_id=user_id, name=body.name,
                                   created_by=actor.id)
    url = accounts.issue_link(db, acct, "invite", actor=actor)
    return {"account": accounts.account_view(acct), "invite_url": url}


@router.get("/v1/admin/accounts")
def admin_accounts(role: str | None = None, _=Depends(admin), db: Session = Depends(get_db)):
    q = select(Account).order_by(Account.created_at.desc()).limit(2000)
    if role:
        r = PortalRole(role)
        q = q.where((Account.role == r) | Account.id.in_(select(AccountPortal.account_id).where(AccountPortal.role == r)))
    rows = db.execute(q).scalars().all()
    out = []
    for a in rows:
        org = _org(db, a)
        out.append({**accounts.account_view(a), "organization_name": org["organization_name"] if org else None,
                    "user_id": a.user_id})
    return out


def _user_has_account(db: Session, user_id: str) -> bool:
    return (db.execute(select(Account.id).where(Account.user_id == user_id)).first() is not None
            or db.execute(select(AccountPortal.id).where(AccountPortal.user_id == user_id)).first() is not None)


@router.post("/v1/admin/accounts/{account_id}/portals", status_code=201)
def admin_link_portal(account_id: str, body: LinkPortalIn, actor=Depends(admin), db: Session = Depends(get_db)):
    """Let an account open one more portal with the same sign-in."""
    acct = _any_account(db, account_id)
    if body.portal == "admin":
        accounts.link_portal(db, acct, PortalRole.staff, None, actor=actor)
    elif body.portal == "agency":
        if body.role not in ("officer", "agency_admin") or not body.agency_id:
            raise HTTPException(422, "give role (officer or agency_admin) and agency_id")
        if db.get(BuyerProfile, body.agency_id) is None:
            raise HTTPException(404, "agency not found")
        accounts.link_portal(db, acct, PortalRole(body.role), body.agency_id, actor=actor)
    else:
        _open_driver_portal(db, acct, actor)
    return accounts.account_view(acct)


def _open_driver_portal(db: Session, acct: Account, actor) -> str:
    """Link the driver portal to an account that doesn't open it yet. Returns the driver's user id."""
    if accounts.membership(acct, "driver") is not None:
        raise services.ServiceError(409, "portal_linked", "this account already opens the driver portal")
    # A driver record with the account's email that no sign-in opens yet (for example one made by
    # `python -m device register`) is theirs: link it, so they see the cameras and pay already on it.
    existing = db.execute(select(User).where(User.email == acct.email)).scalar_one_or_none()
    if existing is not None and existing.role == Role.contributor and not _user_has_account(db, existing.id):
        accounts.link_portal(db, acct, PortalRole.driver, existing.id, actor=actor)
        return existing.id
    # Otherwise a new driver record. Its email must be unique among users; when the account's email is
    # already another user record, the driver record gets a placeholder (the portal shows the account's).
    user = _create_user(db, f"driver+{acct.id}@accounts.invalid" if existing else acct.email, Role.contributor)
    audit.record(db, action="contributor.signup", actor=actor, target=user.id, detail={"via": "admin_link", "account": acct.id})
    accounts.link_portal(db, acct, PortalRole.driver, user.id, actor=actor)
    return user.id


# ---------------------------------------------------------------- driver applications (app/applications.py)

def _driver_for(db: Session, app: DriverApplication, actor) -> str:
    """The driver record for an approved applicant, with a sign-in that opens it. Returns its user id."""
    acct = db.execute(select(Account).where(Account.email == app.email)).scalar_one_or_none()
    if acct is not None:
        if not acct.active:
            raise services.ServiceError(409, "account_off", "this person's account is turned off; turn it on in the Accounts tab first")
        m = accounts.membership(acct, "driver")
        user_id = m[1] if m is not None else _open_driver_portal(db, acct, actor)
    else:
        user = db.execute(select(User).where(User.email == app.email)).scalar_one_or_none()
        if user is None:
            user = _create_user(db, app.email, Role.contributor)
            audit.record(db, action="contributor.signup", actor=actor, target=user.id, detail={"via": "application"})
        elif user.role != Role.contributor:
            raise services.ServiceError(409, "email_taken", "this email belongs to an agency record with no sign-in; invite the agency first")
        user_id = user.id
        accounts.create_account(db, email=app.email, role=PortalRole.driver, user_id=user_id, name=app.name, created_by=actor.id)
    if db.get(DriverHome, user_id) is None:
        db.add(DriverHome(user_id=user_id, state=app.state))
    return user_id


def _invite_for(db: Session, app: DriverApplication, actor) -> str | None:
    """A link to set a password, or None when they already have one and can just sign in."""
    acct = db.execute(select(Account).where(Account.email == app.email)).scalar_one_or_none()
    if acct is None or acct.password_hash is not None:
        return None
    return accounts.issue_link(db, acct, "invite", actor=actor)


@router.get("/v1/admin/driver-applications")
def admin_applications(status: Literal[applications.STATUSES] | None = None, city: str | None = None, min_hours: int = 0,
                       sort: Literal["hours", "newest"] = "hours", _=Depends(admin), db: Session = Depends(get_db)):
    return applications.listing(db, status=status, city=city, min_hours=min_hours, newest=sort == "newest")


@router.put("/v1/admin/driver-places")
def admin_set_places(body: PlacesIn, actor=Depends(admin), db: Session = Depends(get_db)):
    """How many drivers may have a camera; null for no limit. Lowering it takes nothing away from current drivers."""
    applications.set_limit(db, body.limit, actor)
    return {"ok": True}


@router.post("/v1/admin/driver-applications/{application_id}/approve")
def admin_approve_application(application_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    app = applications.get(db, application_id)
    applications.approve(db, app, lambda: _driver_for(db, app, actor), actor)
    return {"ok": True, "invite_url": _invite_for(db, app, actor)}


@router.post("/v1/admin/driver-applications/{application_id}/status")
def admin_application_status(application_id: str, body: ApplicationStatusIn, actor=Depends(admin), db: Session = Depends(get_db)):
    applications.set_status(db, applications.get(db, application_id), body.status, actor)
    return {"ok": True}


@router.post("/v1/admin/driver-applications/{application_id}/link")
def admin_application_link(application_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    """A fresh invite link, for when the first one expired or got lost."""
    app = applications.get(db, application_id)
    url = _invite_for(db, app, actor) if app.status == "approved" else None
    if url is None:
        raise services.ServiceError(409, "no_invite", "only an approved driver who hasn't set a password yet needs a link")
    return {"invite_url": url}


@router.delete("/v1/admin/driver-applications/{application_id}")
def admin_delete_application(application_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    applications.delete(db, applications.get(db, application_id), actor)
    return {"ok": True}


@router.delete("/v1/admin/accounts/{account_id}/portals/{portal}")
def admin_unlink_portal(account_id: str, portal: str, actor=Depends(admin), db: Session = Depends(get_db)):
    acct = _any_account(db, account_id)
    if portal == "admin":
        _not_self(actor, acct)
    accounts.unlink_portal(db, acct, portal, actor=actor)
    return accounts.account_view(acct)


@router.post("/v1/admin/staff", status_code=201)
def admin_add_staff(body: NewAccountIn, actor=Depends(admin), db: Session = Depends(get_db)):
    acct = accounts.create_account(db, email=body.email, role=PortalRole.staff, user_id=None, name=body.name,
                                   created_by=actor.id)
    audit.record(db, action="staff.added", actor=actor, target=acct.id, detail={"email": acct.email})
    return {"account": accounts.account_view(acct), "invite_url": accounts.issue_link(db, acct, "invite", actor=actor)}


def _any_account(db: Session, account_id: str) -> Account:
    acct = db.get(Account, account_id)
    if acct is None:
        raise HTTPException(404, "account not found")
    return acct


@router.post("/v1/admin/accounts/{account_id}/deactivate")
def admin_deactivate(account_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    acct = _any_account(db, account_id)
    _not_self(actor, acct)
    return _set_active(db, actor, acct, False)


@router.post("/v1/admin/accounts/{account_id}/reactivate")
def admin_reactivate(account_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    return _set_active(db, actor, _any_account(db, account_id), True)


@router.post("/v1/admin/accounts/{account_id}/reset")
def admin_reset(account_id: str, body: ResetIn, actor=Depends(admin), db: Session = Depends(get_db)):
    acct = _any_account(db, account_id)
    _not_self(actor, acct)
    return _reset(db, actor, acct, body.clear_mfa)
