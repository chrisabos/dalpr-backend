"""Database schema.

Money is always integer cents. Ledger rows and audit rows are append-only:
nothing in the application updates or deletes them.
"""
from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON, BigInteger, Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, utcnow


def new_id() -> str:
    return uuid.uuid4().hex


class Role(str, enum.Enum):
    contributor = "contributor"
    buyer = "buyer"
    admin = "admin"


class BuyerStatus(str, enum.Enum):
    pending = "pending"
    verified = "verified"
    suspended = "suspended"
    rejected = "rejected"


class SightingStatus(str, enum.Enum):
    accepted = "accepted"
    flagged = "flagged"      # suspicious; not sellable, not paid, pending review
    rejected = "rejected"    # reviewed and discarded


class PurchaseStatus(str, enum.Enum):
    completed = "completed"
    refunded = "refunded"


class PayoutStatus(str, enum.Enum):
    pending = "pending"
    paid = "paid"
    failed = "failed"


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    role: Mapped[Role] = mapped_column(Enum(Role))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    # Contributor fields
    payout_account_ref: Mapped[str | None] = mapped_column(String(128))  # e.g. Stripe Connect acct id
    device_id: Mapped[str | None] = mapped_column(String(128))

    buyer_profile: Mapped["BuyerProfile | None"] = relationship(back_populates="user", uselist=False)


class BuyerProfile(Base):
    """KYB record for a buyer. A buyer cannot purchase until an admin verifies them."""
    __tablename__ = "buyer_profiles"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    organization_name: Mapped[str] = mapped_column(String(256))
    organization_type: Mapped[str] = mapped_column(String(64))       # e.g. repossession_agency, insurer, police_dept
    license_number: Mapped[str | None] = mapped_column(String(128))  # state license / bond / agency ORI
    jurisdiction: Mapped[str] = mapped_column(String(8))            # buyer's home state, e.g. "TX"
    declared_purposes: Mapped[list] = mapped_column(JSON, default=list)
    approved_purposes: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[BuyerStatus] = mapped_column(Enum(BuyerStatus), default=BuyerStatus.pending)
    verified_by: Mapped[str | None] = mapped_column(String(32))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    notes: Mapped[str | None] = mapped_column(Text)

    # Hotlist alert delivery (law-enforcement agencies only)
    alert_webhook_url: Mapped[str | None] = mapped_column(String(512))
    alert_webhook_secret: Mapped[str | None] = mapped_column(String(64))  # HMAC key for signing webhooks
    alert_email: Mapped[str | None] = mapped_column(String(320))

    user: Mapped[User] = relationship(back_populates="buyer_profile")


class Sighting(Base):
    __tablename__ = "sightings"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plate: Mapped[str] = mapped_column(String(16), index=True)        # normalized
    plate_region: Mapped[str | None] = mapped_column(String(8))       # issuing state if read
    observed_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    jurisdiction: Mapped[str] = mapped_column(String(8), index=True)  # where it was captured
    confidence: Mapped[float | None] = mapped_column(Float)
    image_ref: Mapped[str | None] = mapped_column(String(512))       # object-store key; image not stored in DB
    status: Mapped[SightingStatus] = mapped_column(Enum(SightingStatus), default=SightingStatus.accepted)
    flag_reason: Mapped[str | None] = mapped_column(String(256))
    client_report_id: Mapped[str | None] = mapped_column(String(64))  # idempotency from the device
    # No GPS lock at the time of the picture: lat/lon is the camera's last known coordinate, this old.
    # Added after launch; db.add_missing_columns puts them on existing databases.
    gps_locked: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    gps_fix_age_s: Mapped[float | None] = mapped_column(Float)
    bundle_id: Mapped[str | None] = mapped_column(String(32))  # camera settings it was read with (app/tuning.py)
    look: Mapped[str | None] = mapped_column(String(8))  # clear, small, dark, washed or blurred, as the camera saw it
    checked_at: Mapped[datetime | None] = mapped_column(DateTime)  # when staff accepted or rejected it (app/checks.py)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        UniqueConstraint("contributor_id", "client_report_id", name="uq_contributor_client_report"),
        Index("ix_sighting_plate_time", "plate", "observed_at"),
    )


