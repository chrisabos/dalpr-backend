"""Driver applications: people apply at /drive/, staff pick who drives in the operator console.

A limited number of drivers have a camera. Staff set that number; an approved application or a paired camera
takes one place. With sign-up closed (``settings.driver_signup_open``), approval is the only way to a new driver account.
"""
from __future__ import annotations

import re
import time
from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import audit
from .config import settings
from .db import utcnow
from .models import Account, Device, DriverApplication, DriverPlaces, User
from .services import ServiceError

STATUSES = ("new", "waitlist", "approved", "declined")
DRIVING = ("commute", "rideshare", "delivery", "work_vehicle", "other")

_recent: dict[str, list[float]] = defaultdict(list)  # caller's address -> times; one web process, so memory is enough


def check_rate(ip: str) -> None:
    now = time.monotonic()
    if len(_recent) > 5000:
        for k in [k for k, v in _recent.items() if v[-1] < now - 3600]:
            del _recent[k]
    times = [t for t in _recent.get(ip, ()) if t > now - 3600]
    if len(times) >= settings.max_applications_per_hour:
        raise ServiceError(429, "too_many_attempts", "too many applications from this connection; try again in an hour")
    _recent[ip] = [*times, now]


def clean_city(city: str, state: str) -> str:
    """"  grovetown, ga" -> "Grovetown": the same town typed differently must land under one filter."""
    city = " ".join(city.split()).strip(" ,.")
    city = re.sub(rf"(,\s*|\s+){re.escape(state)}$", "", city, flags=re.I).strip(" ,.")
    return city.title() if city.islower() or city.isupper() else city


