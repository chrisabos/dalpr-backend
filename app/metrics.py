"""Cameras' daily miles driven, hours online, hours moving, hours reading plates and plates read.

The camera sends per-day totals (``POST /v1/device/metrics``); each field only grows during a day, so
the server keeps the larger of what it has and what it is sent. Values are checked against what a day
can hold, because driver pay may be based on them. Moving time includes short stops such as red lights: the
camera decides, using the limit the server sends back (``camera_settings``). Moving time against online time shows whether a
camera is out driving or left running in a parked car.
"""
from __future__ import annotations

from datetime import date, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import utcnow
from .models import Device, DeviceMetricDay

METERS_PER_MILE = 1609.344
DAY_S = 86400
MAX_MPS = 70.0           # what a day's distance is checked against (~157 mph all day)
ACCEPT_PAST_DAYS = 45    # older days are ignored (the camera keeps sending changed days only)
FIELDS = ("meters", "online_s", "moving_s", "reading_s", "plates_confirmed", "plates_saved")
LOW_MOVING_SHARE = 0.3   # below this share of online time spent moving: flagged in the console


def local_today() -> date:
    """Today where the drivers are, which is how up-to-date cameras name their days."""
    return utcnow().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.driver_timezone)).date()


def camera_settings() -> dict:
    """How the camera should count: where its days end, and the longest stop that is still driving."""
    return {"timezone": settings.driver_timezone, "max_stop_s": settings.max_stop_minutes * 60}


class MetricDayIn(BaseModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    meters: float = Field(ge=0, le=DAY_S * MAX_MPS)
    online_s: int = Field(ge=0, le=DAY_S)
    moving_s: int = Field(default=0, ge=0, le=DAY_S)
    reading_s: int = Field(default=0, ge=0, le=DAY_S)
    plates_confirmed: int = Field(default=0, ge=0, le=1_000_000)
    plates_saved: int = Field(default=0, ge=0, le=1_000_000)


class MetricsIn(BaseModel):
    days: list[MetricDayIn] = Field(max_length=60)


def record(db: Session, device_id: str, days: list[MetricDayIn]) -> int:
    """Store a camera's daily totals. Returns how many days were taken."""
    today = utcnow().date()
    taken = 0
    for d in days:
        try:
            when = date.fromisoformat(d.day)
        except ValueError:
            continue
        if not (today - timedelta(days=ACCEPT_PAST_DAYS) <= when <= today + timedelta(days=1)):
            continue  # a camera clock far off; don't let it fill other days
        moving, reading = min(d.moving_s, d.online_s), min(d.reading_s, d.online_s)
        row = db.get(DeviceMetricDay, (device_id, d.day))
        if row is None:
            row = DeviceMetricDay(device_id=device_id, day=d.day, meters=0.0, online_s=0, moving_s=0, reading_s=0,
                                  plates_confirmed=0, plates_saved=0)
            db.add(row)
        row.meters = max(row.meters or 0.0, round(d.meters, 1))
        row.online_s = max(row.online_s or 0, d.online_s)
        row.moving_s = max(row.moving_s or 0, moving)
        row.reading_s = max(row.reading_s or 0, reading)
        row.plates_confirmed = max(row.plates_confirmed or 0, d.plates_confirmed)
        row.plates_saved = max(row.plates_saved or 0, d.plates_saved)
        row.updated_at = utcnow()
        taken += 1
    db.flush()
    return taken


def _view(t: dict) -> dict:
    online, moving, reading = t["online_s"], t["moving_s"], t["reading_s"]
    return {"miles": round(t["meters"] / METERS_PER_MILE, 1), "hours_online": round(online / 3600, 1),
            "hours_moving": round(moving / 3600, 1), "hours_reading": round(reading / 3600, 1),
            "moving_share": round(moving / online, 2) if online else None,
            "plates_confirmed": t["plates_confirmed"], "plates_saved": t["plates_saved"],
            "plates_per_reading_hour": round(t["plates_saved"] / (reading / 3600), 1) if reading >= 600 else None}


def _since(days: int) -> str:
    return (local_today() - timedelta(days=days - 1)).isoformat()


def totals(db: Session, device_ids: list[str], since_days: int | None = None) -> dict[str, dict]:
    """Summed totals per device over the last ``since_days`` days including today, or all time."""
    if not device_ids:
        return {}
    q = (select(DeviceMetricDay.device_id, *[func.coalesce(func.sum(getattr(DeviceMetricDay, f)), 0) for f in FIELDS])
         .where(DeviceMetricDay.device_id.in_(device_ids)).group_by(DeviceMetricDay.device_id))
    if since_days is not None:
        q = q.where(DeviceMetricDay.day >= _since(since_days))
    return {r[0]: _view(dict(zip(FIELDS, r[1:]))) for r in db.execute(q)}


def summary(db: Session, device_ids: list[str]) -> dict[str, dict]:
    """Today, last 7 days and all time, per device. Devices with no metrics get zeros."""
    spans = {"today": totals(db, device_ids, 1), "last_7_days": totals(db, device_ids, 7),
             "all_time": totals(db, device_ids)}
    return {i: {k: v.get(i, EMPTY) for k, v in spans.items()} for i in device_ids}


def by_contributor(db: Session, contributor_ids: list[str], since_days: int | None = None) -> dict[str, dict]:
    """Summed totals per driver, all their cameras (revoked ones too: the time was still driven)."""
    if not contributor_ids:
        return {}
    q = (select(Device.contributor_id, *[func.coalesce(func.sum(getattr(DeviceMetricDay, f)), 0) for f in FIELDS])
         .join(Device, Device.id == DeviceMetricDay.device_id)
         .where(Device.contributor_id.in_(contributor_ids)).group_by(Device.contributor_id))
    if since_days is not None:
        q = q.where(DeviceMetricDay.day >= _since(since_days))
    return {r[0]: _view(dict(zip(FIELDS, r[1:]))) for r in db.execute(q)}


def daily(db: Session, device_ids: list[str], days: int = 30) -> list[dict]:
    """Per-day rows (all the given devices added together), newest first."""
    if not device_ids:
        return []
    since = _since(days)
    q = (select(DeviceMetricDay.day, *[func.sum(getattr(DeviceMetricDay, f)) for f in FIELDS])
         .where(DeviceMetricDay.device_id.in_(device_ids), DeviceMetricDay.day >= since)
         .group_by(DeviceMetricDay.day).order_by(DeviceMetricDay.day.desc()))
    return [{"day": r[0], **_view(dict(zip(FIELDS, [x or 0 for x in r[1:]])))} for r in db.execute(q)]


EMPTY = _view({f: 0 for f in FIELDS})