class ScenePhoto(Base):
    """A sighting has a full photo (app/scenes.py): a file named by the sighting's id."""
    __tablename__ = "scene_photos"
    sighting_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    plate_box: Mapped[str | None] = mapped_column(String(64))  # where the plate is, "x1,y1,x2,y2" as fractions
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class TrainingImage(Base):
    """A plate photo kept past retention to train the plate reader (app/training.py). Deliberately has no
    time, place or driver: only the image (a file named by ``id``) and the text staff typed for it."""
    __tablename__ = "training_images"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    # Set only while the sighting exists; the retention purge clears it.
    sighting_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    plate: Mapped[str | None] = mapped_column(String(16), index=True)  # the label; None = not labeled yet
    plate_region: Mapped[str | None] = mapped_column(String(8))
    # Deleted by staff while its sighting still exists: the row stays (without a file) until the purge, so
    # the image isn't collected again.
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class TrainingFrame(Base):
    """A whole camera frame kept to train plate finding and reading (app/frames.py). Nothing here says when,
    where or by whom it was taken."""
    __tablename__ = "training_frames"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # Random, the same for all frames of one camera start: they look alike, so they belong on the same side of a
    # train/check split.
    drive: Mapped[str | None] = mapped_column(String(32))
    light: Mapped[str | None] = mapped_column(String(8))    # "day" or "night"; None around sunrise and sunset
    gain: Mapped[float | None] = mapped_column(Float)
    shutter_us: Mapped[int | None] = mapped_column(Integer)
    focus_m: Mapped[float | None] = mapped_column(Float)
    # What the camera's plate finder saw in this picture, for counting the plates it misses. None: it wasn't run.
    # {"model": str, "boxes": [{"box": [x1, y1, x2, y2] as fractions, "conf": float, "view": str}]}
    finds: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    # The plates staff marked in it (app/marks.py): [{"box": [x1, y1, x2, y2] as fractions, "readable": bool}].
    # None: nobody has checked the photo yet. An empty list: checked, and there is no plate in it.
    plates: Mapped[list | None] = mapped_column(JSON(none_as_null=True))


class SuppressedPlate(Base):
    """Plates that are never sold: e.g. protected persons, opt-outs, court orders."""
    __tablename__ = "suppressed_plates"
    plate: Mapped[str] = mapped_column(String(16), primary_key=True)
    reason: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Purchase(Base):
    __tablename__ = "purchases"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    buyer_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plate: Mapped[str] = mapped_column(String(16), index=True)
    purpose: Mapped[str] = mapped_column(String(64))
    case_reference: Mapped[str] = mapped_column(String(128))
    price_cents: Mapped[int] = mapped_column(BigInteger)
    platform_fee_cents: Mapped[int] = mapped_column(BigInteger)
    contributor_pool_cents: Mapped[int] = mapped_column(BigInteger)
    payment_ref: Mapped[str | None] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[PurchaseStatus] = mapped_column(Enum(PurchaseStatus), default=PurchaseStatus.completed)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    items: Mapped[list["PurchaseItem"]] = relationship(back_populates="purchase")

    __table_args__ = (UniqueConstraint("buyer_id", "idempotency_key", name="uq_buyer_idempotency"),)


class PurchaseItem(Base):
    """Which sightings were delivered in a purchase. sighting_id becomes NULL-safe after purge."""
    __tablename__ = "purchase_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    purchase_id: Mapped[str] = mapped_column(ForeignKey("purchases.id"), index=True)
    sighting_id: Mapped[str] = mapped_column(String(32), index=True)
    contributor_id: Mapped[str] = mapped_column(String(32), index=True)

    purchase: Mapped[Purchase] = relationship(back_populates="items")


