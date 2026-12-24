"""Business logic. API handlers stay thin and call into here."""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import audit, frames, geo, jurisdiction, payments, photos, pricing, scenes, similar, training, tuning
from .config import settings
from .db import utcnow
from .models import (
    BuyerStatus, LedgerEntry, Payout, PayoutStatus, Purchase, PurchaseItem, PurchaseStatus, Sighting,
    SightingStatus, SuppressedPlate, User, new_id,
)


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ---------------------------------------------------------------- helpers

_PLATE_RE = re.compile(r"[^A-Z0-9]")


def normalize_plate(raw: str) -> str:
    p = _PLATE_RE.sub("", raw.upper())
    # Common OCR confusions are NOT folded here (O/0, I/1) because that would merge
    # distinct real plates; fuzzy matching belongs in a separate, reviewed search.
    if not 2 <= len(p) <= 8:
        raise ServiceError(422, "invalid_plate", "plate must be 2-8 letters/digits")
    return p


def haversine_m(lat1, lon1, lat2, lon2) -> float:
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def is_suppressed(db: Session, plate: str) -> bool:
    return db.get(SuppressedPlate, plate) is not None


# ---------------------------------------------------------------- ingestion

def ingest_sighting(db: Session, contributor: User, data: dict) -> tuple[str, Sighting | None, str | None]:
    """Returns (result, sighting, reason). result in accepted|flagged|duplicate|rejected."""
    now = utcnow()
    try:
        plate = normalize_plate(data["plate"])
    except ServiceError as e:
        return "rejected", None, e.message

    if data.get("client_report_id"):
        existing = db.execute(select(Sighting).where(
            Sighting.contributor_id == contributor.id,
            Sighting.client_report_id == data["client_report_id"])).scalar_one_or_none()
        if existing:
            return "duplicate", existing, "client_report_id already submitted"

    observed_at: datetime = data["observed_at"]
    if observed_at.tzinfo is not None:
        observed_at = observed_at.astimezone(timezone.utc).replace(tzinfo=None)
    if observed_at > now + timedelta(minutes=5):
        return "rejected", None, "observed_at is in the future"
    if observed_at < now - timedelta(days=settings.max_sighting_age_days):
        return "rejected", None, f"observed_at older than {settings.max_sighting_age_days} days"

    lat, lon = data["lat"], data["lon"]
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return "rejected", None, "invalid coordinates"

    # Jurisdiction comes from the GPS fix, never from the device's own claim.
    code = geo.state_for(lat, lon)
    if code is None:
        return "rejected", None, "location is outside supported US jurisdictions"
    if not jurisdiction.can_collect(code):
        return "rejected", None, f"collection not permitted in {code}"
    near = geo.near_any(jurisdiction.collection_blocked_codes(), lat, lon, settings.blocked_border_buffer_km)
    if near:
        return "rejected", None, f"within {settings.blocked_border_buffer_km:g} km of {near}, where collection is not permitted"

    hour_count = db.scalar(select(func.count()).select_from(Sighting).where(
        Sighting.contributor_id == contributor.id, Sighting.created_at >= now - timedelta(hours=1)))
    if hour_count >= settings.max_reports_per_contributor_per_hour:
        return "rejected", None, "rate limit exceeded"

    # Dedupe: same contributor, same plate, close in time and space.
    window = timedelta(seconds=settings.dedupe_window_seconds)
    for s in db.execute(select(Sighting).where(
            Sighting.contributor_id == contributor.id, Sighting.plate == plate,
            Sighting.observed_at.between(observed_at - window, observed_at + window))).scalars():
        if haversine_m(lat, lon, s.lat, s.lon) <= settings.dedupe_radius_m:
            return "duplicate", s, "same plate reported nearby within dedupe window"

    # Fraud: contributor's adjacent sightings imply impossible travel speed.
    status, flag_reason = SightingStatus.accepted, None
    neighbours = [
        db.execute(select(Sighting).where(Sighting.contributor_id == contributor.id, Sighting.observed_at <= observed_at)
                   .order_by(Sighting.observed_at.desc()).limit(1)).scalar_one_or_none(),
        db.execute(select(Sighting).where(Sighting.contributor_id == contributor.id, Sighting.observed_at > observed_at)
                   .order_by(Sighting.observed_at.asc()).limit(1)).scalar_one_or_none(),
    ]
    for n in filter(None, neighbours):
        hours = max(abs((observed_at - n.observed_at).total_seconds()) / 3600, 1 / 3600)
        kmh = haversine_m(lat, lon, n.lat, n.lon) / 1000 / hours
        if kmh > settings.max_plausible_speed_kmh:
            status, flag_reason = SightingStatus.flagged, f"implausible travel speed {kmh:.0f} km/h"
            break

    s = Sighting(contributor_id=contributor.id, plate=plate, plate_region=(data.get("plate_region") or None),
                 observed_at=observed_at, lat=lat, lon=lon, jurisdiction=code, confidence=data.get("confidence"),
                 # Photos arrive only via upload_photo; a client-supplied image_ref is ignored (never a path).
                 image_ref=None, status=status, flag_reason=flag_reason,
                 client_report_id=data.get("client_report_id"),
                 gps_locked=data.get("gps_locked", True) is not False, gps_fix_age_s=data.get("gps_fix_age_s"),
                 bundle_id=tuning.bundle_for(db, data.get("bundle")),
                 look=data.get("look") if data.get("look") in tuning.LOOKS else None)
    db.add(s)
    db.flush()
    if s.look:  # from a camera that counts the steps before this one too
        tuning.received(db, s.bundle_id)
    return status.value, s, flag_reason


