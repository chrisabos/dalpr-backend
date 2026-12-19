"""Made-up demo data for STAGING, so the agency portal (and the driver portal and console) has something
to show. Run inside the staging API container:

  python -m app.cli seed-demo YOUR@EMAIL

It makes one verified demo agency (Grovetown Police Department, GA), three officers, six drivers with
paired cameras and 30 days of miles/hours, about two weeks of plate reads around Grovetown, Evans,
Martinez and Augusta, a hotlist with alerts and plate photos, and a page of past lookups. YOUR@EMAIL
becomes the agency's administrator: an existing sign-in gets the agency portal added, otherwise the
command prints an invite link to set a password.

Everything it makes uses @demo.dalpr.invalid emails (except yours), random plates and the FakeProvider
payment refs, and it refuses to run twice. It refuses to run against production: it needs
DALPR_STAGING=1 (set only in deploy/docker-compose.staging.yml) or a non-production APP_ENV.

Audit log rows are written with the real time the seed ran (the log is hash-chained and append-only),
so the agency's audit tab shows the seeded lookups and hotlist entries as done "today"; the lookups,
hotlist entries and reads themselves carry spread-out past dates.
"""
from __future__ import annotations

import os
import random
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import accounts, audit, geo, pricing
from .auth import hash_key, new_api_key
from .config import settings
from .db import utcnow
from .models import (
    Account, AlertStatus, BuyerProfile, BuyerStatus, Device, DeviceMetricDay, DriverHome, LedgerEntry,
    PortalRole, Purchase, PurchaseItem, PurchaseStatus, Role, Sighting, SightingStatus, Tasking, TaskingAlert,
    TaskingStatus, User, new_id,
)

DEMO_DOMAIN = "demo.dalpr.invalid"
AGENCY_EMAIL = f"grovetown-pd@{DEMO_DOMAIN}"
AGENCY_NAME = "Grovetown Police Department (demo)"

# Places drivers pass, with how far (km) reads spread around each. All in Columbia/Richmond County, GA.
HOTSPOTS = [
    ("Grovetown, Robinson Ave", 33.4504, -82.1982, 1.5),
    ("Grovetown, Lewiston Rd", 33.4742, -82.1735, 1.2),
    ("Evans Towne Center", 33.5338, -82.1307, 1.8),
    ("Evans, Washington Rd", 33.5530, -82.1180, 1.5),
    ("Martinez, Washington Rd", 33.5174, -82.0757, 1.5),
    ("Augusta Mall / Wrightsboro Rd", 33.4680, -82.0780, 1.5),
    ("Fort Eisenhower Gate 1", 33.4180, -82.1390, 1.2),
    ("Harlem", 33.4146, -82.3121, 1.2),
    ("Appling", 33.5460, -82.3160, 1.5),
    ("I-20 at Exit 190", 33.4960, -82.1350, 1.0),
]

DRIVERS = [
    ("Jordan Ellis", ["Jordan's Civic"]),
    ("Taylor Brooks", ["Work truck"]),
    ("Morgan Price", ["Camry dash cam", "Second car"]),
    ("Casey Nguyen", ["Rideshare camera"]),
    ("Riley Carter", ["Daily driver"]),
    ("Avery Johnson", ["Outback"]),
]

OFFICERS = [("Sgt. Dana Reyes", "dreyes"), ("Ofc. Marcus Hill", "mhill"), ("Ofc. Priya Patel", "ppatel")]

