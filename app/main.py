from __future__ import annotations

import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from . import audit, checks, demo_page, frames, marks, photos, scenes, services, taskings, training, tuning
from .auth import get_db, get_session_factory, hash_key, new_api_key, require_role
from .config import settings
from .db import init_db, utcnow
from .models import (
    AuditLog, BuyerProfile, BuyerStatus, LedgerEntry, Purchase, Role, Sighting, SightingStatus, SuppressedPlate,
    TrainingFrame, TrainingImage, User,
)
from .schemas import (
    MarkFrameIn, TrainingLabelIn,
    AlertSettingsIn, TaskingIn,
    BuyerSignup, ContributorSignup, PayoutAccountIn, PurchaseIn, PurchaseOut, RefundIn, ReviewSightingIn,
    SightingBatch, SightingResult, SignupResponse, SuppressIn, VerifyBuyerIn,
)

@asynccontextmanager
async def lifespan(_: FastAPI):
    from .config import settings
    from . import jobs

    settings.check_production()
    init_db()
    stop = jobs.start() if settings.run_jobs_in_process else None
    yield
    if stop:
        stop.set()


app = FastAPI(title="Crowdsourced ALPR backend", version="0.1.0", lifespan=lifespan)
from .portal_api import agency_admin, router as portal_router  # noqa: E402

app.include_router(portal_router)
contributor = require_role(Role.contributor)
buyer = require_role(Role.buyer)
admin = require_role(Role.admin)


@app.exception_handler(services.ServiceError)
def _service_error(_: Request, e: services.ServiceError):
    return JSONResponse(status_code=e.status, content={"error": e.code, "message": e.message})


# ---------------------------------------------------------------- police portal (static pages)

_PORTAL_DIR = Path(__file__).parent / "portal"
# The portal holds an API key in the browser, so it runs only its own script: no inline code,
# no third-party assets, and no framing (clickjacking).
_PORTAL_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; "
                               "font-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'",
    "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-cache",
}


# The public home page and the shared sign-in page (app/site/) get the same strict headers.
_SITE_DIR = Path(__file__).parent / "site"
_SITE_PATHS = ("/", "/index.html", "/site.css", "/signin", "/signin/", "/signin/index.html", "/signin/signin.js",
               "/drive", "/drive/", "/drive/drive.js")


@app.middleware("http")
async def _portal_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path == "/portal" or path.startswith("/portal/") or path in _SITE_PATHS:
        response.headers.update(_PORTAL_HEADERS)
    return response


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(_SITE_DIR / "index.html", media_type="text/html")


@app.get("/site.css", include_in_schema=False)
def site_css():
    return FileResponse(_SITE_DIR / "site.css", media_type="text/css")


# The brand typeface (self-hosted, so no visitor's address goes to a font service) and the tab icon.
# Named one by one, so nothing else in the folder is served.
_BRAND_FILES = {"hanken-grotesk.woff2": "font/woff2", "favicon.svg": "image/svg+xml", "theme.js": "text/javascript"}


@app.get("/brand/{name}", include_in_schema=False)
def brand_file(name: str):
    if name not in _BRAND_FILES:
        raise HTTPException(404)
    return FileResponse(_SITE_DIR / "brand" / name, media_type=_BRAND_FILES[name], headers={
        # Scripts are checked for changes on every load, like the pages that use them.
        "Cache-Control": "no-cache" if name.endswith(".js") else "public, max-age=604800", "X-Content-Type-Options": "nosniff"})


@app.get("/signin", include_in_schema=False)
def signin_root():
    return RedirectResponse("/signin/", status_code=308)


@app.get("/signin/", include_in_schema=False)
def signin_page():
    return FileResponse(_SITE_DIR / "signin" / "index.html", media_type="text/html")


@app.get("/signin/signin.js", include_in_schema=False)
def signin_js():
    return FileResponse(_SITE_DIR / "signin" / "signin.js", media_type="text/javascript")


@app.get("/drive", include_in_schema=False)
def drive_root():
    return RedirectResponse("/drive/", status_code=308)