# ---------------------------------------------------------------- buyer checks

def require_verified_buyer(buyer: User, purpose: str | None = None):
    bp = buyer.buyer_profile
    if bp is None or bp.status != BuyerStatus.verified:
        raise ServiceError(403, "buyer_not_verified", "buyer account is not verified")
    if purpose is not None and purpose not in (bp.approved_purposes or []):
        raise ServiceError(403, "purpose_not_approved", f"purpose '{purpose}' is not approved for this account")


def _latest_sellable_sighting(db: Session, buyer: User, plate: str, purpose: str, context: dict):
    """The plate's single most recent sighting this buyer may lawfully buy, or None.

    Only one sighting is ever sold per lookup, never a trail of past locations. A sighting
    is skipped if it is older than the lookback window or its jurisdiction's retention
    period (even if the purge job hasn't run yet), or if jurisdiction rules deny the sale.
    """
    now = utcnow()
    since = now - timedelta(days=settings.effective_lookback_days)
    rows = db.execute(select(Sighting).where(
        Sighting.plate == plate, Sighting.status == SightingStatus.accepted, Sighting.observed_at >= since,
    ).order_by(Sighting.observed_at.desc())).scalars()
    denied = Counter()
    for s in rows:
        if s.observed_at < now - timedelta(days=int(jurisdiction.rules_for(s.jurisdiction)["retention_days"])):
            denied["past retention"] += 1
            continue
        reason = jurisdiction.sale_denial(s.jurisdiction, buyer.buyer_profile.jurisdiction, purpose, context)
        if reason:
            denied[reason] += 1
            continue
        return s, denied
    return None, denied


def check_availability(db: Session, buyer: User, raw_plate: str, purpose: str, with_similar: bool = False) -> dict:
    """Yes/no + price only, no location. Still audited: it reveals whether a plate was seen.

    ``with_similar`` adds plates close to the typed one that this buyer could look up (app/similar.py)."""
    require_verified_buyer(buyer, purpose)
    plate = normalize_plate(raw_plate)
    if is_suppressed(db, plate):
        sighting, denied = None, Counter()
    else:
        sighting, denied = _latest_sellable_sighting(db, buyer, plate, purpose, {})
    detail = {"purpose": purpose, "available": sighting is not None, "denied": dict(denied)}
    out = {"plate": plate, "available": sighting is not None,
           "price_cents": pricing.quote().price_cents if sighting else None,
           "lookback_days": settings.effective_lookback_days}
    if with_similar:
        found, more = _similar_plates(db, buyer, plate, purpose)
        detail["similar"] = found
        out |= {"similar": [{"plate": p, "price_cents": pricing.quote().price_cents} for p in found],
                "similar_more": more}
    audit.record(db, action="plate.availability", actor=buyer, target=plate, detail=detail)
    return out


