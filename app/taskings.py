"""Police taskings (hotlist): an agency asks to be alerted when a plate is next sighted.

Rules:
- Only verified law-enforcement buyers with the law_enforcement purpose approved can task.
- Each tasking has a reason category, a hotlist source and a case number, and expires
  automatically after 7-30 days (configurable, and per-state limits can shorten it).
- Matching happens server-side on ingestion. The contributor's response is identical
  whether or not the plate was wanted.
- Alerts carry only the triggering (latest) sighting, at most one per cooldown, and hold
  no location themselves; after the 21-day purge the location is gone.
- Everything is audited.
"""
from __future__ import annotations

import secrets
from datetime import timedelta
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import audit, jurisdiction, notify
from .config import settings
from .db import utcnow
from .models import (
    AlertStatus, BuyerStatus, LedgerEntry, Sighting, SightingStatus, SuppressedPlate, Tasking, TaskingAlert,
    TaskingStatus, User, new_id,
)
from .services import ServiceError, normalize_plate


def require_agency(user: User):
    bp = user.buyer_profile
    if (bp is None or bp.status != BuyerStatus.verified
            or bp.organization_type not in settings.law_enforcement_org_types
            or "law_enforcement" not in (bp.approved_purposes or [])):
        raise ServiceError(403, "not_law_enforcement", "only verified law-enforcement agencies can use taskings")
    return bp


def set_alert_settings(db: Session, agency: User, webhook_url: str | None, alert_email: str | None,
                       rotate_secret: bool = False) -> dict:
    bp = require_agency(agency)
    if webhook_url:
        u = urlparse(webhook_url)
        if u.scheme != "https" and not settings.allow_insecure_webhooks:
            raise ServiceError(422, "insecure_webhook", "webhook URL must use https")
        if not u.hostname:
            raise ServiceError(422, "invalid_webhook", "webhook URL has no host")
        if settings.app_env == "production":
            try:
                notify.check_public_host(webhook_url)
            except notify.DeliveryError as e:
                raise ServiceError(422, "invalid_webhook", str(e))
    bp.alert_webhook_url, bp.alert_email = webhook_url, alert_email
    new_secret = None
    if webhook_url and (rotate_secret or not bp.alert_webhook_secret):
        new_secret = bp.alert_webhook_secret = secrets.token_hex(32)
    audit.record(db, action="agency.alert_settings", actor=agency, target=agency.id,
                 detail={"webhook_host": urlparse(webhook_url).hostname if webhook_url else None,
                         "email_set": bool(alert_email), "secret_rotated": bool(new_secret)})
    return {"webhook_url": webhook_url, "alert_email": alert_email, "webhook_secret": new_secret}


def agency_profile(agency: User) -> dict:
    """What the portal needs to draw itself: the agency's own record, its alert settings
    (never the webhook secret) and the tasking options this server accepts."""
    bp = require_agency(agency)
    return {"organization_name": bp.organization_name, "jurisdiction": bp.jurisdiction,
            "approved_purposes": bp.approved_purposes or [],
            "alert_settings": {"webhook_url": bp.alert_webhook_url, "alert_email": bp.alert_email,
                               "webhook_secret_set": bool(bp.alert_webhook_secret)},
            "tasking_options": {"reasons": list(settings.tasking_reasons), "sources": list(settings.tasking_sources),
                                "min_days": settings.tasking_min_days, "max_days": settings.tasking_max_days,
                                "default_days": settings.tasking_default_days}}


def _expire_if_due(t: Tasking, now) -> None:
    if t.status == TaskingStatus.active and t.expires_at <= now:
        t.status, t.ended_at = TaskingStatus.expired, t.expires_at


