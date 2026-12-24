from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class ContributorSignup(BaseModel):
    email: str = Field(max_length=320)
    device_id: str | None = None


class BuyerSignup(BaseModel):
    email: str = Field(max_length=320)
    organization_name: str = Field(min_length=2, max_length=256)
    organization_type: str = Field(max_length=64)
    license_number: str | None = None
    jurisdiction: str = Field(min_length=2, max_length=8)
    declared_purposes: list[str] = Field(min_length=1)


class SignupResponse(BaseModel):
    user_id: str
    api_key: str  # shown once
    status: str


class SightingIn(BaseModel):
    plate: str = Field(max_length=32)
    plate_region: str | None = Field(default=None, max_length=8)
    observed_at: datetime
    lat: float
    lon: float
    jurisdiction: str | None = Field(default=None, max_length=8,
                                     description="Ignored. The server works out the state from lat/lon.")
    confidence: float | None = Field(default=None, ge=0, le=1)
    image_ref: str | None = Field(default=None, max_length=512)
    client_report_id: str | None = Field(default=None, max_length=64)
    # False: the camera had no GPS lock when it saw the plate; lat/lon is its last known coordinate,
    # gps_fix_age_s old at the time of the picture. Older cameras don't send these (= locked).
    gps_locked: bool = True
    gps_fix_age_s: float | None = Field(default=None, ge=0)
    look: str | None = Field(default=None, max_length=8, description="How the plate looked (LOOKS in app/tuning.py)")
    bundle: str | None = Field(default=None, max_length=32, description="Settings it was read with (app/tuning.py)")


class SightingBatch(BaseModel):
    sightings: list[SightingIn] = Field(min_length=1, max_length=500)


class SightingResult(BaseModel):
    index: int
    result: str
    sighting_id: str | None = None
    reason: str | None = None


class PurchaseIn(BaseModel):
    plate: str = Field(max_length=32)
    purpose: str
    case_reference: str = Field(min_length=3, max_length=128,
                                description="Buyer's case/contract/claim number justifying the lookup")
    idempotency_key: str = Field(min_length=8, max_length=64)
    searched_plate: str | None = Field(default=None, max_length=32,
                                       description="The plate typed, when `plate` is a similar one picked from the results")


class PurchaseOut(BaseModel):
    purchase_id: str
    plate: str
    price_cents: int
    status: str


class VerifyBuyerIn(BaseModel):
    approve: bool
    approved_purposes: list[str] = []
    notes: str | None = None


class TrainingLabelIn(BaseModel):
    plate: str = Field(max_length=32)
    plate_region: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")


class MarkedPlateIn(BaseModel):
    box: list[float] = Field(min_length=4, max_length=4)  # x1, y1, x2, y2 as fractions of the photo
    readable: bool = True

    @field_validator("box")
    @classmethod
    def _inside(cls, b):
        if not (0 <= b[0] < b[2] <= 1 and 0 <= b[1] < b[3] <= 1):
            raise ValueError("a box is left, top, right, bottom, as fractions of the photo")
        return [round(v, 5) for v in b]


class MarkFrameIn(BaseModel):
    plates: list[MarkedPlateIn] = Field(max_length=100)  # empty: there is no plate in the photo


class SuppressIn(BaseModel):
    plate: str
    reason: str = Field(min_length=3, max_length=256)


class PayoutAccountIn(BaseModel):
    payout_account_ref: str = Field(min_length=3, max_length=128)


class ReviewSightingIn(BaseModel):
    accept: bool


class AlertSettingsIn(BaseModel):
    webhook_url: str | None = Field(default=None, max_length=512)
    alert_email: str | None = Field(default=None, max_length=320)
    rotate_secret: bool = False


class TaskingIn(BaseModel):
    plate: str = Field(max_length=32)
    reason: str
    source: str = "agency_entry"
    case_reference: str = Field(min_length=3, max_length=128)
    days: int | None = Field(default=None, description="7-30; defaults to 14")


class RefundIn(BaseModel):
    reason: str = Field(min_length=3)