def _similar_plates(db: Session, buyer: User, plate: str, purpose: str) -> tuple[list[str], bool]:
    """The closest plates this buyer could look up, and whether there were more than fit. A suppressed
    plate is left out silently, as if it had never been seen."""
    found = []
    for p in similar.candidates(db, plate):
        if is_suppressed(db, p) or _latest_sellable_sighting(db, buyer, p, purpose, {})[0] is None:
            continue
        if len(found) == similar.MAX_RESULTS:
            return found, True
        found.append(p)
    return found, False


def purchase(db: Session, buyer: User, raw_plate: str, purpose: str, case_reference: str, idempotency_key: str,
             searched_plate: str | None = None) -> Purchase:
    """Deliver the latest sighting of exactly ``raw_plate``. ``searched_plate`` is what the buyer typed when
    they picked this plate from the similar ones; it only goes in the audit log."""
    require_verified_buyer(buyer, purpose)
    plate = normalize_plate(raw_plate)
    picked = {}
    if searched_plate is not None and (typed := normalize_plate(searched_plate)) != plate:
        picked = {"searched_plate": typed}

    prior = db.execute(select(Purchase).where(Purchase.buyer_id == buyer.id,
                                              Purchase.idempotency_key == idempotency_key)).scalar_one_or_none()
    if prior:
        if prior.plate != plate:
            raise ServiceError(409, "idempotency_conflict", "idempotency key reused for a different plate")
        return prior

    today = db.scalar(select(func.count()).select_from(Purchase).where(
        Purchase.buyer_id == buyer.id, Purchase.created_at >= utcnow() - timedelta(days=1)))
    if today >= settings.max_purchases_per_buyer_per_day:
        audit.record(db, action="purchase.denied", actor=buyer, target=plate,
                     detail={"reason": "daily_limit", "purpose": purpose, "case_reference": case_reference})
        raise ServiceError(429, "daily_limit", "daily purchase limit reached")

    if is_suppressed(db, plate):
        # Indistinguishable from "no data" to the buyer; the audit log records the truth.
        audit.record(db, action="purchase.denied", actor=buyer, target=plate,
                     detail={"reason": "suppressed", "purpose": purpose, "case_reference": case_reference})
        raise ServiceError(404, "no_data", "no sellable sightings for this plate")

    sighting, denied = _latest_sellable_sighting(db, buyer, plate, purpose, {"case_reference": case_reference})
    if sighting is None:
        audit.record(db, action="purchase.denied", actor=buyer, target=plate,
                     detail={"reason": "no_sellable_sightings", "denied": dict(denied), "purpose": purpose,
                             "case_reference": case_reference})
        raise ServiceError(404, "no_data", "no sellable sightings for this plate")

    # Don't charge twice for the same sighting: if nothing newer has been reported, say so.
    already = db.execute(select(Purchase.id).join(PurchaseItem).where(
        Purchase.buyer_id == buyer.id, Purchase.status == PurchaseStatus.completed,
        PurchaseItem.sighting_id == sighting.id)).scalar_one_or_none()
    if already:
        audit.record(db, action="purchase.denied", actor=buyer, target=plate,
                     detail={"reason": "no_new_sighting", "prior_purchase_id": already, "purpose": purpose,
                             "case_reference": case_reference})
        raise ServiceError(409, "no_new_sighting",
                           f"no sighting newer than the one in purchase {already}")

    q = pricing.quote()
    try:
        # A free lookup never reaches the payment provider and moves no money in the ledger.
        charge_ref = payments.provider.charge(
            customer_ref=buyer.id, amount_cents=q.price_cents, idempotency_key=idempotency_key,
            description=f"plate lookup {plate}") if q.price_cents else "free"
    except payments.PaymentError as e:
        audit.record(db, action="purchase.payment_failed", actor=buyer, target=plate, detail={"error": str(e)})
        raise ServiceError(402, "payment_failed", str(e))

    p = Purchase(buyer_id=buyer.id, plate=plate, purpose=purpose, case_reference=case_reference,
                 price_cents=q.price_cents, platform_fee_cents=q.platform_fee_cents,
                 contributor_pool_cents=q.contributor_pool_cents, payment_ref=charge_ref,
                 idempotency_key=idempotency_key)
    db.add(p)
    db.flush()
    db.add(PurchaseItem(purchase_id=p.id, sighting_id=sighting.id, contributor_id=sighting.contributor_id))

    # The contributor who reported the sighting that was sold receives the whole pool.
    shares = pricing.split(q.contributor_pool_cents, {sighting.contributor_id: 1})
    txn = new_id()
    available_at = utcnow() + timedelta(days=settings.earnings_hold_days)
    if q.price_cents:
        db.add(LedgerEntry(txn_id=txn, account=f"buyer:{buyer.id}", amount_cents=-q.price_cents, kind="purchase", purchase_id=p.id))
        db.add(LedgerEntry(txn_id=txn, account="platform:revenue", amount_cents=q.platform_fee_cents, kind="purchase", purchase_id=p.id))
    for cid, amt in shares.items():
        if amt:
            db.add(LedgerEntry(txn_id=txn, account=f"contributor:{cid}", amount_cents=amt, kind="earning",
                               purchase_id=p.id, available_at=available_at))

    audit.record(db, action="purchase.completed", actor=buyer, target=plate, detail={
        "purchase_id": p.id, "purpose": purpose, "case_reference": case_reference, "sighting_id": sighting.id,
        "price_cents": q.price_cents, "denied": dict(denied), **picked})
    db.flush()
    return p


