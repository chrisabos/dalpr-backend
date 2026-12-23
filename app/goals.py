"""The monthly driving goal for select drivers: the few drivers staff invite and mark in the operator console.

Progress is driving time with the camera on, short stops such as red lights included (``moving_s`` in the
cameras' daily totals), summed over the driver's cameras. Speed, distance and plate counts are left out on
purpose, so nothing here rewards driving faster or following cars, and there is no daily streak or daily record
to reward very long days.

Days end at midnight in ``settings.driver_timezone``, which cameras get from the server. Cameras older than
``LOCAL_DAYS_VERSION`` still count UTC days and leave out every stop, so the portal tells their drivers.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .metrics import local_today
from .models import Device, DeviceMetricDay, SelectDriver

DAY_S = 86400
MAX_NEEDED_PER_DAY_S = 6 * 3600  # needing more than this a day: don't push the driver to catch up
MAX_MONTHS = 12
LOCAL_DAYS_VERSION = (0, 16, 0)  # first dalpr-device version that counts red lights and local days


def _outdated(version: str | None) -> bool:
    try:
        return tuple(int(x) for x in (version or "").split(".")) < LOCAL_DAYS_VERSION
    except ValueError:
        return True


def _next_month(first: date) -> date:
    return (first + timedelta(days=32)).replace(day=1)


def _days(db: Session, user_ids: list[str], first: date, last: date) -> dict[str, dict[date, int]]:
    """Seconds moving per driver and day, removed cameras included: the time was still driven."""
    q = (select(Device.contributor_id, DeviceMetricDay.day, func.sum(DeviceMetricDay.moving_s))
         .join(Device, Device.id == DeviceMetricDay.device_id)
         .where(Device.contributor_id.in_(user_ids), DeviceMetricDay.day >= first.isoformat(),
                DeviceMetricDay.day <= last.isoformat())
         .group_by(Device.contributor_id, DeviceMetricDay.day))
    out: dict[str, dict[date, int]] = defaultdict(dict)
    for user_id, day, moving in db.execute(q):
        out[user_id][date.fromisoformat(day)] = min(int(moving or 0), DAY_S)
    return out


def month_seconds(db: Session, user_ids: list[str]) -> dict[str, int]:
    """Seconds driven so far this month, per driver."""
    if not user_ids:
        return {}
    today = local_today()
    days = _days(db, user_ids, today.replace(day=1), today)
    return {u: sum(days.get(u, {}).values()) for u in user_ids}


def _milestones(days: dict[date, int], goal_hours: int) -> list[dict]:
    """Each quarter of the goal, with the day it was reached (None: not yet)."""
    out = []
    for quarter in (1, 2, 3, 4):
        target, total, reached = goal_hours * 3600 * quarter / 4, 0, None
        for day in sorted(days):
            total += days[day]
            if total >= target:
                reached = day
                break
        out.append({"hours": goal_hours * quarter / 4, "reached_on": reached})
    return out


def _weeks(days: dict[date, int], today: date, week_goal_s: float) -> dict:
    """This week (Monday to Sunday) and how many weeks in a row met the weekly pace. A week still
    under way adds to the streak once it is met and never breaks it."""
    totals: dict[date, int] = defaultdict(int)
    for day, seconds in days.items():
        totals[day - timedelta(days=day.weekday())] += seconds
    this = today - timedelta(days=today.weekday())
    streak = 1 if totals[this] >= week_goal_s else 0
    week = this - timedelta(days=7)
    while totals.get(week, 0) >= week_goal_s:
        streak += 1
        week -= timedelta(days=7)
    return {"seconds": totals[this], "goal_seconds": math.ceil(week_goal_s), "streak": streak}


def view(db: Session, user_id: str) -> dict:
    """What the driver portal shows. Drivers who aren't select get only ``{"selected": False}``."""
    row = db.get(SelectDriver, user_id)
    if row is None:
        return {"selected": False}
    today, goal_hours = local_today(), settings.select_goal_hours
    goal_s, first = goal_hours * 3600, today.replace(day=1)
    end = _next_month(first)

    days = _days(db, [user_id], today - timedelta(days=400), today).get(user_id, {})
    this_month = {d: s for d, s in days.items() if d >= first}
    done = sum(this_month.values())
    days_left = (end - today).days  # today included
    needed = max(goal_s - done, 0)
    # What is still needed, spread evenly over the days left. Time already driven today counts toward today.
    needed_per_day = math.ceil(max(goal_s - (done - this_month.get(today, 0)), 0) / days_left)

    if needed == 0:
        status = "reached"
    elif needed_per_day > MAX_NEEDED_PER_DAY_S:
        status = "next_month"
    elif done >= goal_s * (today - first).days / (end - first).days:
        status = "on_pace"
    else:
        status = "behind"

    past, month = [], first
    joined = row.created_at.date().replace(day=1)
    while month > joined and len(past) < MAX_MONTHS:
        stop, month = month, (month - timedelta(days=1)).replace(day=1)
        seconds = sum(s for d, s in days.items() if month <= d < stop)
        past.append({"month": month.isoformat()[:7], "seconds": seconds, "reached": seconds >= goal_s})

    counted_at = db.scalar(select(func.max(DeviceMetricDay.updated_at)).join(Device, Device.id == DeviceMetricDay.device_id)
                           .where(Device.contributor_id == user_id))
    versions = db.scalars(select(Device.software_version).where(Device.contributor_id == user_id, Device.revoked_at.is_(None)))
    return {"selected": True, "goal_hours": goal_hours, "month": first.isoformat()[:7], "today": today,
            "counted_at": counted_at, "max_stop_minutes": settings.max_stop_minutes,
            "camera_outdated": any(_outdated(v) for v in versions),
            "seconds": done, "status": status, "days_left": days_left, "needed_seconds": needed,
            "needed_per_day_seconds": needed_per_day, "milestones": _milestones(this_month, goal_hours),
            "week": _weeks(days, today, goal_s / 4),
            "days": [{"day": d, "seconds": s} for d, s in sorted(this_month.items())], "past_months": past}
