"""Phone-only camera setup: launch-state sign-up, camera check-in, portal-issued codes, setup links."""
import pytest

from app import accounts, portal_api
from app.config import settings
from tests.test_accounts import PW, Browser, clock  # noqa: F401  (clock: autouse TOTP clock)

HOME = "203.0.113.7"


@pytest.fixture
def ip(monkeypatch):
    """Who is calling: the address uvicorn would take from Caddy's X-Forwarded-For."""
    state = {"ip": HOME}
    monkeypatch.setattr(portal_api, "_caller_ip", lambda request: state["ip"])
    return state


def driver(client, email="setup@example.com"):
    b = Browser(client)
    r = b.post("/v1/signup/driver", {"email": email, "password": PW, "home_state": "SC"})
    assert r.status_code == 201, r.text
    return b


def checkin(client, hw="pi-serial-9", url="http://192.168.1.50/"):
    return client.post("/v1/setup/checkin", json={"hardware_id": hw, "setup_url": url, "software_version": "0.6.0"})


def test_signup_only_in_launch_states(client, monkeypatch):
    opts = client.get("/v1/signup/options").json()
    assert "SC" in opts["driver_states"] and "GA" in opts["driver_states"]
    assert "ME" not in opts["driver_states"]  # ME blocks collection
    r = Browser(client).post("/v1/signup/driver", {"email": "me@example.com", "password": PW, "home_state": "ME"})
    assert r.status_code == 422 and "isn't open" in r.text
    monkeypatch.setattr(settings, "launch_states", ("SC",))
    assert client.get("/v1/signup/options").json()["driver_states"] == ["SC"]
    assert Browser(client).post("/v1/signup/driver", {"email": "tx@example.com", "password": PW,
                                                      "home_state": "TX"}).status_code == 422
    assert Browser(client).post("/v1/signup/driver", {"email": "sc@example.com", "password": PW,
                                                      "home_state": "sc"}).status_code == 201


def test_pair_from_phone_on_home_wifi(client, ip):
    b = driver(client)
    assert checkin(client).json()["ok"]
    # The camera's own setup page must be on the home network.
    assert checkin(client, url="https://evil.example/").status_code == 422
    assert checkin(client, url="http://8.8.8.8/").status_code == 422
    assert checkin(client, url="http://192.168.1.50/x?y").status_code == 422
    assert checkin(client, hw="pi-local", url="http://dalpr.local:8080").status_code == 200

    r = b.post("/v1/me/devices/setup-code", {})
    assert r.status_code == 201, r.text
    got = r.json()
    assert len(got["code"]) == 9 and got["code"][4] == "-"
    urls = {c["setup_url"] for c in got["cameras"]}
    assert urls == {"http://192.168.1.50/", "http://dalpr.local:8080/"}

    # Someone on another connection doesn't see these cameras.
    ip["ip"] = "198.51.100.9"
    assert b.get("/v1/me/devices/nearby").json()["cameras"] == []
    ip["ip"] = HOME

    # The camera redeems the code the driver typed on its page.
    assert client.post("/v1/pairing/redeem", json={"code": "ZZZZ-ZZZZ", "hardware_id": "pi-serial-9"}).status_code == 404
    r = client.post("/v1/pairing/redeem", json={"code": got["code"].lower(), "hardware_id": "pi-serial-9",
                                                "software_version": "0.6.0", "name": "Civic"})
    assert r.status_code == 200, r.text
    paired = r.json()
    assert paired["api_key"].startswith("alpr_dev_") and paired["device_name"] == "Civic"
    # A code works once.
    assert client.post("/v1/pairing/redeem", json={"code": got["code"], "hardware_id": "x"}).status_code == 404
    devs = b.get("/v1/me/devices").json()["devices"]
    assert [d["name"] for d in devs] == ["Civic"] and devs[0]["software_version"] == "0.6.0"
    # A paired camera no longer shows up as one to set up.
    assert [c["setup_url"] for c in b.get("/v1/me/devices/nearby").json()["cameras"]] == ["http://dalpr.local:8080/"]
    # The key works for uploads.
    assert client.get("/v1/me/balance", headers={"X-API-Key": paired["api_key"]}).status_code == 200


