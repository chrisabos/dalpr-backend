"""Cameras' daily miles and hours: stored by the larger value per day, checked, shown to the driver and staff."""
from datetime import timedelta

from app.metrics import local_today
from tests.conftest import ADMIN
from tests.test_accounts import PW, Browser, clock  # noqa: F401  (clock fixture)


def paired(client, email="miles@example.com"):
    b = Browser(client)
    b.post("/v1/signup/driver", {"email": email, "password": PW, "home_state": "SC"})
    start = client.post("/v1/pairing", json={"hardware_id": f"hw-{email}", "software_version": "0.8.0"}).json()
    assert b.post("/v1/me/devices/pair", {"code": start["code"], "name": "Car"}).status_code == 202
    key = client.post("/v1/pairing/poll", json={"poll_token": start["poll_token"]}).json()["api_key"]
    return b, {"X-API-Key": key}


def day(offset=0):
    return (local_today() - timedelta(days=offset)).isoformat()


def send(client, dev, *days):
    return client.post("/v1/device/metrics", headers=dev, json={"days": list(days)})


def test_camera_sends_daily_totals_and_driver_sees_them(client):
    b, dev = paired(client)
    today = {"day": day(), "meters": 16093.44, "online_s": 7200, "moving_s": 5400, "reading_s": 3600,
             "plates_confirmed": 40, "plates_saved": 30}
    r = send(client, dev, today, {"day": day(3), "meters": 1609.344, "online_s": 3600, "moving_s": 3600})
    assert r.status_code == 200 and r.json()["days"] == 2
    # A resend of an older, smaller value for today (a retry) doesn't lower anything.
    send(client, dev, {**today, "meters": 100.0, "online_s": 60})
    d = b.get("/v1/me/devices").json()["devices"][0]["metrics"]
    assert d["today"]["miles"] == 10.0 and d["today"]["hours_online"] == 2.0 and d["today"]["hours_moving"] == 1.5
    assert d["today"]["moving_share"] == 0.75 and d["today"]["plates_per_reading_hour"] == 30.0
    assert d["last_7_days"]["miles"] == 11.0 and d["last_7_days"]["hours_online"] == 3.0
    m = b.get("/v1/me/metrics").json()
    assert [x["day"] for x in m["daily"]] == [day(), day(3)] and m["all_time"]["hours_online"] == 3.0


def test_values_a_day_cannot_hold_are_refused_or_capped(client):
    _, dev = paired(client)
    assert send(client, dev, {"day": day(), "meters": 0, "online_s": 90000}).status_code == 422
    assert send(client, dev, {"day": day(), "meters": 10_000_000, "online_s": 1}).status_code == 422
    # Moving longer than online is capped; days far in the past or future are ignored.
    r = send(client, dev, {"day": day(), "meters": 0, "online_s": 100, "moving_s": 500},
             {"day": day(400), "meters": 5, "online_s": 5}, {"day": day(-5), "meters": 5, "online_s": 5})
    assert r.json()["days"] == 1


def test_needs_a_camera_key(client):
    b, _ = paired(client)
    assert b.post("/v1/device/metrics", {"days": []}).status_code == 403
    assert client.post("/v1/device/metrics", json={"days": []}).status_code == 401


def test_registered_camera_key_is_told_to_pair_not_refused(client):
    # A camera set up with `device register` has its driver's key. 401/403 would make it stop uploading
    # plates too, so it gets 409 and keeps its sightings flowing.
    key = client.post("/v1/contributors", json={"email": "old-style@example.com"}).json()["api_key"]
    r = client.post("/v1/device/metrics", headers={"X-API-Key": key}, json={"days": []})
    assert r.status_code == 409 and "dalpr pair" in r.json()["detail"]


def test_staff_see_hours_and_moving_share_per_driver(client):
    _, dev = paired(client, "parked@example.com")
    send(client, dev, {"day": day(), "meters": 50, "online_s": 36000, "moving_s": 600})
    rows = {r["email"]: r for r in client.get("/v1/admin/contributors", headers=ADMIN).json()}
    w = rows["parked@example.com"]["last_7_days"]
    assert w["hours_online"] == 10.0 and w["moving_share"] == 0.02
    uid = rows["parked@example.com"]["user_id"]
    m = client.get(f"/v1/admin/contributors/{uid}/metrics", headers=ADMIN).json()
    assert m["daily"][0]["hours_online"] == 10.0 and list(m["by_device"].values())[0]["name"] == "Car"