def within_retention(s: Sighting, now: datetime | None = None) -> bool:
    days = int(jurisdiction.rules_for(s.jurisdiction)["retention_days"])
    return s.observed_at >= (now or utcnow()) - timedelta(days=days)


def _own_kept_sighting(db: Session, contributor: User, sighting_id: str) -> Sighting:
    s = db.get(Sighting, sighting_id)
    if s is None or s.contributor_id != contributor.id:
        raise ServiceError(404, "not_found", "sighting not found")
    if s.status == SightingStatus.rejected or not within_retention(s):
        raise ServiceError(410, "gone", "sighting is no longer kept")
    return s


def upload_photo(db: Session, contributor: User, sighting_id: str, data: bytes, plate_box=None) -> dict:
    s = _own_kept_sighting(db, contributor, sighting_id)
    try:
        result, faces_blurred = photos.attach(db, s, data, plate_box)
    except photos.PhotoError as e:
        raise ServiceError(e.status, e.code, e.message)
    training.collect(db, s)
    if faces_blurred:
        # The device should have blurred these already: record it so old or modified devices show up.
        audit.record(db, action="sighting.photo_faces_blurred", actor=contributor, target=s.plate,
                     detail={"sighting_id": s.id, "faces": faces_blurred})
    return {"sighting_id": s.id, "result": result, "faces_blurred_by_server": faces_blurred}


def upload_scene(db: Session, contributor: User, sighting_id: str, data: bytes, plate_box=None) -> dict:
    """The full photo of a sighting (app/scenes.py). Same rules as ``upload_photo``."""
    s = _own_kept_sighting(db, contributor, sighting_id)
    try:
        result, faces_blurred = scenes.attach(db, s, data, plate_box)
    except photos.PhotoError as e:
        raise ServiceError(e.status, e.code, e.message)
    if faces_blurred:
        audit.record(db, action="sighting.scene_faces_blurred", actor=contributor, target=s.plate,
                     detail={"sighting_id": s.id, "faces": faces_blurred})
    return {"sighting_id": s.id, "result": result, "faces_blurred_by_server": faces_blurred}


def _delivered_sighting(db: Session, p: Purchase) -> Sighting | None:
    """The purchase's sighting while its photos may be shown."""
    s = db.get(Sighting, p.items[0].sighting_id)
    if s is None or p.status != PurchaseStatus.completed or not within_retention(s):
        return None
    return s


def purchase_photo(db: Session, buyer: User, purchase_id: str) -> bytes:
    """The photo of the purchased sighting, if it is still the plate's latest and still kept."""
    p = db.get(Purchase, purchase_id)
    if p is None or p.buyer_id != buyer.id:
        raise ServiceError(404, "not_found", "purchase not found")
    require_verified_buyer(buyer, p.purpose)  # suspended buyers or withdrawn purposes lose access
    s = _delivered_sighting(db, p)
    data = photos.read(s.image_ref) if s and s.image_ref else None
    if data is None:
        raise ServiceError(404, "no_photo", "no photo is kept for this purchase")
    audit.record(db, action="purchase.photo_viewed", actor=buyer, target=p.plate,
                 detail={"purchase_id": p.id, "sighting_id": s.id, "purpose": p.purpose})
    return data