# (reason, source, case, days ago created, duration days, status, alerts)
HOTLIST = [
    ("stolen_vehicle", "ncic", "GPD-26-04417", 3, 30, "active", 2),
    ("stolen_vehicle", "agency_entry", "GPD-26-04452", 1, 14, "active", 1),
    ("stolen_plate", "state_hotlist", "GPD-26-04388", 6, 30, "active", 3),
    ("felony_warrant", "agency_entry", "GPD-26-04301", 9, 30, "active", 1),
    ("missing_person", "agency_entry", "GPD-26-04460", 0, 14, "active", 0),
    ("silver_alert", "state_hotlist", "GA-SA-26-118", 2, 7, "active", 1),
    ("wanted_suspect", "agency_entry", "GPD-26-04399", 5, 14, "active", 0),
    ("stolen_vehicle", "ncic", "GPD-26-04102", 12, 30, "active", 0),
    ("stolen_vehicle", "agency_entry", "GPD-26-03977", 26, 14, "expired", 0),
    ("amber_alert", "state_hotlist", "GA-AA-26-007", 20, 7, "expired", 0),
    ("stolen_plate", "agency_entry", "GPD-26-04210", 8, 30, "cancelled", 1),
]


class DemoError(Exception):
    pass


def allowed() -> bool:
    return os.environ.get("DALPR_STAGING") == "1" or settings.app_env != "production"


def _plate(rng: random.Random, region: str) -> str:
    letters = "ABCDEFGHJKLMNPRSTUVWXYZ"
    if region == "GA":   # current Georgia format: ABC1234
        return "".join(rng.choice(letters) for _ in range(3)) + f"{rng.randrange(10000):04d}"
    if region == "SC":   # 123ABC
        return f"{rng.randrange(1000):03d}" + "".join(rng.choice(letters) for _ in range(3))
    return "".join(rng.choice(letters) for _ in range(3)) + "-" + "".join(rng.choice(letters + "0123456789") for _ in range(4))


def _point(rng: random.Random) -> tuple[float, float]:
    """A spot near one of the hotspots that the boundary data puts in Georgia."""
    for _ in range(50):
        _, lat, lon, km = rng.choice(HOTSPOTS)
        dlat = rng.gauss(0, km / 111.0 / 1.5)
        dlon = rng.gauss(0, km / 93.0 / 1.5)
        la, lo = round(lat + dlat, 6), round(lon + dlon, 6)
        if geo.state_for(la, lo) == "GA":
            return la, lo
    return HOTSPOTS[0][1], HOTSPOTS[0][2]