def create_tasking(db: Session, agency: User, raw_plate: str, reason: str, source: str,
                   case_reference: str, days: int | None) -> Tasking:
    bp = require_agency(agency)
    plate = normalize_plate(raw_plate)
    days = settings.tasking_default_days if days is None else days
    detail = {"reason": reason, "source": source, "case_reference": case_reference, "days": days}

    def deny(status, code, message):
        audit.record(db, action="tasking.denied", actor=agency, target=plate, detail={**detail, "why": message})
        raise ServiceError(status, code, message)

    if reason not in settings.tasking_reasons:
        deny(422, "invalid_reason", f"reason must be one of {list(settings.tasking_reasons)}")
    if source not in settings.tasking_sources:
        deny(422, "invalid_source", f"source must be one of {list(settings.tasking_sources)}")
    if not settings.tasking_min_days <= days <= settings.tasking_max_days:
        deny(422, "invalid_duration", f"days must be {settings.tasking_min_days}-{settings.tasking_max_days}")
    if not (bp.alert_webhook_url or bp.alert_email):
        deny(409, "no_alert_destination", "set a webhook URL or alert email first")
    denial = jurisdiction.tasking_create_denial(bp.jurisdiction, reason, source, days)
    if denial:
        deny(403, "jurisdiction_denied", denial)
    active = db.scalar(select(func.count()).select_from(Tasking).where(
        Tasking.agency_id == agency.id, Tasking.status == TaskingStatus.active, Tasking.expires_at > utcnow()))
    if active >= settings.max_active_taskings_per_agency:
        deny(429, "too_many_taskings", "active tasking limit reached")
    dup = db.execute(select(Tasking).where(
        Tasking.agency_id == agency.id, Tasking.plate == plate, Tasking.case_reference == case_reference,
        Tasking.status == TaskingStatus.active, Tasking.expires_at > utcnow())).scalar_one_or_none()
    if dup:
        return dup

    now = utcnow()
    t = Tasking(agency_id=agency.id, plate=plate, reason=reason, source=source, case_reference=case_reference,
                created_at=now, expires_at=now + timedelta(days=days))
    db.add(t)
    db.flush()
    audit.record(db, action="tasking.created", actor=agency, target=plate, detail={**detail, "tasking_id": t.id})
    return t


def cancel_tasking(db: Session, agency: User, tasking_id: str) -> Tasking:
    require_agency(agency)
    t = db.get(Tasking, tasking_id)
    if t is None or t.agency_id != agency.id:
        raise ServiceError(404, "not_found", "tasking not found")
    _expire_if_due(t, utcnow())
    if t.status == TaskingStatus.active:
        t.status, t.ended_at = TaskingStatus.cancelled, utcnow()
        audit.record(db, action="tasking.cancelled", actor=agency, target=t.plate, detail={"tasking_id": t.id})
    return t


def _sighting_view(s: Sighting | None, tasking_id: str | None = None) -> dict | None:
    if s is None:
        return None
    out = {"observed_at": s.observed_at, "lat": s.lat, "lon": s.lon, "jurisdiction": s.jurisdiction,
           "confidence": s.confidence,
           # False: no GPS lock when the plate was seen; lat/lon is the camera's last known spot.
           "gps_locked": s.gps_locked, "gps_fix_age_s": s.gps_fix_age_s}
    if tasking_id:
        # Fetch with the agency's API key; lets an officer confirm the plate before acting.
        out["photo_url"] = f"/v1/taskings/{tasking_id}/photo" if s.image_ref else None
    return out


def tasking_photo(db: Session, agency: User, tasking_id: str, scene: bool = False) -> bytes:
    """Photo of the latest sighting that alerted this tasking, if one is kept. ``scene``: the full photo."""
    from . import photos, scenes
    from .services import within_retention
    require_agency(agency)
    t = db.get(Tasking, tasking_id)
    if t is None or t.agency_id != agency.id:
        raise ServiceError(404, "not_found", "tasking not found")
    s = db.execute(select(Sighting).join(TaskingAlert, TaskingAlert.sighting_id == Sighting.id)
                   .where(TaskingAlert.tasking_id == t.id)
                   .order_by(Sighting.observed_at.desc()).limit(1)).scalar_one_or_none()
    data = None
    if s is not None and within_retention(s):
        data = scenes.read(s.id) if scene else photos.read(s.image_ref) if s.image_ref else None
    if data is None:
        raise ServiceError(404, "no_photo", "no photo is kept for this tasking's latest alert")
    audit.record(db, action="tasking.scene_viewed" if scene else "tasking.photo_viewed", actor=agency, target=t.plate,
                 detail={"tasking_id": t.id, "sighting_id": s.id})
    return data