def is_agency(user: User) -> bool:
    from .taskings import require_agency
    try:
        require_agency(user)
    except ServiceError:
        return False
    return True


def purchase_scene(db: Session, buyer: User, purchase_id: str) -> bytes:
    """The full photo of the looked-up sighting. Police agencies only."""
    from .taskings import require_agency
    p = db.get(Purchase, purchase_id)
    if p is None or p.buyer_id != buyer.id:
        raise ServiceError(404, "not_found", "purchase not found")
    require_verified_buyer(buyer, p.purpose)
    require_agency(buyer)
    s = _delivered_sighting(db, p)
    data = scenes.read(s.id) if s else None
    if data is None:
        raise ServiceError(404, "no_photo", "no full photo is kept for this lookup")
    audit.record(db, action="purchase.scene_viewed", actor=buyer, target=p.plate,
                 detail={"purchase_id": p.id, "sighting_id": s.id, "purpose": p.purpose})
    return data


def list_purchases(db: Session, buyer: User, limit: int = 200) -> list[dict]:
    """The buyer's own purchase history: no locations (open a purchase for those, which is audited)."""
    require_verified_buyer(buyer)
    rows = db.execute(select(Purchase).where(Purchase.buyer_id == buyer.id)
                      .order_by(Purchase.created_at.desc()).limit(min(max(limit, 1), 1000))).scalars()
    return [{"purchase_id": p.id, "plate": p.plate, "purpose": p.purpose, "case_reference": p.case_reference,
             "price_cents": p.price_cents, "status": p.status.value, "created_at": p.created_at} for p in rows]


def purchase_report(db: Session, buyer: User, purchase_id: str) -> dict:
    p = db.get(Purchase, purchase_id)
    if p is None or p.buyer_id != buyer.id:
        raise ServiceError(404, "not_found", "purchase not found")
    item = p.items[0]
    s = db.get(Sighting, item.sighting_id)
    shown = _delivered_sighting(db, p)
    audit.record(db, action="purchase.viewed", actor=buyer, target=p.plate, detail={"purchase_id": p.id})
    return {"purchase_id": p.id, "plate": p.plate, "purpose": p.purpose, "case_reference": p.case_reference,
            "price_cents": p.price_cents, "status": p.status.value, "created_at": p.created_at,
            "purged": s is None,
            "sighting": None if s is None else {"observed_at": s.observed_at, "lat": s.lat, "lon": s.lon,
                                                "jurisdiction": s.jurisdiction, "confidence": s.confidence,
                                                "gps_locked": s.gps_locked, "gps_fix_age_s": s.gps_fix_age_s},
            # Only the plate's newest photo is kept, so a newer sighting can replace this one.
            "photo_url": f"/v1/purchases/{p.id}/photo" if shown and shown.image_ref else None,
            **scenes.link(db, shown if is_agency(buyer) else None, f"/v1/purchases/{p.id}/scene")}


def refund_purchase(db: Session, admin: User, purchase_id: str, reason: str) -> Purchase:
    p = db.get(Purchase, purchase_id)
    if p is None:
        raise ServiceError(404, "not_found", "purchase not found")
    if p.status == PurchaseStatus.refunded:
        return p
    if p.price_cents:
        payments.provider.refund(charge_ref=p.payment_ref, amount_cents=p.price_cents)
    txn = new_id()
    for e in db.execute(select(LedgerEntry).where(LedgerEntry.purchase_id == p.id)).scalars().all():
        db.add(LedgerEntry(txn_id=txn, account=e.account, amount_cents=-e.amount_cents, kind="refund",
                           purchase_id=p.id, available_at=e.available_at))
    p.status = PurchaseStatus.refunded
    audit.record(db, action="purchase.refunded", actor=admin, target=p.plate, detail={"purchase_id": p.id, "reason": reason})
    db.flush()
    return p


# ---------------------------------------------------------------- earnings / payouts