def city_key(city: str, state: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", city.casefold()).split()) + "|" + state


def submit(db: Session, *, name: str, email: str, phone: str | None, city: str, state: str, hours_per_week: int,
           driving: str, note: str | None) -> None:
    """Saves an application. Applying again with the same email replaces the answers until staff decide. The
    caller never learns whether the email was known."""
    email, name = email.strip().lower(), " ".join(name.split())
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ServiceError(422, "invalid_email", "enter a valid email address")
    if len(name) < 2:
        raise ServiceError(422, "invalid_name", "enter your name")
    city = clean_city(city, state)
    if not any(ch.isalpha() for ch in city):
        raise ServiceError(422, "invalid_city", "enter the city you drive in most")
    row = db.execute(select(DriverApplication).where(DriverApplication.email == email)).scalar_one_or_none()
    if row is None:
        row = DriverApplication(email=email, status="new")
        db.add(row)
    elif row.status not in ("new", "waitlist"):
        return
    row.name, row.phone, row.note = name, (phone or "").strip() or None, (note or "").strip() or None
    row.city, row.city_key, row.state = city, city_key(city, state), state
    row.hours_per_week, row.driving = hours_per_week, driving
    try:
        db.flush()
    except IntegrityError:  # the same form sent twice at once: the other one is saved
        db.rollback()


# ---------------------------------------------------------------- places

def places(db: Session, *, lock: bool = False) -> dict:
    q = select(DriverPlaces).where(DriverPlaces.id == 1)
    row = db.execute(q.with_for_update() if lock else q).scalar_one_or_none()
    with_camera = set(db.scalars(select(Device.contributor_id).where(Device.revoked_at.is_(None)).distinct()))
    approved = set(db.scalars(select(DriverApplication.user_id).where(DriverApplication.status == "approved")))
    return {"limit": row.limit if row else None, "used": len(with_camera | approved), "with_camera": len(with_camera),
            "holders": with_camera | approved}


def _check_free(p: dict, user_id: str | None, message: str) -> None:
    if p["limit"] is not None and user_id not in p["holders"] and p["used"] >= p["limit"]:
        raise ServiceError(409, "places_full", message)


def set_limit(db: Session, limit: int | None, actor) -> None:
    row = db.get(DriverPlaces, 1)
    if row is None:
        row = DriverPlaces(id=1)
        db.add(row)
    audit.record(db, action="driver_places.set", actor=actor, detail={"from": row.limit, "to": limit})
    row.limit = limit


def check_can_pair(db: Session, user: User) -> None:
    """Before a driver adds a camera: not if staff took the approval back, and not past the limit."""
    status = db.scalar(select(DriverApplication.status).where(DriverApplication.user_id == user.id))
    if status not in (None, "approved"):
        raise ServiceError(403, "not_approved", "your account isn't approved to add a camera; contact us")
    _check_free(places(db, lock=True), user.id, "all camera places are taken right now; contact us")


# ---------------------------------------------------------------- staff

def get(db: Session, application_id: str) -> DriverApplication:
    row = db.execute(select(DriverApplication).where(DriverApplication.id == application_id)
                     .with_for_update()).scalar_one_or_none()
    if row is None:
        raise ServiceError(404, "not_found", "application not found")
    return row


def listing(db: Session, *, status: str | None, city: str | None, min_hours: int, newest: bool) -> dict:
    A = DriverApplication
    in_status = (A.status == status,) if status else ()
    cities = defaultdict(lambda: [None, 0])
    for key, name, state, n in db.execute(select(A.city_key, func.min(A.city), A.state, func.count())
                                          .where(*in_status).group_by(A.city_key, A.state)):
        cities[key] = [f"{name}, {state}", n]
    q = select(A).where(*in_status, A.hours_per_week >= min_hours)
    if city:
        q = q.where(A.city_key == city)
    q = q.order_by(A.created_at.desc()) if newest else q.order_by(A.hours_per_week.desc(), A.created_at)
    rows = db.execute(q.limit(1000)).scalars().all()
    ids = [r.user_id for r in rows if r.user_id]
    cameras = dict(db.execute(select(Device.contributor_id, func.count()).where(
        Device.contributor_id.in_(ids), Device.revoked_at.is_(None)).group_by(Device.contributor_id)).all())
    accts = {a.email: a for a in db.scalars(select(Account).where(Account.email.in_([r.email for r in rows if r.user_id])))}
    p = places(db)
    del p["holders"]
    return {"places": p, "cities": [{"key": k, "name": n, "count": c} for k, (n, c) in
                                    sorted(cities.items(), key=lambda i: (-i[1][1], i[1][0]))],
            "applications": [{
                "id": r.id, "status": r.status, "name": r.name, "email": r.email, "phone": r.phone, "city": r.city,
                "state": r.state, "hours_per_week": r.hours_per_week, "driving": r.driving, "note": r.note,
                "applied_at": r.created_at, "decided_at": r.decided_at, "cameras": cameras.get(r.user_id, 0),
                "has_account": r.user_id is not None,
                "invite_pending": bool(r.user_id and r.email in accts and accts[r.email].password_hash is None),
            } for r in rows]}


def approve(db: Session, row: DriverApplication, user_id_for, actor) -> None:
    """``user_id_for()`` makes (or finds) the driver record, once there is known to be a place."""
    if row.status == "approved":
        raise ServiceError(409, "already_approved", "this application is already approved")
    _check_free(places(db, lock=True), row.user_id, "every camera place is taken; raise the limit or take one back first")
    row.user_id = user_id_for()
    _decide(db, row, "approved", actor)


def set_status(db: Session, row: DriverApplication, status: str, actor) -> None:
    """Waiting list or declined. From approved, this takes the place back: the driver's cameras stop uploading."""
    stopped = 0
    if row.status == "approved":
        for d in db.scalars(select(Device).where(Device.contributor_id == row.user_id, Device.revoked_at.is_(None))):
            d.revoked_at = utcnow()
            stopped += 1
            audit.record(db, action="device.revoked", actor=actor, target=d.id)
    _decide(db, row, status, actor, cameras_stopped=stopped)


def _decide(db: Session, row: DriverApplication, status: str, actor, **detail) -> None:
    # No name or email in the log: its entries can't be deleted, and an application can.
    audit.record(db, action="driver_application.status", actor=actor, target=row.id,
                 detail={"from": row.status, "to": status, "user_id": row.user_id, **detail})
    row.status, row.decided_at = status, utcnow()


def delete(db: Session, row: DriverApplication, actor) -> None:
    if row.user_id:
        raise ServiceError(409, "has_account", "this driver has an account; turn it off in the Accounts tab instead")
    audit.record(db, action="driver_application.deleted", actor=actor, target=row.id)
    db.delete(row)