def tasking_view(db: Session, t: Tasking, include_latest: bool) -> dict:
    out = {"tasking_id": t.id, "plate": t.plate, "reason": t.reason, "source": t.source,
           "case_reference": t.case_reference, "status": t.status.value, "created_at": t.created_at,
           "expires_at": t.expires_at, "match_count": t.match_count, "last_alert_at": t.last_alert_at}
    if include_latest:
        # Latest matched sighting only; never the trail. Gone once purged.
        latest = db.execute(select(Sighting).join(TaskingAlert, TaskingAlert.sighting_id == Sighting.id)
                            .where(TaskingAlert.tasking_id == t.id)
                            .order_by(Sighting.observed_at.desc()).limit(1)).scalar_one_or_none()
        out["latest_sighting"] = _sighting_view(latest, t.id)
        if latest is not None:
            from . import scenes
            out["latest_sighting"] |= scenes.link(db, latest, f"/v1/taskings/{t.id}/scene")
    return out


def get_tasking(db: Session, agency: User, tasking_id: str) -> dict:
    require_agency(agency)
    t = db.get(Tasking, tasking_id)
    if t is None or t.agency_id != agency.id:
        raise ServiceError(404, "not_found", "tasking not found")
    _expire_if_due(t, utcnow())
    audit.record(db, action="tasking.viewed", actor=agency, target=t.plate, detail={"tasking_id": t.id})
    return tasking_view(db, t, include_latest=True)


def list_taskings(db: Session, agency: User, active_only: bool = True) -> list[dict]:
    require_agency(agency)
    now = utcnow()
    q = select(Tasking).where(Tasking.agency_id == agency.id).order_by(Tasking.created_at.desc()).limit(1000)
    rows = db.execute(q).scalars().all()
    for t in rows:
        _expire_if_due(t, now)
    return [tasking_view(db, t, include_latest=False) for t in rows
            if not active_only or t.status == TaskingStatus.active]


# ---------------------------------------------------------------- matching

def match_sighting(db: Session, s: Sighting) -> list[TaskingAlert]:
    """Called on every accepted sighting. Creates pending alerts; never affects the contributor response."""
    if s.status != SightingStatus.accepted:
        return []
    now = utcnow()
    taskings = db.execute(select(Tasking).where(
        Tasking.plate == s.plate, Tasking.status == TaskingStatus.active)).scalars().all()
    if not taskings:
        return []
    suppressed = db.get(SuppressedPlate, s.plate) is not None
    alerts = []
    for t in taskings:
        _expire_if_due(t, now)
        if t.status != TaskingStatus.active:
            continue
        agency = db.get(User, t.agency_id)
        bp = agency.buyer_profile
        why = None
        if suppressed:
            why = "plate suppressed"
        elif bp.status != BuyerStatus.verified:
            why = "agency not verified"
        elif s.observed_at < t.created_at - timedelta(minutes=5):
            why = "sighting predates tasking"  # e.g. late batch upload of an old drive
        else:
            why = jurisdiction.tasking_match_denial(s.jurisdiction, bp.jurisdiction, t.reason, t.source)
        if why is None and t.last_alert_at and now - t.last_alert_at < timedelta(minutes=settings.tasking_alert_cooldown_minutes):
            why = "cooldown"
        if why:
            audit.record(db, action="tasking.match_suppressed", target=t.plate,
                         detail={"tasking_id": t.id, "sighting_id": s.id, "why": why})
            continue
        a = TaskingAlert(tasking_id=t.id, sighting_id=s.id, contributor_id=s.contributor_id)
        db.add(a)
        t.match_count += 1
        t.last_alert_at = now
        db.flush()
        alerts.append(a)
        audit.record(db, action="tasking.matched", target=t.plate,
                     detail={"tasking_id": t.id, "alert_id": a.id, "sighting_id": s.id, "agency_id": t.agency_id})
        if settings.tasking_bonus_cents > 0:
            _pay_bonus(db, s.contributor_id, a)
    return alerts


def _pay_bonus(db: Session, contributor_id: str, alert: TaskingAlert) -> None:
    # Shown to the contributor as an ordinary "earning" (see services.contributor_earnings),
    # so it doesn't reveal that a plate was on a hotlist.
    txn = new_id()
    amt = settings.tasking_bonus_cents
    available_at = utcnow() + timedelta(days=settings.earnings_hold_days)
    db.add(LedgerEntry(txn_id=txn, account="platform:tasking_bonus_expense", amount_cents=-amt, kind="tasking_bonus"))
    db.add(LedgerEntry(txn_id=txn, account=f"contributor:{contributor_id}", amount_cents=amt, kind="tasking_bonus",
                       available_at=available_at))
    audit.record(db, action="tasking.bonus", target=alert.id, detail={"amount_cents": amt})