class LedgerEntry(Base):
    """Double-entry ledger. Every transaction's entries sum to zero.

    Accounts: "buyer:<id>", "platform:revenue", "contributor:<id>", "contributor_payable:<id>"
    (balance held), "cash:processor" (money at the payment provider).
    """
    __tablename__ = "ledger_entries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    txn_id: Mapped[str] = mapped_column(String(32), index=True)
    account: Mapped[str] = mapped_column(String(80), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)  # positive = credit to account
    kind: Mapped[str] = mapped_column(String(32))          # purchase, earning, payout, refund
    purchase_id: Mapped[str | None] = mapped_column(String(32), index=True)
    payout_id: Mapped[str | None] = mapped_column(String(32), index=True)
    available_at: Mapped[datetime | None] = mapped_column(DateTime)  # for contributor earnings (hold period)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Payout(Base):
    __tablename__ = "payouts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[PayoutStatus] = mapped_column(Enum(PayoutStatus), default=PayoutStatus.pending)
    provider_ref: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    """Append-only, hash-chained. Altering or deleting any row breaks verification."""
    __tablename__ = "audit_log"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    actor_id: Mapped[str | None] = mapped_column(String(32), index=True)
    actor_role: Mapped[str | None] = mapped_column(String(16))
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str | None] = mapped_column(String(128), index=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class TaskingStatus(str, enum.Enum):
    active = "active"
    cancelled = "cancelled"
    expired = "expired"


class AlertStatus(str, enum.Enum):
    pending = "pending"
    delivered = "delivered"
    failed = "failed"        # gave up after max attempts
    undeliverable = "undeliverable"  # sighting purged or tasking ended before delivery


class Tasking(Base):
    """A police hotlist entry: alert the agency when this plate is next sighted."""
    __tablename__ = "taskings"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    agency_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    plate: Mapped[str] = mapped_column(String(16), index=True)
    reason: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(32))
    case_reference: Mapped[str] = mapped_column(String(128))
    status: Mapped[TaskingStatus] = mapped_column(Enum(TaskingStatus), default=TaskingStatus.active)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime)
    match_count: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (Index("ix_tasking_plate_status", "plate", "status"),)


class TaskingAlert(Base):
    """One alert sent to an agency. Holds no location: the location is read from the
    sighting at delivery/view time, so it disappears when the sighting is purged."""
    __tablename__ = "tasking_alerts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    tasking_id: Mapped[str] = mapped_column(ForeignKey("taskings.id"), index=True)
    sighting_id: Mapped[str] = mapped_column(String(32), index=True)
    contributor_id: Mapped[str] = mapped_column(String(32))
    status: Mapped[AlertStatus] = mapped_column(Enum(AlertStatus), default=AlertStatus.pending, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)


# ---------------------------------------------------------------- web portal accounts
# New tables only: the server builds its schema with create_all, which adds missing tables to a
# live database but never alters existing ones. A new column on an existing table also needs an
# entry in db.ADDED_COLUMNS.

class PortalRole(str, enum.Enum):
    agency_admin = "agency_admin"  # runs an agency's portal: officers, alert settings, API key
    officer = "officer"            # hotlist and lookups for its agency
    driver = "driver"              # a contributor: devices, earnings, payouts
    staff = "staff"                # operator console (acts with the admin role)


class Account(Base):
    """A person who signs in to a web portal. Agency and driver accounts act for a User (the
    agency's buyer record or the driver's contributor record); staff accounts act as admin."""
    __tablename__ = "portal_accounts"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str | None] = mapped_column(String(128))
    role: Mapped[PortalRole] = mapped_column(Enum(PortalRole))
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    password_hash: Mapped[str | None] = mapped_column(String(256))   # NULL until an invite is accepted
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    totp_pending_secret: Mapped[str | None] = mapped_column(String(64))
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)  # stops a code being used twice
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime)
    pair_failures: Mapped[int] = mapped_column(Integer, default=0)
    pair_window_start: Mapped[datetime | None] = mapped_column(DateTime)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)

    user: Mapped[User | None] = relationship()
    # Portals linked after the first one (see AccountPortal). The first is role/user_id above.
    extra_portals: Mapped[list["AccountPortal"]] = relationship(
        back_populates="account", cascade="all, delete-orphan", order_by="AccountPortal.created_at")


