"""The monthly driving goal for select drivers: the few drivers staff invite and mark in the operator console.

Progress is time the car was moving with the camera on (``moving_s`` in the cameras' daily totals), summed over
the driver's cameras. Speed, distance and plate counts are left out on purpose, so nothing here rewards driving
faster or following cars, and there is no daily streak or daily record to reward very long days.

Days are UTC days, because that is how cameras count them (dalpr-device device/metrics.py). The answer carries
the exact moment the month ends so the portal can show it in the driver's own time.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import utcnow
from .models import Device, DeviceMetricDay, SelectDriver

DAY_S = 86400
MAX_NEEDED_PER_DAY_S = 6 * 3600  # needing more than this a day: don't push the driver to catch up
MAX_MONTHS = 12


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
    today = utcnow().date()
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
    today, goal_hours = utcnow().date(), settings.select_goal_hours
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
    return {"selected": True, "goal_hours": goal_hours, "month": first.isoformat()[:7], "today": today,
            "month_ends_at": datetime(end.year, end.month, end.day), "counted_at": counted_at,
            "seconds": done, "status": status, "days_left": days_left, "needed_seconds": needed,
            "needed_per_day_seconds": needed_per_day, "milestones": _milestones(this_month, goal_hours),
            "week": _weeks(days, today, goal_s / 4),
            "days": [{"day": d, "seconds": s} for d, s in sorted(this_month.items())], "past_months": past}
