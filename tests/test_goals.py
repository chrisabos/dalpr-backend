"""The monthly driving goal: only for drivers staff select, and only from time moving."""
from datetime import datetime

import pytest

from app import goals, metrics
from tests.conftest import ADMIN
from tests.test_accounts import clock  # noqa: F401  (autouse there; keeps sign-in codes predictable)
from tests.test_metrics import paired, send

H = 3600


@pytest.fixture
def today(monkeypatch):
    """Freeze the day the goal and the cameras' totals are worked out for."""
    def set_to(*ymd):
        monkeypatch.setattr(metrics, "utcnow", lambda: datetime(*(ymd if len(ymd) > 3 else (*ymd, 15))))
    return set_to


def driven(day, hours, online=None):
    return {"day": day, "meters": 1000, "online_s": int((online or hours) * H), "moving_s": int(hours * H)}


def user_id(client, email="miles@example.com"):
    return next(r["user_id"] for r in client.get("/v1/admin/contributors", headers=ADMIN).json() if r["email"] == email)


def choose(client, Session, since=datetime(2026, 9, 1), email="miles@example.com"):
    uid = user_id(client, email)
    assert client.put(f"/v1/admin/contributors/{uid}/select", headers=ADMIN).status_code == 200
    with Session() as db:
        db.get(goals.SelectDriver, uid).created_at = since
        db.commit()
    return uid


def test_only_selected_drivers_see_a_goal(client, Session):
    b, dev = paired(client)
    other, _ = paired(client, "other@example.com")
    assert b.get("/v1/me/goal").json() == {"selected": False}
    uid = choose(client, Session)
    client.put(f"/v1/admin/contributors/{uid}/select", headers=ADMIN)  # twice is harmless
    assert b.get("/v1/me/goal").json()["goal_hours"] == 40
    assert other.get("/v1/me/goal").json() == {"selected": False}
    assert b.send("PUT", f"/v1/admin/contributors/{uid}/select").status_code == 403  # not something a driver can do
    assert client.put("/v1/admin/contributors/nobody/select", headers=ADMIN).status_code == 404
    client.delete(f"/v1/admin/contributors/{uid}/select", headers=ADMIN)
    assert b.get("/v1/me/goal").json() == {"selected": False}
    actions = [a["action"] for a in client.get(f"/v1/admin/audit?target={uid}", headers=ADMIN).json()]
    assert actions.count("driver.selected") == 1 and actions.count("driver.unselected") == 1


def test_counts_moving_time_this_month_only(client, Session, today):
    today(2026, 12, 16)
    b, dev = paired(client)
    uid = choose(client, Session)
    send(client, dev, driven("2026-11-30", 9), driven("2026-12-01", 6, online=20), driven("2026-12-10", 5), driven("2026-12-16", 1))
    g = b.get("/v1/me/goal").json()
    assert g["seconds"] == 12 * H and g["days_left"] == 16
    assert g["status"] == "behind" and g["needed_seconds"] == 28 * H
    assert g["needed_per_day_seconds"] == 29 * H / 16  # today's hour is part of today's share
    assert [m["reached_on"] for m in g["milestones"]] == ["2026-12-10", None, None, None]
    assert g["past_months"][0] == {"month": "2026-11", "seconds": 9 * H, "reached": False} and len(g["past_months"]) == 3
    row = next(r for r in client.get("/v1/admin/contributors", headers=ADMIN).json() if r["user_id"] == uid)
    assert row["select_goal"] == {"seconds": 12 * H, "goal_hours": 40}


@pytest.mark.parametrize("day,hours,status", [
    (1, 0, "on_pace"), (16, 20, "on_pace"), (16, 19, "behind"), (30, 37, "behind"),
    (30, 20, "next_month"), (31, 39.99, "on_pace"), (31, 40, "reached")])
def test_status(client, Session, today, day, hours, status):
    today(2026, 12, day)
    b, dev = paired(client)
    choose(client, Session)
    left, days = hours, []
    for d in range(1, 11):
        if left > 0:
            days.append(driven(f"2026-12-{d:02d}", min(left, 4)))
            left -= 4
    send(client, dev, *days)
    assert b.get("/v1/me/goal").json()["status"] == status


def test_week_streak_ignores_the_unfinished_week(client, Session, today):
    today(2026, 12, 16)  # a Wednesday
    b, dev = paired(client)
    choose(client, Session)
    # Weeks of Nov 23 (short), Nov 30 and Dec 7 (both met), Dec 14 (under way)
    send(client, dev, driven("2026-11-24", 9), driven("2026-12-02", 10), driven("2026-12-13", 10), driven("2026-12-14", 4))
    assert b.get("/v1/me/goal").json()["week"] == {"seconds": 4 * H, "goal_seconds": 10 * H, "streak": 2}
    send(client, dev, driven("2026-12-15", 6))
    assert b.get("/v1/me/goal").json()["week"]["streak"] == 3


def test_every_camera_counts_even_a_removed_one(client, Session, today):
    today(2026, 12, 16)
    b, dev = paired(client)
    choose(client, Session)
    send(client, dev, driven("2026-12-15", 3))
    b.send("DELETE", f"/v1/me/devices/{b.get('/v1/me/devices').json()['devices'][0]['device_id']}")
    assert b.get("/v1/me/goal").json()["seconds"] == 3 * H


def test_new_select_driver_has_no_past_months(client, Session, today):
    today(2026, 12, 16)
    b, _ = paired(client)
    choose(client, Session, since=datetime(2026, 12, 3))
    g = b.get("/v1/me/goal").json()
    assert g["past_months"] == [] and g["counted_at"] is None and g["seconds"] == 0


def test_month_ends_at_local_midnight(client, Session, today):
    today(2027, 1, 1, 4, 59)  # 11:59 PM on December 31 in Georgia
    b, dev = paired(client)
    choose(client, Session)
    r = send(client, dev, driven("2026-12-31", 3)).json()
    assert r["timezone"] == "America/New_York" and r["max_stop_s"] == 300
    g = b.get("/v1/me/goal").json()
    assert g["month"] == "2026-12" and g["seconds"] == 3 * H and g["days_left"] == 1
    today(2027, 1, 1, 5, 0)
    g = b.get("/v1/me/goal").json()
    assert g["month"] == "2027-01" and g["seconds"] == 0 and g["past_months"][0]["seconds"] == 3 * H


@pytest.mark.parametrize("version,outdated", [(None, True), ("0.9.0", True), ("0.15.9", True), ("junk", True),
                                              ("0.16.0", False), ("1.0.0", False)])
def test_says_when_a_camera_still_leaves_out_red_lights(client, Session, version, outdated):
    b, _ = paired(client)
    uid = choose(client, Session)
    with Session() as db:
        db.query(goals.Device).filter_by(contributor_id=uid).one().software_version = version
        db.commit()
    assert b.get("/v1/me/goal").json()["camera_outdated"] is outdated