class WebSession(Base):
    """A signed-in browser. Only a hash of the cookie value is stored."""
    __tablename__ = "portal_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256(cookie token)
    account_id: Mapped[str] = mapped_column(ForeignKey("portal_accounts.id"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    mfa_passed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)

    account: Mapped[Account] = relationship()


class AccountToken(Base):
    """One-time link to set a password: an invite, an admin reset, or a self-service reset."""
    __tablename__ = "portal_account_tokens"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256(token)
    account_id: Mapped[str] = mapped_column(ForeignKey("portal_accounts.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # invite, reset
    clear_mfa: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)


class Device(Base):
    """A paired camera. Each has its own API key, so one can be revoked without touching the others."""
    __tablename__ = "devices"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    hardware_id: Mapped[str | None] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    api_key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    software_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_upload_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_jurisdiction: Mapped[str | None] = mapped_column(String(8))
    uploads_24h_day: Mapped[str | None] = mapped_column(String(10))  # YYYY-MM-DD the counter below is for
    uploads_24h: Mapped[int] = mapped_column(Integer, default=0)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime)


class PairingRequest(Base):
    """A device asking to be paired: it shows `code`, the driver types it into the driver portal,
    and the device collects its own API key with the poll token."""
    __tablename__ = "pairing_requests"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(16), index=True)
    poll_token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hardware_id: Mapped[str | None] = mapped_column(String(128))
    software_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    claimed_by: Mapped[str | None] = mapped_column(String(32))     # contributor user id
    claimed_name: Mapped[str | None] = mapped_column(String(64))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime)
    device_id: Mapped[str | None] = mapped_column(String(32))      # set once the device has its key


class AccountPortal(Base):
    """One more portal an account can open with the same sign-in. An account's first portal is its
    own role/user_id; each row here links another (for example a driver who is also an officer, or
    staff who also drive). A new table rather than new columns, because the schema has no migrations."""
    __tablename__ = "account_portals"
    __table_args__ = (UniqueConstraint("account_id", "role", name="uq_account_portal_role"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    account_id: Mapped[str] = mapped_column(ForeignKey("portal_accounts.id"), index=True)
    role: Mapped[PortalRole] = mapped_column(Enum(PortalRole))
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True)
    created_by: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    account: Mapped[Account] = relationship(back_populates="extra_portals")

# ---------------------------------------------------------------- phone-only camera setup

class DriverHome(Base):
    """The home state a driver gave at sign-up (sign-up is open only in launch states)."""
    __tablename__ = "driver_homes"
    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    state: Mapped[str] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SetupCode(Base):
    """A pairing code the driver portal issued. The driver types it on the camera's setup page and the
    camera redeems it for its own key (the reverse of PairingRequest, which a camera starts)."""
    __tablename__ = "setup_codes"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(16), index=True)
    contributor_id: Mapped[str] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime)
    device_id: Mapped[str | None] = mapped_column(String(32))


class CameraCheckin(Base):
    """A camera on someone's home Wi-Fi saying where its setup page is. One row per camera, updated in
    place. The portal shows it only to a driver calling from the same internet connection."""
    __tablename__ = "camera_checkins"
    hardware_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    public_ip: Mapped[str] = mapped_column(String(64), index=True)
    lan_url: Mapped[str] = mapped_column(String(128))
    software_version: Mapped[str | None] = mapped_column(String(32))
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class CameraSetupLink(Base):
    """A short-lived token that opens a paired camera's setup page (to change the hotspot). The portal
    makes it for the camera's owner; the camera checks it with the server before showing the page."""
    __tablename__ = "camera_setup_links"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    device_id: Mapped[str] = mapped_column(String(32), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class RedeemFailure(Base):
    """A wrong code typed on a camera's setup page, kept an hour for rate limiting by address."""
    __tablename__ = "redeem_failures"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    public_ip: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class DeviceMetricDay(Base):
    """A camera's own daily totals: distance driven, time on, time moving, time reading plates and
    plates read (see dalpr-device device/metrics.py). No positions. The camera resends a day as it
    grows; the server keeps the larger value of each field, so resends and retries are harmless."""
    __tablename__ = "device_metric_days"
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), primary_key=True)
    day: Mapped[str] = mapped_column(String(10), primary_key=True, index=True)  # YYYY-MM-DD (UTC day before camera 0.16.0)
    meters: Mapped[float] = mapped_column(Float, default=0.0)
    online_s: Mapped[int] = mapped_column(Integer, default=0)
    moving_s: Mapped[int] = mapped_column(Integer, default=0)
    reading_s: Mapped[int] = mapped_column(Integer, default=0)
    plates_confirmed: Mapped[int] = mapped_column(Integer, default=0)
    plates_saved: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SelectDriver(Base):
    """A driver staff invited to the monthly driving goal (app/goals.py). No row: an ordinary driver, who
    never sees the goal."""
    __tablename__ = "select_drivers"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    created_by: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# ---------------------------------------------------------------- driver applications (app/applications.py)