def test_reflashed_camera_replaces_its_old_entry(client, ip):
    b = driver(client)
    keys = []
    for _ in range(2):
        code = b.post("/v1/me/devices/setup-code", {}).json()["code"]
        r = client.post("/v1/pairing/redeem", json={"code": code, "hardware_id": "pi-serial-7"})
        keys.append(r.json()["api_key"])
    devs = b.get("/v1/me/devices").json()["devices"]
    assert len(devs) == 1 and devs[0]["name"] == "Camera 1"  # keeps the old name
    assert client.get("/v1/me/balance", headers={"X-API-Key": keys[0]}).status_code == 401
    assert client.get("/v1/me/balance", headers={"X-API-Key": keys[1]}).status_code == 200
    # Another driver pairing the same hardware doesn't retire this driver's camera.
    other = driver(client, "other-setup@example.com")
    code = other.post("/v1/me/devices/setup-code", {}).json()["code"]
    client.post("/v1/pairing/redeem", json={"code": code, "hardware_id": "pi-serial-7"})
    assert client.get("/v1/me/balance", headers={"X-API-Key": keys[1]}).status_code == 200


def test_wrong_codes_on_camera_pages_are_rate_limited(client, ip, monkeypatch):
    monkeypatch.setattr(settings, "max_redeem_failures_per_hour", 2)
    b = driver(client)
    code = b.post("/v1/me/devices/setup-code", {}).json()["code"]
    for guess in ("AAAA-AAAA", "AAAA-AAAB"):
        assert client.post("/v1/pairing/redeem", json={"code": guess}).status_code == 404
    assert client.post("/v1/pairing/redeem", json={"code": code}).status_code == 429
    ip["ip"] = "198.51.100.20"
    assert client.post("/v1/pairing/redeem", json={"code": code}).status_code == 200


def test_setup_link_opens_a_paired_cameras_page(client, ip):
    b = driver(client)
    code = b.post("/v1/me/devices/setup-code", {}).json()["code"]
    key = client.post("/v1/pairing/redeem", json={"code": code, "hardware_id": "pi-serial-5"}).json()["api_key"]
    dev_id = b.get("/v1/me/devices").json()["devices"][0]["device_id"]
    # Not checked in from home yet.
    assert b.post(f"/v1/me/devices/{dev_id}/setup-link", {}).status_code == 409
    checkin(client, hw="pi-serial-5", url="http://192.168.1.77/")
    link = b.post(f"/v1/me/devices/{dev_id}/setup-link", {}).json()
    assert link["url"].startswith("http://192.168.1.77/?t=")
    token = link["url"].split("?t=")[1]
    cam = {"X-API-Key": key}
    assert client.post("/v1/device/setup-link/verify", headers=cam, json={"token": token}).json() == {"ok": True}
    assert client.post("/v1/device/setup-link/verify", headers=cam, json={"token": "nope"}).status_code == 404
    # Another camera can't use this camera's link.
    code2 = b.post("/v1/me/devices/setup-code", {}).json()["code"]
    key2 = client.post("/v1/pairing/redeem", json={"code": code2, "hardware_id": "pi-serial-6"}).json()["api_key"]
    assert client.post("/v1/device/setup-link/verify", headers={"X-API-Key": key2},
                       json={"token": token}).status_code == 404
    # A driver's portal session isn't a camera.
    assert b.post("/v1/device/setup-link/verify", {"token": token}).status_code == 403


def test_same_connection():
    assert accounts.same_connection("203.0.113.7", "203.0.113.7")
    assert not accounts.same_connection("203.0.113.7", "203.0.113.8")
    assert accounts.same_connection("2001:db8:1:2::10", "2001:db8:1:2:abcd::1")
    assert not accounts.same_connection("2001:db8:1:2::10", "2001:db8:1:3::10")
    assert not accounts.same_connection("203.0.113.7", "2001:db8::1")
    assert not accounts.same_connection("testclient", "testclient")