def plate_photo(plate: str, region: str, rng: random.Random) -> bytes:
    """A drawn stand-in for a camera frame: a car's back with the plate in the middle. No faces."""
    import cv2
    import numpy as np

    h, w = 360, 640
    img = np.zeros((h, w, 3), np.uint8)
    for y in range(h):  # road-ish gradient
        img[y, :] = (60 + y // 8, 62 + y // 8, 66 + y // 8)
    body = tuple(int(c) for c in rng.choice([(40, 40, 160), (160, 160, 160), (30, 30, 30), (140, 90, 40), (220, 220, 225)]))
    cv2.rectangle(img, (110, 70), (530, 330), body, -1)
    cv2.rectangle(img, (130, 90), (510, 170), (35, 35, 35), -1)          # rear window
    cv2.rectangle(img, (125, 200), (185, 235), (20, 20, 200), -1)        # tail lights
    cv2.rectangle(img, (455, 200), (515, 235), (20, 20, 200), -1)
    x0, y0, x1, y1 = 220, 225, 420, 300                                    # the plate
    cv2.rectangle(img, (x0, y0), (x1, y1), (245, 245, 245), -1)
    cv2.rectangle(img, (x0, y0), (x1, y1), (20, 20, 20), 2)
    state = {"GA": "GEORGIA", "SC": "SOUTH CAROLINA"}.get(region, region)
    cv2.putText(img, state, (x0 + 8, y0 + 16), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (120, 40, 20), 1, cv2.LINE_AA)
    scale = 1.05 if len(plate) <= 7 else 0.9
    cv2.putText(img, plate, (x0 + 14, y1 - 18), cv2.FONT_HERSHEY_DUPLEX, scale, (15, 15, 15), 2, cv2.LINE_AA)
    cv2.putText(img, "DEMO", (12, 26), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 200, 255), 2, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes()


def seed(db: Session, admin_email: str, seed_value: int = 4417) -> str:
    if not allowed():
        raise DemoError("refusing to seed demo data: this looks like production "
                        "(set DALPR_STAGING=1 only on the staging stack)")
    if db.execute(select(User).where(User.email == AGENCY_EMAIL)).scalar_one_or_none():
        raise DemoError("demo data is already here (the demo agency exists); nothing changed")
    admin_email = admin_email.strip().lower()
    if "@" not in admin_email:
        raise DemoError("give the email that should run the demo agency")

    rng = random.Random(seed_value)
    now = utcnow()
    retention = min(settings.default_retention_days, 21)
    span_days = max(3, min(16, retention - 3))  # reads stay inside retention so the purge job keeps them
    lines = []

    def user(email, role, **kw):
        u = User(email=email, role=role, api_key_hash=hash_key(new_api_key()), **kw)
        db.add(u)
        db.flush()
        return u

    # ---------------------------------------------------------------- agency and its people
    agency = user(AGENCY_EMAIL, Role.buyer, created_at=now - timedelta(days=40))
    db.add(BuyerProfile(user_id=agency.id, organization_name=AGENCY_NAME, organization_type="police_department",
                        license_number="GA036DEMO", jurisdiction="GA",
                        declared_purposes=["law_enforcement"], approved_purposes=["law_enforcement"],
                        status=BuyerStatus.verified, verified_by="demo-seed", verified_at=now - timedelta(days=38),
                        alert_email=f"dispatch@{DEMO_DOMAIN}", notes="Demo agency made by app/demo.py (staging only)."))
    db.flush()
    db.refresh(agency)

    existing = db.execute(select(Account).where(Account.email == admin_email)).scalar_one_or_none()
    if existing is not None:
        if accounts.membership(existing, "agency") is not None:
            raise DemoError(f"{admin_email} already belongs to an agency; use another email")
        accounts.link_portal(db, existing, PortalRole.agency_admin, agency.id)
        lines.append(f"{admin_email} already signs in here: the demo agency portal was added to that sign-in. "
                     f"Sign in at {settings.public_base_url}/signin/ and choose the agency portal.")
    else:
        acct = accounts.create_account(db, email=admin_email, role=PortalRole.agency_admin, user_id=agency.id,
                                       name="Demo agency admin", created_by="demo-seed")
        url = accounts.issue_link(db, acct, "invite")
        lines.append(f"Agency admin {admin_email} created. Open this link once to set a password "
                     f"(then set up an authenticator app, which agency accounts need):\n{url}")
    for name, handle in OFFICERS:
        accounts.create_account(db, email=f"{handle}@{DEMO_DOMAIN}", role=PortalRole.officer, user_id=agency.id,
                                name=name, created_by="demo-seed")

    # ---------------------------------------------------------------- drivers, cameras, metrics
    drivers, devices = [], []
    for i, (name, cams) in enumerate(DRIVERS):
        handle = name.split()[0].lower()
        u = user(f"{handle}@{DEMO_DOMAIN}", Role.contributor, created_at=now - timedelta(days=35 - i * 2))
        db.add(DriverHome(user_id=u.id, state="GA"))
        accounts.create_account(db, email=u.email, role=PortalRole.driver, user_id=u.id, name=name,
                                created_by="demo-seed")
        drivers.append(u)
        for j, cam in enumerate(cams):
            d = Device(contributor_id=u.id, hardware_id=f"demo-pi-{i}{j}", name=cam,
                       api_key_hash=hash_key(new_api_key()), software_version="0.6.1",
                       created_at=u.created_at + timedelta(hours=3 + j * 50),
                       last_seen_at=now - timedelta(minutes=rng.randrange(5, 600)),
                       last_upload_at=now - timedelta(minutes=rng.randrange(5, 900)),
                       last_jurisdiction="GA")
            db.add(d)
            db.flush()
            devices.append(d)
            for back in range(30):
                if rng.random() < 0.2:
                    continue  # days off
                day = (now - timedelta(days=back)).date().isoformat()
                online = rng.randrange(60, 300) * 60
                moving = int(online * rng.uniform(0.6, 0.9))
                miles = moving / 3600 * rng.uniform(22, 38)
                plates = int(moving / 3600 * rng.uniform(140, 320))
                db.add(DeviceMetricDay(device_id=d.id, day=day, meters=round(miles * 1609.344, 1), online_s=online,
                                       moving_s=moving, reading_s=int(moving * rng.uniform(0.85, 0.98)),
                                       plates_confirmed=plates, plates_saved=int(plates * rng.uniform(0.7, 0.9))))
    db.flush()

    # ---------------------------------------------------------------- plate reads
    def region():
        r = rng.random()
        return "GA" if r < 0.86 else "SC" if r < 0.96 else "FL"

    plates = [(_plate(rng, reg), reg) for reg in (region() for _ in range(220))]
    regulars = plates[:60]  # commuters seen again and again
    sightings = []

    def read(plate, reg, at, dev=None, lat=None, lon=None, status=SightingStatus.accepted, flag=None):
        dev = dev or rng.choice(devices)
        if lat is None:
            lat, lon = _point(rng)
        s = Sighting(contributor_id=dev.contributor_id, plate=plate, plate_region=reg, observed_at=at, lat=lat,
                     lon=lon, jurisdiction="GA", confidence=round(rng.uniform(0.81, 0.995), 3), status=status,
                     flag_reason=flag, client_report_id=f"demo-{new_id()[:16]}", created_at=at + timedelta(seconds=rng.randrange(20, 900)))
        db.add(s)
        sightings.append(s)
        return s

    for _ in range(1100):
        plate, reg = rng.choice(regulars) if rng.random() < 0.45 else rng.choice(plates)
        hour = rng.choice([7, 7, 8, 8, 9, 11, 12, 12, 13, 15, 16, 17, 17, 18, 18, 19, 20, 21])
        at = (now - timedelta(days=rng.randrange(0, span_days))).replace(
            hour=hour, minute=rng.randrange(60), second=rng.randrange(60), microsecond=0) + timedelta(hours=5)  # EST -> UTC
        if at > now - timedelta(minutes=10):
            at -= timedelta(days=1)
        read(plate, reg, at)
    for _ in range(6):  # a few the fraud check held back
        plate, reg = rng.choice(plates)
        read(plate, reg, now - timedelta(days=rng.randrange(1, span_days)), status=SightingStatus.flagged,
             flag="implausible travel speed 412 km/h")
    db.flush()

    # ---------------------------------------------------------------- hotlist and alerts
    photo_ok, photo_fail = 0, None
    tasking_plates = [(_plate(rng, "GA"), "GA") for _ in HOTLIST]
    for (reason, source, case, ago, days, status, n_alerts), (plate, reg) in zip(HOTLIST, tasking_plates):
        created = now - timedelta(days=ago, hours=rng.randrange(1, 9))
        t = Tasking(agency_id=agency.id, plate=plate, reason=reason, source=source, case_reference=case,
                    created_at=created, expires_at=created + timedelta(days=days))
        if status == "expired":
            t.status, t.ended_at = TaskingStatus.expired, t.expires_at
        elif status == "cancelled":
            t.status, t.ended_at = TaskingStatus.cancelled, now - timedelta(days=1, hours=3)
        db.add(t)
        db.flush()
        latest = None
        end = t.ended_at or now
        for k in range(n_alerts):
            at = created + (end - created) * (k + 1) / (n_alerts + 1)
            s = read(plate, reg, at.replace(microsecond=0))
            db.flush()
            db.add(TaskingAlert(tasking_id=t.id, sighting_id=s.id, contributor_id=s.contributor_id,
                                status=AlertStatus.delivered, attempts=1, created_at=s.created_at,
                                delivered_at=s.created_at + timedelta(seconds=40)))
            t.match_count += 1
            t.last_alert_at = s.created_at
            latest = s
        if latest is not None and latest.observed_at >= now - timedelta(days=retention):
            try:
                from . import photos
                photos.attach(db, latest, plate_photo(plate, reg, rng))
                photo_ok += 1
            except Exception as e:  # noqa: BLE001  photos are a nice-to-have here
                photo_fail = str(e)
        audit.record(db, action="tasking.created", actor=agency, target=plate,
                     detail={"reason": reason, "source": source, "case_reference": case, "days": days,
                             "tasking_id": t.id, "demo_seed": True, "dated": created.isoformat(timespec="minutes")})
    db.flush()

    # ---------------------------------------------------------------- past lookups (purchases)
    q = pricing.quote()
    accepted = [s for s in sightings if s.status == SightingStatus.accepted]
    rng.shuffle(accepted)
    cases = [f"GPD-26-0{rng.randrange(3800, 4470)}" for _ in range(30)]
    bought = set()
    n_purchases = 0

    def buy(plate, sighting_id, contributor_id, at, case, refunded=False):
        nonlocal n_purchases
        key = f"demo-{new_id()[:20]}"
        p = Purchase(buyer_id=agency.id, plate=plate, purpose="law_enforcement", case_reference=case,
                     price_cents=q.price_cents, platform_fee_cents=q.platform_fee_cents,
                     contributor_pool_cents=q.contributor_pool_cents,
                     payment_ref=f"ch_demo_{new_id()[:16]}", idempotency_key=key, created_at=at,
                     status=PurchaseStatus.refunded if refunded else PurchaseStatus.completed)
        db.add(p)
        db.flush()
        db.add(PurchaseItem(purchase_id=p.id, sighting_id=sighting_id, contributor_id=contributor_id))
        txn, avail = new_id(), at + timedelta(days=settings.earnings_hold_days)
        entries = [(f"buyer:{agency.id}", -q.price_cents, "purchase", None),
                   ("platform:revenue", q.platform_fee_cents, "purchase", None),
                   (f"contributor:{contributor_id}", q.contributor_pool_cents, "earning", avail)]
        for acct, amt, kind, av in entries:
            if amt:
                db.add(LedgerEntry(txn_id=txn, account=acct, amount_cents=amt, kind=kind, purchase_id=p.id,
                                   available_at=av, created_at=at))
        if refunded:
            rtxn = new_id()
            for acct, amt, kind, av in entries:
                if amt:
                    db.add(LedgerEntry(txn_id=rtxn, account=acct, amount_cents=-amt, kind="refund", purchase_id=p.id,
                                       available_at=av, created_at=at + timedelta(hours=20)))
        audit.record(db, action="purchase.refunded" if refunded else "purchase.completed", actor=agency, target=plate,
                     detail={"purchase_id": p.id, "purpose": "law_enforcement", "case_reference": case,
                             "price_cents": q.price_cents, "demo_seed": True, "dated": at.isoformat(timespec="minutes")})
        n_purchases += 1

    for s in accepted:
        if n_purchases >= 18:
            break
        if s.plate in bought:
            continue
        at = s.observed_at + timedelta(hours=rng.uniform(1, 40))
        if at > now - timedelta(minutes=30):
            continue
        bought.add(s.plate)
        buy(s.plate, s.id, s.contributor_id, at.replace(microsecond=0), rng.choice(cases), refunded=(n_purchases in (4, 11)))
    for k in range(9):  # last month's lookups: their reads are past retention and already purged
        at = now - timedelta(days=24 + k * 2, hours=rng.randrange(0, 12))
        plate, _ = rng.choice(plates)
        buy(plate, new_id(), rng.choice(drivers).id, at.replace(microsecond=0), rng.choice(cases))
    db.flush()

    audit.record(db, action="demo.seeded", target=agency.id,
                 detail={"agency": AGENCY_NAME, "admin_email": admin_email, "drivers": len(drivers),
                         "devices": len(devices), "sightings": len(sightings), "taskings": len(HOTLIST),
                         "purchases": n_purchases, "photos": photo_ok})
    lines.append(f"Made {AGENCY_NAME} (verified, GA) with {len(OFFICERS)} officers, {len(drivers)} drivers, "
                 f"{len(devices)} cameras, {len(sightings)} plate reads over {span_days} days, "
                 f"{len(HOTLIST)} hotlist entries ({photo_ok} with photos) and {n_purchases} lookups.")
    if photo_fail:
        lines.append(f"Some plate photos were skipped: {photo_fail}")
    lines.append(f"Plates on the hotlist: {', '.join(p for p, _ in tasking_plates)}. "
                 f"Plates seen recently and not looked up yet (try a lookup): "
                 f"{', '.join([p for p, _ in regulars if p not in bought][:5])}.")
    return "\n".join(lines)


def seed_driver(db: Session, email: str, seed_value: int = 1982) -> str:
    """Adds a filled-in driver portal to EMAIL's sign-in: a demo driver record with two cameras, 30 days of
    miles and hours, plate reads, earnings from the demo agency's lookups (some still held, some paid out
    already) and one past payout. Needs seed-demo first (the earnings come from the demo agency)."""
    if not allowed():
        raise DemoError("refusing to seed demo data: this looks like production "
                        "(set DALPR_STAGING=1 only on the staging stack)")
    email = email.strip().lower()
    acct = db.execute(select(Account).where(Account.email == email)).scalar_one_or_none()
    if acct is None:
        raise DemoError(f"no sign-in for {email} here; sign up or run seed-demo with it first")
    if accounts.membership(acct, "driver") is not None:
        raise DemoError(f"{email} already opens a driver portal; nothing changed")
    agency = db.execute(select(User).where(User.email == AGENCY_EMAIL)).scalar_one_or_none()
    if agency is None:
        raise DemoError("run seed-demo first (the demo driver's earnings come from the demo agency)")

    rng = random.Random(seed_value)
    now = utcnow()
    span_days = max(3, min(16, min(settings.default_retention_days, 21) - 3))
    u = User(email=f"driver+{acct.id}@{DEMO_DOMAIN}", role=Role.contributor, api_key_hash=hash_key(new_api_key()),
             payout_account_ref="acct_demo_payouts", created_at=now - timedelta(days=45))
    db.add(u)
    db.flush()
    db.add(DriverHome(user_id=u.id, state="GA"))

    devices = []
    for j, cam in enumerate(["My car", "Truck"]):
        d = Device(contributor_id=u.id, hardware_id=f"demo-me-{acct.id[:8]}-{j}", name=cam,
                   api_key_hash=hash_key(new_api_key()), software_version="0.6.1",
                   created_at=u.created_at + timedelta(days=1 + j * 12),
                   last_seen_at=now - timedelta(minutes=rng.randrange(3, 30) if j == 0 else rng.randrange(600, 2000)),
                   last_upload_at=now - timedelta(minutes=rng.randrange(5, 60)), last_jurisdiction="GA")
        db.add(d)
        db.flush()
        devices.append(d)
        for back in range(30):
            if rng.random() < (0.15 if j == 0 else 0.55):
                continue
            online = rng.randrange(60, 300) * 60
            moving = int(online * rng.uniform(0.6, 0.9))
            plates = int(moving / 3600 * rng.uniform(140, 320))
            db.add(DeviceMetricDay(device_id=d.id, day=(now - timedelta(days=back)).date().isoformat(),
                                   meters=round(moving / 3600 * rng.uniform(22, 38) * 1609.344, 1), online_s=online,
                                   moving_s=moving, reading_s=int(moving * rng.uniform(0.85, 0.98)),
                                   plates_confirmed=plates, plates_saved=int(plates * rng.uniform(0.7, 0.9))))

    sightings = []
    for _ in range(240):
        at = (now - timedelta(days=rng.randrange(0, span_days))).replace(
            hour=rng.choice([7, 8, 12, 13, 16, 17, 18, 19]), minute=rng.randrange(60), second=0, microsecond=0
        ) + timedelta(hours=5)
        if at > now - timedelta(minutes=10):
            at -= timedelta(days=1)
        lat, lon = _point(rng)
        s = Sighting(contributor_id=u.id, plate=_plate(rng, "GA"), plate_region="GA", observed_at=at, lat=lat, lon=lon,
                     jurisdiction="GA", confidence=round(rng.uniform(0.81, 0.995), 3),
                     client_report_id=f"demo-{new_id()[:16]}", created_at=at + timedelta(seconds=rng.randrange(20, 900)))
        db.add(s)
        sightings.append(s)
    db.flush()

    # The demo agency bought some of these reads: the driver's share is an earning, held for the hold period.
    # Six more from last month (their reads already purged) were released and paid out.
    from .models import Payout, PayoutStatus
    q = pricing.quote()

    def buy(plate, sighting_id, at):
        p = Purchase(buyer_id=agency.id, plate=plate, purpose="law_enforcement",
                     case_reference=f"GPD-26-0{rng.randrange(3800, 4470)}", price_cents=q.price_cents,
                     platform_fee_cents=q.platform_fee_cents, contributor_pool_cents=q.contributor_pool_cents,
                     payment_ref=f"ch_demo_{new_id()[:16]}", idempotency_key=f"demo-{new_id()[:20]}", created_at=at)
        db.add(p)
        db.flush()
        db.add(PurchaseItem(purchase_id=p.id, sighting_id=sighting_id, contributor_id=u.id))
        txn = new_id()
        db.add(LedgerEntry(txn_id=txn, account=f"buyer:{agency.id}", amount_cents=-q.price_cents, kind="purchase",
                           purchase_id=p.id, created_at=at))
        db.add(LedgerEntry(txn_id=txn, account="platform:revenue", amount_cents=q.platform_fee_cents, kind="purchase",
                           purchase_id=p.id, created_at=at))
        db.add(LedgerEntry(txn_id=txn, account=f"contributor:{u.id}", amount_cents=q.contributor_pool_cents,
                           kind="earning", purchase_id=p.id, created_at=at,
                           available_at=at + timedelta(days=settings.earnings_hold_days)))
        audit.record(db, action="purchase.completed", actor=agency, target=plate,
                     detail={"purchase_id": p.id, "purpose": "law_enforcement", "case_reference": p.case_reference,
                             "price_cents": q.price_cents, "demo_seed": True, "dated": at.isoformat(timespec="minutes")})

    for s in rng.sample(sightings, 14):
        buy(s.plate, s.id, min(s.observed_at + timedelta(hours=rng.uniform(1, 30)),
                               now - timedelta(minutes=30)).replace(microsecond=0))
    earned = q.contributor_pool_cents * 14
    old = [(now - timedelta(days=40 - k * 3)).replace(microsecond=0) for k in range(6)]
    for at in old:
        buy(_plate(rng, "GA"), new_id(), at)
    paid = q.contributor_pool_cents * len(old)
    payout_at = now - timedelta(days=12)
    payout = Payout(contributor_id=u.id, amount_cents=paid, status=PayoutStatus.paid,
                    provider_ref=f"tr_demo_{new_id()[:16]}", created_at=payout_at)
    db.add(payout)
    db.flush()
    txn = new_id()
    db.add(LedgerEntry(txn_id=txn, account=f"contributor:{u.id}", amount_cents=-paid, kind="payout",
                       payout_id=payout.id, created_at=payout_at))
    db.add(LedgerEntry(txn_id=txn, account="cash:payouts", amount_cents=paid, kind="payout",
                       payout_id=payout.id, created_at=payout_at))

    accounts.link_portal(db, acct, PortalRole.driver, u.id)
    audit.record(db, action="demo.seeded_driver", target=u.id,
                 detail={"account": acct.id, "devices": len(devices), "sightings": len(sightings),
                         "earned_cents": earned, "paid_cents": paid})
    return (f"Driver portal added to {email}: 2 cameras, 30 days of miles and hours, {len(sightings)} plate reads, "
            f"14 lookups of your reads (${earned / 100:.2f}, some still held) and one past payout "
            f"(${paid / 100:.2f}). Reload the portal page and choose the driver portal.")