# ---------------------------------------------------------------- delivery

def deliver_pending(db: Session, limit: int = 200) -> dict:
    counts = {"delivered": 0, "retry": 0, "failed": 0, "undeliverable": 0}
    alerts = db.execute(select(TaskingAlert).where(TaskingAlert.status == AlertStatus.pending)
                        .order_by(TaskingAlert.created_at).limit(limit)).scalars().all()
    for a in alerts:
        t = db.get(Tasking, a.tasking_id)
        s = db.get(Sighting, a.sighting_id)
        bp = db.get(User, t.agency_id).buyer_profile
        _expire_if_due(t, utcnow())
        if s is None or t.status == TaskingStatus.cancelled or bp.status != BuyerStatus.verified:
            a.status = AlertStatus.undeliverable
            counts["undeliverable"] += 1
            audit.record(db, action="alert.undeliverable", target=t.plate, detail={"alert_id": a.id})
            continue
        payload = {"alert_id": a.id, "tasking_id": t.id, "plate": t.plate, "reason": t.reason,
                   "case_reference": t.case_reference, "sighting": _sighting_view(s, t.id)}
        # The device uploads the photo just after the sighting, so it may not be here yet: always
        # give the link; it answers 404 until the photo arrives (usually within a minute).
        payload["sighting"]["photo_url"] = f"/v1/taskings/{t.id}/photo"
        payload["sighting"]["scene_url"] = f"/v1/taskings/{t.id}/scene"  # the full photo; also comes later
        a.attempts += 1
        errors = []
        if bp.alert_webhook_url:
            try:
                notify.notifier.send_webhook(url=bp.alert_webhook_url, secret=bp.alert_webhook_secret,
                                             alert_id=a.id, payload=payload)
            except notify.DeliveryError as e:
                errors.append(str(e))
                notify.log.warning("alert %s webhook attempt %d failed: %s", a.id, a.attempts, e)
        if bp.alert_email and a.attempts == 1:  # email once; only the webhook is retried
            s_ = payload["sighting"]
            notify.notifier.send_email(
                to=bp.alert_email, subject=f"Plate {t.plate} sighted ({t.reason}, case {t.case_reference})",
                body=f"Seen {s_['observed_at']:%Y-%m-%d %H:%M} UTC at {s_['lat']:.5f},{s_['lon']:.5f} "
                     f"({s_['jurisdiction']}). "
                     + ("" if s_.get("gps_locked", True) else
                        "NO GPS LOCK when seen: the location is the camera's last known position"
                        + (f", {s_['gps_fix_age_s']:.0f} s old. " if s_.get("gps_fix_age_s") is not None else ". "))
                     + f"Alert {a.id}.")
        delivered = (bp.alert_webhook_url and not errors) or (not bp.alert_webhook_url and bp.alert_email)
        if delivered:
            a.status, a.delivered_at, a.last_error = AlertStatus.delivered, utcnow(), None
            counts["delivered"] += 1
            audit.record(db, action="alert.delivered", target=t.plate,
                         detail={"alert_id": a.id, "attempts": a.attempts})
        else:
            a.last_error = "; ".join(errors)[:256]
            if a.attempts >= settings.alert_max_attempts:
                a.status = AlertStatus.failed
                counts["failed"] += 1
                audit.record(db, action="alert.failed", target=t.plate, detail={"alert_id": a.id, "error": a.last_error})
            else:
                counts["retry"] += 1
    db.flush()
    return counts


def expire_due(db: Session) -> int:
    now = utcnow()
    rows = db.execute(select(Tasking).where(Tasking.status == TaskingStatus.active,
                                            Tasking.expires_at <= now)).scalars().all()
    for t in rows:
        _expire_if_due(t, now)
        audit.record(db, action="tasking.expired", target=t.plate, detail={"tasking_id": t.id})
    db.flush()
    return len(rows)