class DriverApplication(Base):
    """Someone asking to drive. ``user_id`` is their driver record, once approved."""
    __tablename__ = "driver_applications"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(128))
    phone: Mapped[str | None] = mapped_column(String(32))
    city: Mapped[str] = mapped_column(String(80))
    city_key: Mapped[str] = mapped_column(String(96), index=True)
    state: Mapped[str] = mapped_column(String(2))
    hours_per_week: Mapped[int] = mapped_column(Integer)
    driving: Mapped[str] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    user_id: Mapped[str | None] = mapped_column(String(32), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class DriverPlaces(Base):
    """One row: how many drivers may have a camera. No row, or no number: no limit."""
    __tablename__ = "driver_places"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    limit: Mapped[int | None] = mapped_column("max_drivers", Integer)


# ---------------------------------------------------------------- camera tuning (app/tuning.py)

class TuningState(Base):
    """One row for day and one for night (``tuning.LIGHTS``): is that test on, and which round is it."""
    __tablename__ = "tuning_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    round: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # What was judged in rounds up to this one no longer counts: the camera itself has changed since.
    void_round: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class TuningBundle(Base):
    """A bundle of camera settings in one round. ``settings`` holds only what differs from the camera's defaults."""
    __tablename__ = "tuning_bundles"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # "day" or "night": the light it is tried in. Added after launch (db.ADDED_COLUMNS).
    light: Mapped[str] = mapped_column(String(8), default="night", server_default="night", nullable=False)
    round: Mapped[int] = mapped_column(Integer, index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    is_best: Mapped[bool] = mapped_column(Boolean, default=False)  # the best so far, which the others try to beat
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    change: Mapped[str] = mapped_column(String(128), default="")
    # running; won, worse, no_difference, fewer_found, unsupported, stopped (trials); kept, beaten (the best); restarted
    status: Mapped[str] = mapped_column(String(16), index=True)
    # Reviews of sightings that have been purged since. The rest are in tuning_reviews.
    past_reviewed: Mapped[int] = mapped_column(Integer, default=0)
    past_right: Mapped[int] = mapped_column(Integer, default=0)
    past_looks: Mapped[dict | None] = mapped_column(JSON)  # the same by look: {look: [reviewed, right, unreadable]}
    received: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)  # plates that arrived
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime)


class TuningCount(Base):
    """One camera's running totals for a bundle: plates its first scan found, how many of those it read, and
    seconds spent reading. No plates, times or positions."""
    __tablename__ = "tuning_counts"
    bundle_id: Mapped[str] = mapped_column(ForeignKey("tuning_bundles.id"), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    found: Mapped[int] = mapped_column(BigInteger, default=0)
    read: Mapped[int] = mapped_column(BigInteger, default=0)
    seconds: Mapped[int] = mapped_column(BigInteger, default=0)
    steps: Mapped[dict | None] = mapped_column(JSON)  # how far found plates got (tuning.STEPS)


class TuningReview(Base):
    """Was this sighting's plate read correctly? Folded into the bundle's totals when the sighting is purged."""
    __tablename__ = "tuning_reviews"
    sighting_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    bundle_id: Mapped[str] = mapped_column(ForeignKey("tuning_bundles.id"), index=True)
    right: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    unreadable: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    look: Mapped[str | None] = mapped_column(String(8))