@app.get("/drive/", include_in_schema=False)
def drive_page():
    return FileResponse(_SITE_DIR / "drive" / "index.html", media_type="text/html")


@app.get("/drive/drive.js", include_in_schema=False)
def drive_js():
    return FileResponse(_SITE_DIR / "drive" / "drive.js", media_type="text/javascript")


@app.get("/portal", include_in_schema=False)
def portal_root():
    return RedirectResponse("/portal/", status_code=308)


app.mount("/portal", StaticFiles(directory=_PORTAL_DIR, html=True), name="portal")


# Sales demo of the agency portal with made-up data (app/demo_page.py). No sign-in, and no way to reach real data.
_DEMO_HEADERS = {**_PORTAL_HEADERS, "X-Robots-Tag": "noindex, nofollow", "Content-Security-Policy":
                 _PORTAL_HEADERS["Content-Security-Policy"].replace("connect-src 'self'", "connect-src 'none'")}
_DEMO_FILES = {"demo.js": "text/javascript", "demo.css": "text/css"}


@app.get("/demo", include_in_schema=False)
def demo_root():
    return RedirectResponse("/demo/", status_code=308)


@app.get("/demo/", include_in_schema=False)
def demo():
    return HTMLResponse(demo_page.page(), headers=_DEMO_HEADERS)


@app.get("/demo/{name}", include_in_schema=False)
def demo_file(name: str):
    if name not in _DEMO_FILES:
        raise HTTPException(404)
    return FileResponse(demo_page.DEMO_DIR / name, media_type=_DEMO_FILES[name], headers=_DEMO_HEADERS)


@app.get("/health")
def health():
    # "staging" lets deploy/redeploy.sh confirm that the production URL really reaches production.
    return {"ok": True, "staging": os.environ.get("DALPR_STAGING") == "1"}


# ---------------------------------------------------------------- signup

def _create_user(db: Session, email: str, role: Role, **kw) -> tuple[User, str]:
    key = new_api_key()
    user = User(email=email.lower(), role=role, api_key_hash=hash_key(key), **kw)
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "email already registered")
    return user, key


@app.post("/v1/contributors", response_model=SignupResponse, status_code=201)
def signup_contributor(body: ContributorSignup, db: Session = Depends(get_db)):
    if not settings.driver_signup_open:
        raise HTTPException(403, "apply to drive at /drive/ first; approved drivers pair cameras in the driver portal")
    user, key = _create_user(db, body.email, Role.contributor, device_id=body.device_id)
    audit.record(db, action="contributor.signup", actor=user, target=user.id)
    return SignupResponse(user_id=user.id, api_key=key, status="active")


@app.post("/v1/buyers", response_model=SignupResponse, status_code=201)
def signup_buyer(body: BuyerSignup, db: Session = Depends(get_db)):
    user, key = _create_user(db, body.email, Role.buyer)
    db.add(BuyerProfile(user_id=user.id, organization_name=body.organization_name,
                        organization_type=body.organization_type, license_number=body.license_number,
                        jurisdiction=body.jurisdiction.upper(), declared_purposes=body.declared_purposes))
    audit.record(db, action="buyer.signup", actor=user, target=user.id,
                 detail={"organization": body.organization_name, "declared_purposes": body.declared_purposes})
    return SignupResponse(user_id=user.id, api_key=key, status=BuyerStatus.pending.value)


# ---------------------------------------------------------------- contributors

@app.post("/v1/sightings", response_model=list[SightingResult])
def submit_sightings(body: SightingBatch, background: BackgroundTasks, user=Depends(contributor),
                     db: Session = Depends(get_db), session_factory=Depends(get_session_factory)):
    out, alerted, kept = [], False, []
    for i, s in enumerate(body.sightings):
        result, row, reason = services.ingest_sighting(db, user, s.model_dump())
        if result in ("accepted",) and row is not None:
            kept.append(row)
            alerted |= bool(taskings.match_sighting(db, row))
        # The response never reveals whether a sighting matched a police tasking.
        out.append(SightingResult(index=i, result=result, sighting_id=row.id if row else None, reason=reason))
    _note_upload(getattr(user, "device", None), kept)
    if alerted:
        db.commit()  # alerts must be committed before the background delivery job reads them
        background.add_task(_deliver_alerts, session_factory)
    return out