def contributor_balance(db: Session, contributor_id: str) -> dict:
    acct = f"contributor:{contributor_id}"
    now = utcnow()
    total = db.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0)).where(LedgerEntry.account == acct))
    held = db.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0)).where(
        LedgerEntry.account == acct, LedgerEntry.available_at.is_not(None), LedgerEntry.available_at > now))
    return {"total_cents": int(total), "pending_cents": int(held), "available_cents": int(total - held)}


def request_payout(db: Session, contributor: User) -> Payout:
    if not contributor.payout_account_ref:
        raise ServiceError(409, "no_payout_account", "connect a payout account first")
    bal = contributor_balance(db, contributor.id)
    amount = bal["available_cents"]
    if amount < settings.min_payout_cents:
        raise ServiceError(409, "below_minimum", f"available balance {amount} below minimum {settings.min_payout_cents}")
    payout = Payout(contributor_id=contributor.id, amount_cents=amount)
    db.add(payout)
    db.flush()
    ref = payments.provider.transfer(destination_account=contributor.payout_account_ref, amount_cents=amount,
                                     idempotency_key=payout.id)
    payout.provider_ref, payout.status = ref, PayoutStatus.paid
    txn = new_id()
    db.add(LedgerEntry(txn_id=txn, account=f"contributor:{contributor.id}", amount_cents=-amount, kind="payout", payout_id=payout.id))
    db.add(LedgerEntry(txn_id=txn, account="cash:payouts", amount_cents=amount, kind="payout", payout_id=payout.id))
    audit.record(db, action="payout.paid", actor=contributor, target=payout.id, detail={"amount_cents": amount})
    db.flush()
    return payout


def contributor_earnings(db: Session, contributor_id: str, limit: int = 100) -> list[dict]:
    """What a contributor sees: amounts and dates only, never who bought or why."""
    rows = db.execute(select(LedgerEntry).where(LedgerEntry.account == f"contributor:{contributor_id}")
                      .order_by(LedgerEntry.id.desc()).limit(limit)).scalars()
    # Tasking bonuses are shown as plain earnings so contributors can't tell a plate was on a hotlist.
    return [{"amount_cents": r.amount_cents, "kind": "earning" if r.kind == "tasking_bonus" else r.kind,
             "created_at": r.created_at,
             "available_at": r.available_at} for r in rows]


# ---------------------------------------------------------------- retention

def purge_expired(db: Session, actor: User | None = None, now: datetime | None = None) -> dict:
    """Delete sightings past their jurisdiction's retention period. Ledger & audit rows are kept."""
    now = now or utcnow()
    training.collect_missing(db)  # the images outlive the sightings; nothing else does
    counts: dict[str, int] = {}
    codes = [c for (c,) in db.execute(select(Sighting.jurisdiction).distinct())]
    photo_files = []
    for code in codes:
        days = int(jurisdiction.rules_for(code)["retention_days"])
        cutoff = now - timedelta(days=days)
        expired = (Sighting.jurisdiction == code, Sighting.observed_at < cutoff)
        photo_files += [r for (r,) in db.execute(select(Sighting.image_ref).where(*expired, Sighting.image_ref.is_not(None)))]
        res = db.execute(delete(Sighting).where(*expired))
        if res.rowcount:
            counts[code] = res.rowcount
    # Photos go with their sightings (files are removed even if this transaction later fails;
    # the photo is then simply gone early, never kept late).
    for ref in photo_files:
        photos.delete_file(ref)
    db.flush()
    orphans = photos.sweep_orphans(db)
    scenes_deleted = scenes.purge(db)
    training.unlink_purged(db)
    tuning.fold_purged(db)
    training.sweep_orphans(db)
    frames.tidy(db)
    audit.record(db, action="retention.purge", actor=actor,
                 detail={"deleted_by_jurisdiction": counts, "photos_deleted": len(photo_files) + orphans,
                         "scenes_deleted": scenes_deleted})
    db.flush()
    return counts


def ledger_is_balanced(db: Session) -> bool:
    bad = db.execute(select(LedgerEntry.txn_id).group_by(LedgerEntry.txn_id)
                     .having(func.sum(LedgerEntry.amount_cents) != 0)).first()
    return bad is None