async def _photo_body(request: Request, max_bytes: int, types=("image/jpeg",)) -> bytes:
    if request.headers.get("content-type", "").split(";")[0].strip() not in types:
        raise HTTPException(415, f"send the photo as {' or '.join(types)}")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > max_bytes:
            raise HTTPException(413, f"photo larger than {max_bytes} bytes")
    return bytes(body)


@app.put("/v1/sightings/{sighting_id}/photo")
async def upload_photo(sighting_id: str, request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """Raw PNG or JPEG body (Content-Type: image/png or image/jpeg); stored lossless. One photo per plate: only the newest is kept.
    Optional X-Plate-Box: where the plate is (photos.parse_plate_box), so the face check keeps it sharp."""
    from .config import settings
    body = await _photo_body(request, settings.photo_max_bytes, ("image/png", "image/jpeg"))
    return await run_in_threadpool(services.upload_photo, db, user, sighting_id, body,
                                   photos.parse_plate_box(request.headers.get("x-plate-box")))


@app.put("/v1/sightings/{sighting_id}/scene")
async def upload_scene(sighting_id: str, request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """The full photo of a sighting (app/scenes.py), with every other plate already blurred by the camera.
    Raw JPEG body; same header as the plate photo."""
    from .config import settings
    try:
        scenes.check_space()  # before taking the body
    except photos.PhotoError as e:
        raise services.ServiceError(e.status, e.code, e.message)
    body = await _photo_body(request, settings.scene_max_bytes)
    return await run_in_threadpool(services.upload_scene, db, user, sighting_id, body,
                                   photos.parse_plate_box(request.headers.get("x-plate-box")))


@app.post("/v1/training/frames")
async def upload_training_frame(request: Request, user=Depends(contributor), db: Session = Depends(get_db)):
    """A whole camera frame for training only (app/frames.py), as a raw JPEG body. Never a plate read.
    X-Upload-Key: a random UUID, the same on a retry. X-Captured-In: the state, for its rules; not stored.
    X-Frame-Info: JSON, all optional: drive, light, gain, shutter_us, focus_m, finds (see TrainingFrame)."""
    from .config import settings
    if request.headers.get("content-type", "").split(";")[0].strip() != "image/jpeg":
        raise HTTPException(415, "send the photo as image/jpeg")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > settings.training_frame_max_bytes:
            raise HTTPException(413, f"photo larger than {settings.training_frame_max_bytes} bytes")
    try:
        return await run_in_threadpool(frames.store, db, getattr(user, "device", None),
                                       request.headers.get("x-upload-key", ""),
                                       request.headers.get("x-captured-in", "").upper(), bytes(body),
                                       request.headers.get("x-frame-info", ""))
    except photos.PhotoError as e:
        raise HTTPException(e.status, e.message)


def _note_upload(device, kept) -> None:
    """Device health for the driver portal: when it last uploaded, how much today, which state."""
    if device is None:
        return
    now = utcnow()
    device.last_upload_at = now
    today = now.date().isoformat()
    if device.uploads_24h_day != today:
        device.uploads_24h_day, device.uploads_24h = today, 0
    device.uploads_24h = (device.uploads_24h or 0) + len(kept)
    if kept:
        device.last_jurisdiction = kept[-1].jurisdiction


def _picture(data: bytes) -> Response:
    # private + no-store: buyers' browsers and proxies must not keep a copy past retention.
    return Response(data, media_type=photos.media_type(data), headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
        "Content-Disposition": "inline", "Content-Security-Policy": "default-src 'none'"})


def _deliver_alerts(session_factory):
    with session_factory() as db:
        taskings.deliver_pending(db)
        db.commit()


@app.get("/v1/me/balance")
def my_balance(user=Depends(contributor), db: Session = Depends(get_db)):
    return services.contributor_balance(db, user.id)


@app.get("/v1/me/earnings")
def my_earnings(user=Depends(contributor), db: Session = Depends(get_db)):
    return services.contributor_earnings(db, user.id)


@app.put("/v1/me/payout-account")
def set_payout_account(body: PayoutAccountIn, user=Depends(contributor), db: Session = Depends(get_db)):
    u = db.get(User, user.id)
    u.payout_account_ref = body.payout_account_ref
    audit.record(db, action="contributor.payout_account_set", actor=u, target=u.id)
    return {"ok": True}


@app.post("/v1/me/payouts", status_code=201)
def payout(user=Depends(contributor), db: Session = Depends(get_db)):
    p = services.request_payout(db, db.get(User, user.id))
    return {"payout_id": p.id, "amount_cents": p.amount_cents, "status": p.status.value}


# ---------------------------------------------------------------- buyers

@app.get("/v1/plates/{plate}/availability")
def availability(plate: str, purpose: str, similar: bool = False, user=Depends(buyer), db: Session = Depends(get_db)):
    if similar:
        taskings.require_agency(user)  # it names plates the buyer didn't type, so police only
    return services.check_availability(db, user, plate, purpose, with_similar=similar)


@app.post("/v1/purchases", response_model=PurchaseOut, status_code=201)
def create_purchase(body: PurchaseIn, user=Depends(buyer), db: Session = Depends(get_db)):
    try:
        p = services.purchase(db, user, body.plate, body.purpose, body.case_reference, body.idempotency_key,
                              body.searched_plate)
    except services.ServiceError:
        db.commit()  # keep the audit record of the denial
        raise
    return PurchaseOut(purchase_id=p.id, plate=p.plate, price_cents=p.price_cents, status=p.status.value)


@app.get("/v1/purchases")
def list_purchases(limit: int = 200, user=Depends(buyer), db: Session = Depends(get_db)):
    return services.list_purchases(db, user, limit)


@app.get("/v1/purchases/{purchase_id}/photo")
def get_purchase_photo(purchase_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    data = services.purchase_photo(db, user, purchase_id)
    db.commit()  # the view is audited before the photo leaves
    return _picture(data)


@app.get("/v1/purchases/{purchase_id}/scene")
def get_purchase_scene(purchase_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    data = services.purchase_scene(db, user, purchase_id)
    db.commit()
    return _picture(data)


@app.get("/v1/purchases/{purchase_id}")
def get_purchase(purchase_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    return services.purchase_report(db, user, purchase_id)


# ---------------------------------------------------------------- police taskings (agencies)

@app.get("/v1/agency/me")
def agency_me(user=Depends(buyer)):
    return taskings.agency_profile(user)


@app.put("/v1/agency/alert-settings")
def alert_settings(body: AlertSettingsIn, user=Depends(agency_admin), db: Session = Depends(get_db)):
    return taskings.set_alert_settings(db, user, body.webhook_url, body.alert_email, body.rotate_secret)


@app.post("/v1/taskings", status_code=201)
def create_tasking(body: TaskingIn, user=Depends(buyer), db: Session = Depends(get_db)):
    try:
        t = taskings.create_tasking(db, user, body.plate, body.reason, body.source, body.case_reference, body.days)
    except services.ServiceError:
        db.commit()  # keep the audit record of the denial
        raise
    return taskings.tasking_view(db, t, include_latest=False)


@app.get("/v1/taskings")
def list_taskings(active_only: bool = True, user=Depends(buyer), db: Session = Depends(get_db)):
    return taskings.list_taskings(db, user, active_only)


@app.get("/v1/taskings/{tasking_id}")
def get_tasking(tasking_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    return taskings.get_tasking(db, user, tasking_id)


@app.get("/v1/taskings/{tasking_id}/photo")
def get_tasking_photo(tasking_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    data = taskings.tasking_photo(db, user, tasking_id)
    db.commit()
    return _picture(data)


@app.get("/v1/taskings/{tasking_id}/scene")
def get_tasking_scene(tasking_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    data = taskings.tasking_photo(db, user, tasking_id, scene=True)
    db.commit()
    return _picture(data)


@app.delete("/v1/taskings/{tasking_id}")
def cancel_tasking(tasking_id: str, user=Depends(buyer), db: Session = Depends(get_db)):
    t = taskings.cancel_tasking(db, user, tasking_id)
    return {"tasking_id": t.id, "status": t.status.value}


# ---------------------------------------------------------------- admin

@app.post("/v1/admin/alerts/deliver")
def deliver_alerts(_=Depends(admin), db: Session = Depends(get_db)):
    return taskings.deliver_pending(db)


@app.post("/v1/admin/taskings/expire")
def expire_taskings(_=Depends(admin), db: Session = Depends(get_db)):
    return {"expired": taskings.expire_due(db)}


@app.get("/v1/admin/buyers")
def list_buyers(status: BuyerStatus | None = None, _=Depends(admin), db: Session = Depends(get_db)):
    q = select(BuyerProfile)
    if status:
        q = q.where(BuyerProfile.status == status)
    return [{"user_id": b.user_id, "email": b.user.email, "created_at": b.user.created_at,
             "verified_at": b.verified_at, "notes": b.notes, "organization_name": b.organization_name, "organization_type": b.organization_type,
             "license_number": b.license_number, "jurisdiction": b.jurisdiction, "status": b.status.value,
             "declared_purposes": b.declared_purposes, "approved_purposes": b.approved_purposes}
            for b in db.execute(q).scalars()]


@app.post("/v1/admin/buyers/{user_id}/verify")
def verify_buyer(user_id: str, body: VerifyBuyerIn, actor=Depends(admin), db: Session = Depends(get_db)):
    bp = db.get(BuyerProfile, user_id)
    if bp is None:
        raise HTTPException(404, "buyer not found")
    if body.approve:
        purposes = body.approved_purposes or bp.declared_purposes
        extra = set(purposes) - set(bp.declared_purposes)
        if extra:
            raise HTTPException(422, f"cannot approve undeclared purposes: {sorted(extra)}")
        bp.status, bp.approved_purposes = BuyerStatus.verified, purposes
    else:
        bp.status, bp.approved_purposes = BuyerStatus.rejected, []
    bp.verified_by, bp.verified_at, bp.notes = actor.id, utcnow(), body.notes
    audit.record(db, action="buyer.verified" if body.approve else "buyer.rejected", actor=actor, target=user_id,
                 detail={"approved_purposes": bp.approved_purposes, "notes": body.notes})
    return {"status": bp.status.value, "approved_purposes": bp.approved_purposes}


@app.post("/v1/admin/buyers/{user_id}/suspend")
def suspend_buyer(user_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    bp = db.get(BuyerProfile, user_id)
    if bp is None:
        raise HTTPException(404, "buyer not found")
    bp.status = BuyerStatus.suspended
    audit.record(db, action="buyer.suspended", actor=actor, target=user_id)
    return {"status": bp.status.value}


@app.post("/v1/admin/suppressions", status_code=201)
def suppress(body: SuppressIn, actor=Depends(admin), db: Session = Depends(get_db)):
    plate = services.normalize_plate(body.plate)
    db.merge(SuppressedPlate(plate=plate, reason=body.reason))
    removed = training.forget_plate(db, plate)
    audit.record(db, action="plate.suppressed", actor=actor, target=plate,
                 detail={"reason": body.reason, "training_images_deleted": removed})
    return {"plate": plate}


@app.get("/v1/admin/sightings/flagged")
def flagged(_=Depends(admin), db: Session = Depends(get_db)):
    rows = db.execute(select(Sighting).where(Sighting.status == SightingStatus.flagged).limit(200)).scalars()
    return [{"id": s.id, "contributor_id": s.contributor_id, "plate": s.plate, "observed_at": s.observed_at,
             "reason": s.flag_reason, "photo_url": f"/v1/admin/sightings/{s.id}/photo" if s.image_ref else None}
            for s in rows]


@app.get("/v1/admin/sightings/{sighting_id}/photo")
def admin_photo(sighting_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    s = db.get(Sighting, sighting_id)
    data = photos.read(s.image_ref) if s is not None and s.image_ref else None
    if data is None:
        raise HTTPException(404, "no photo")
    audit.record(db, action="sighting.photo_viewed", actor=actor, target=s.plate, detail={"sighting_id": s.id})
    db.commit()
    return _picture(data)


@app.get("/v1/admin/sightings/{sighting_id}/scene")
def admin_scene(sighting_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    s = db.get(Sighting, sighting_id)
    data = scenes.read(s.id) if s is not None else None
    if data is None:
        raise HTTPException(404, "no full photo")
    audit.record(db, action="sighting.scene_viewed", actor=actor, target=s.plate, detail={"sighting_id": s.id})
    db.commit()
    return _picture(data)


@app.post("/v1/admin/sightings/{sighting_id}/review")
def review(sighting_id: str, body: ReviewSightingIn, actor=Depends(admin), db: Session = Depends(get_db)):
    s = db.get(Sighting, sighting_id)
    if s is None:
        raise HTTPException(404, "not found")
    checks.record(s, body.accept)
    audit.record(db, action="sighting.reviewed", actor=actor, target=s.id, detail={"accept": body.accept})
    return {"status": s.status.value}


@app.post("/v1/admin/sightings/reject-misread")
def reject_misread(actor=Depends(admin), db: Session = Depends(get_db)):
    """Reject every read whose training image staff had already labeled with another plate."""
    n = checks.reject_misread(db)
    audit.record(db, action="sightings.misread_rejected", actor=actor, detail={"count": n})
    return {"rejected": n}


# ---------------------------------------------------------------- training images (app/training.py)

def _training_image(db: Session, image_id: str) -> TrainingImage:
    row = db.get(TrainingImage, image_id)
    if row is None or row.deleted:
        raise HTTPException(404, "training image not found")
    return row


@app.get("/v1/admin/training")
def training_summary(_=Depends(admin), db: Session = Depends(get_db)):
    return training.summary(db)


@app.get("/v1/admin/training/images")
def training_images(labeled: bool = False, limit: int = 50, after: str | None = None,
                    actor=Depends(admin), db: Session = Depends(get_db)):
    out = training.listing(db, labeled, limit, after)
    audit.record(db, action="training.images_listed", actor=actor, detail={"labeled": labeled, "count": len(out)})
    return out


@app.get("/v1/admin/training/images/{image_id}/image")
def training_image(image_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    data = training.read(_training_image(db, image_id).id)
    if data is None:
        raise HTTPException(404, "the image file is missing")
    audit.record(db, action="training.image_viewed", actor=actor, target=image_id)
    db.commit()
    return _picture(data)


@app.post("/v1/admin/training/images/{image_id}/label")
def label_training_image(image_id: str, body: TrainingLabelIn, actor=Depends(admin), db: Session = Depends(get_db)):
    row = _training_image(db, image_id)
    plate = services.normalize_plate(body.plate)
    read = checks.settle(db, row, plate)
    if services.is_suppressed(db, plate):  # the camera misread it, so it wasn't caught earlier
        training.delete(db, row)
        audit.record(db, action="training.image_deleted", actor=actor, target=image_id, detail={"reason": "suppressed"})
        return {"result": "deleted_suppressed", "read": read}
    tuning.record_review(db, row.sighting_id, plate)
    row.plate, row.plate_region = plate, (body.plate_region or "").upper() or None
    # The plate and the sighting's id stay out of the audit log, which is kept forever.
    audit.record(db, action="training.image_labeled", actor=actor, target=image_id, detail={"read": read})
    return {"result": "labeled", "read": read, "plate": row.plate, "plate_region": row.plate_region}


@app.post("/v1/admin/training/images/{image_id}/not-a-plate")
def not_a_plate(image_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    """The camera took something else for a plate: reject its read, and keep the image out of training."""
    row = _training_image(db, image_id)
    read = checks.settle(db, row, checks.NOT_A_PLATE)
    tuning.record_review(db, row.sighting_id, checks.NOT_A_PLATE)
    training.delete(db, row)
    audit.record(db, action="training.image_deleted", actor=actor, target=image_id, detail={"reason": "not_a_plate"})
    return {"result": "deleted", "read": read}


@app.delete("/v1/admin/training/images/{image_id}")
def delete_training_image(image_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    row = _training_image(db, image_id)
    if row.plate is None:  # deleted instead of labeled: staff couldn't confirm the camera's read
        tuning.record_review(db, row.sighting_id, None)
        checks.settle(db, row, None)
    training.delete(db, row)
    audit.record(db, action="training.image_deleted", actor=actor, target=image_id, detail={"reason": "staff"})
    return {"result": "deleted"}


@app.get("/v1/admin/training/export")
def export_training(actor=Depends(admin), db: Session = Depends(get_db)):
    """Labeled images and their text as a zip, ready for training."""
    f = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    try:
        with f:
            n = training.export_zip(db, f)
        audit.record(db, action="training.exported", actor=actor, detail={"images": n})
        db.commit()
    except BaseException:
        os.unlink(f.name)
        raise
    return FileResponse(f.name, media_type="application/zip", filename="plate-training-images.zip",
                        headers={"Cache-Control": "private, no-store"}, background=BackgroundTask(os.unlink, f.name))


# Whole frames (app/frames.py)

def _training_frame(db: Session, frame_id: str) -> TrainingFrame:
    row = db.get(TrainingFrame, frame_id)
    if row is None:
        raise HTTPException(404, "training photo not found")
    return row


@app.get("/v1/admin/training/frames")
def training_frames(limit: int = 24, after: str | None = None, actor=Depends(admin), db: Session = Depends(get_db)):
    items = frames.listing(db, limit, after)
    audit.record(db, action="training.frames_listed", actor=actor, detail={"count": len(items)})
    return {**frames.summary(db), "items": items}


@app.get("/v1/admin/training/frames/export")
def export_training_frames(actor=Depends(admin), db: Session = Depends(get_db)):
    """Every photo and what is known about it (frames.jsonl), as a zip."""
    rows = [frames.describe(r) for r in db.scalars(select(TrainingFrame).order_by(TrainingFrame.id))]
    audit.record(db, action="training.frames_exported", actor=actor, detail={"images": len(rows)})
    db.commit()
    return StreamingResponse(frames.export_zip(rows), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="training-photos.zip"', "Cache-Control": "private, no-store"})


@app.put("/v1/admin/training/frames/{frame_id}/plates")
def mark_training_frame(frame_id: str, body: MarkFrameIn, actor=Depends(admin), db: Session = Depends(get_db)):
    """Every plate a person sees in the photo (app/marks.py); an empty list if there is none. Replaces earlier marks.
    ``camera`` in the answer says what the camera's finder found and missed, null if it wasn't run."""
    row = _training_frame(db, frame_id)
    marks.save(row, [p.model_dump() for p in body.plates])
    audit.record(db, action="training.frame_marked", actor=actor, target=frame_id, detail={"plates": len(body.plates)})
    return {**frames.describe(row), "camera": marks.compare(row.plates, row.finds) if row.finds else None}


@app.get("/v1/admin/training/marks")
def training_marks(after: str | None = None, marked: bool = False, actor=Depends(admin), db: Session = Depends(get_db)):
    """How far marking is, how the camera's finder scores on the marked photos, and the next photo to mark (or, with
    ``marked``, to look at again)."""
    row = marks.next_photo(db, after, marked)
    item = None
    if row is not None:
        item = {**frames.describe(row), "image_url": f"/v1/admin/training/frames/{row.id}/image",
                "camera": marks.compare(row.plates, row.finds) if marked and row.finds else None}
        if not marked:
            item.pop("finds")  # seeing these first would steer the person marking
    return {**marks.progress(db), "camera": marks.score(db), "item": item}


@app.get("/v1/admin/training/marks/export")
def export_training_marks(actor=Depends(admin), db: Session = Depends(get_db)):
    """The marked photos with photos.csv and boxes.csv, ready for dalpr-device ``trainer.finder``."""
    rows = marks.marked(db)
    about, sheets = [frames.describe(r) for r in rows], marks.sheets(rows)
    audit.record(db, action="training.marks_exported", actor=actor, detail={"images": len(rows)})
    db.commit()
    return StreamingResponse(frames.export_zip(about, sheets), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="marked-photos.zip"', "Cache-Control": "private, no-store"})


@app.get("/v1/admin/training/frames/{frame_id}/image")
def training_frame_image(frame_id: str, small: bool = False, actor=Depends(admin), db: Session = Depends(get_db)):
    """The full-size photo, or with ``small`` a preview an eighth as wide."""
    data = frames.read(_training_frame(db, frame_id).id)
    if data is None:
        raise HTTPException(404, "the photo file is missing")
    audit.record(db, action="training.frame_viewed", actor=actor, target=frame_id)
    db.commit()
    return _picture(frames.preview(data) if small else data)


@app.delete("/v1/admin/training/frames/{frame_id}")
def delete_training_frame(frame_id: str, actor=Depends(admin), db: Session = Depends(get_db)):
    frames.delete(db, _training_frame(db, frame_id))
    audit.record(db, action="training.frame_deleted", actor=actor, target=frame_id)
    return {"result": "deleted"}


# ---------------------------------------------------------------- camera tuning (app/tuning.py)

@app.get("/v1/admin/tuning")
def tuning_summary(_=Depends(admin), db: Session = Depends(get_db)):
    return tuning.summary(db)


@app.post("/v1/admin/tuning")
def tuning_switch(body: tuning.TuningStateIn, actor=Depends(admin), db: Session = Depends(get_db)):
    """Pause or resume. While paused, cameras run only the best bundle so far."""
    tuning.set_enabled(db, body.light, body.enabled)
    audit.record(db, action="tuning.resumed" if body.enabled else "tuning.paused", actor=actor, target=body.light)
    return tuning.summary(db)


@app.post("/v1/admin/tuning/start-over")
def tuning_start_over(actor=Depends(admin), db: Session = Depends(get_db)):
    """For when the camera itself has changed: test everything again. Past rounds stay listed."""
    tuning.start_over(db)
    audit.record(db, action="tuning.started_over", actor=actor)
    return tuning.summary(db)


@app.post("/v1/admin/purchases/{purchase_id}/refund")
def refund(purchase_id: str, body: RefundIn, actor=Depends(admin), db: Session = Depends(get_db)):
    p = services.refund_purchase(db, actor, purchase_id, body.reason)
    return {"status": p.status.value}


@app.post("/v1/admin/retention/purge")
def purge(actor=Depends(admin), db: Session = Depends(get_db)):
    return {"deleted_by_jurisdiction": services.purge_expired(db, actor)}


@app.get("/v1/admin/audit")
def audit_log(target: str | None = None, actor_id: str | None = None, limit: int = 200,
              _=Depends(admin), db: Session = Depends(get_db)):
    q = select(AuditLog).order_by(AuditLog.seq.desc()).limit(min(limit, 1000))
    if target:
        q = q.where(AuditLog.target == target)
    if actor_id:
        q = q.where(AuditLog.actor_id == actor_id)
    return [{"seq": a.seq, "at": a.at, "actor_id": a.actor_id, "action": a.action, "target": a.target,
             "detail": a.detail} for a in db.execute(q).scalars()]


@app.get("/v1/admin/audit/verify")
def audit_verify(_=Depends(admin), db: Session = Depends(get_db)):
    ok, bad = audit.verify_chain(db)
    return {"ok": ok, "first_bad_seq": bad}


@app.get("/v1/admin/finance")
def finance(_=Depends(admin), db: Session = Depends(get_db)):
    def total(prefix):
        return int(db.scalar(select(func.coalesce(func.sum(LedgerEntry.amount_cents), 0))
                             .where(LedgerEntry.account.like(prefix))))
    return {"gross_sales_cents": -total("buyer:%"), "platform_revenue_cents": total("platform:%"),
            "contributor_liability_cents": total("contributor:%"), "paid_out_cents": total("cash:payouts"),
            "purchases": db.scalar(select(func.count()).select_from(Purchase)),
            "ledger_balanced": services.ledger_is_balanced(db)}
