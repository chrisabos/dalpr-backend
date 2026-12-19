"""Web portal sign-in, agency people, driver devices and pairing, operator console."""
import csv
import io
import time
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app import accounts, notify
from app.db import utcnow
from app.models import Account, WebSession
from tests.conftest import ADMIN, now_iso, AUSTIN_TX

BROWSER = {"X-Requested-With": "dalpr-portal"}
PW = "correct horse battery"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Authenticator codes depend on the time; each code() call moves the clock on one 30 s step so
    the same code is never reused by accident (replays are tested on purpose below)."""
    state = {"t": 1_900_000_000.0}

    class FakeTime:
        @staticmethod
        def time():
            return state["t"]
    monkeypatch.setattr(accounts, "time", FakeTime)
    return state


def code(clock, secret):
    clock["t"] += 30
    return accounts.totp_at(secret, int(clock["t"] // 30))


class Browser:
    """A portal user: cookies live in their own TestClient-like jar and every change carries CSRF."""
    def __init__(self, client):
        from fastapi.testclient import TestClient
        self.c = TestClient(client.app)  # its own cookie jar
        self.csrf = None

    def _h(self, extra=None):
        h = dict(BROWSER)
        if self.csrf:
            h["X-CSRF-Token"] = self.csrf
        h.update(extra or {})
        return h

    def get(self, path, **kw):
        return self.c.get(path, headers=self._h(), **kw)

    def send(self, method, path, json=None, headers=None):
        r = self.c.request(method, path, json=json, headers=self._h(headers))
        if r.headers.get("content-type", "").startswith("application/json"):
            body = r.json()
            if isinstance(body, dict) and body.get("csrf_token"):
                self.csrf = body["csrf_token"]
        return r

    def post(self, path, json=None, **kw):
        return self.send("POST", path, json, **kw)


def signin(client, clock, email, password=PW, secret=None):
    b = Browser(client)
    r = b.post("/v1/auth/login", {"email": email, "password": password})
    assert r.status_code == 200, r.text
    if r.json()["stage"] == "mfa_setup":
        s = b.post("/v1/auth/mfa/setup").json()["secret"]
        assert b.post("/v1/auth/mfa/enable", {"code": code(clock, s)}).json()["stage"] == "signed_in"
        b.secret = s
    elif r.json()["stage"] == "mfa":
        assert b.post("/v1/auth/mfa", {"code": code(clock, secret)}).status_code == 200
        b.secret = secret
    return b


def agency_signup(client, clock, email="chief@grovetown.example.gov"):
    b = Browser(client)
    r = b.post("/v1/signup/agency", {"organization_name": "Test PD", "organization_type": "police_department",
                                     "ori": "ga0000000", "jurisdiction": "tx", "name": "Chief Test",
                                     "email": email, "password": PW})
    assert r.status_code == 201, r.text
    assert r.json()["stage"] == "mfa_setup" and r.json()["organization"]["status"] == "pending"
    s = b.post("/v1/auth/mfa/setup").json()["secret"]
    assert b.post("/v1/auth/mfa/enable", {"code": code(clock, s)}).json()["stage"] == "signed_in"
    b.secret = s
    return b


def verify_agency(client, b):
    me = b.get("/v1/auth/me").json()
    buyers = client.get("/v1/admin/buyers", headers=ADMIN).json()
    uid = next(x["user_id"] for x in buyers if x["email"] == me["account"]["email"])
    assert client.post(f"/v1/admin/buyers/{uid}/verify", json={"approve": True}, headers=ADMIN).status_code == 200
    return uid


# ---------------------------------------------------------------- passwords and codes

def test_password_hash_and_totp_basics():
    h = accounts.hash_password("a long passphrase")
    assert h.startswith("scrypt$") and accounts.verify_password("a long passphrase", h)
    assert not accounts.verify_password("a long passphrasE", h)
    assert not accounts.verify_password("x", None)
    # RFC 6238 test vector (SHA-1, secret "12345678901234567890", T=59 s -> 94287082, last 6 digits)
    import base64
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert accounts.totp_at(secret, 59 // 30) == "287082"
    assert accounts._match_totp(secret, "287 082", None, now=59) == 1
    assert accounts._match_totp(secret, "287082", 1, now=59) is None  # replay
    with pytest.raises(Exception):
        accounts.check_password_rules("short")


# ---------------------------------------------------------------- drivers

def test_driver_signup_session_csrf_and_logout(client):
    b = Browser(client)
    assert client.post("/v1/signup/driver", json={"email": "d@example.com", "password": PW, "home_state": "SC"}).status_code == 400
    r = b.post("/v1/signup/driver", {"email": "D@example.com", "password": PW, "home_state": "SC", "name": "Dee"})
    assert r.status_code == 201, r.text
    assert r.json()["stage"] == "signed_in" and r.json()["portal"] == "/portal/driver/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert b.get("/v1/me/balance").json()["total_cents"] == 0
    assert b.get("/v1/me/profile").json()["payout_account_set"] is False
    # A change without the CSRF token is refused even with the cookie.
    assert b.c.put("/v1/me/payout-account", json={"payout_account_ref": "acct_1"}).status_code == 403
    assert b.send("PUT", "/v1/me/payout-account", {"payout_account_ref": "acct_1"}).status_code == 200
    # Drivers can't reach buyer, agency or admin endpoints.
    assert b.get("/v1/purchases").status_code == 403
    assert b.get("/v1/admin/overview").status_code == 403
    assert b.post("/v1/auth/logout").status_code == 200
    assert b.get("/v1/me/balance").status_code == 401
    # Same email twice is refused; weak passwords too.
    assert Browser(client).post("/v1/signup/driver", {"email": "d@example.com", "password": PW, "home_state": "SC"}).status_code == 409
    assert Browser(client).post("/v1/signup/driver", {"email": "e@example.com", "password": "short", "home_state": "SC"}).status_code == 422


def test_wrong_password_locks_account(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "portal_max_failed_logins", 3)
    Browser(client).post("/v1/signup/driver", {"email": "lock@example.com", "password": PW, "home_state": "SC"})
    b = Browser(client)
    for _ in range(3):
        assert b.post("/v1/auth/login", {"email": "lock@example.com", "password": "wrong password!"}).status_code == 401
    r = b.post("/v1/auth/login", {"email": "lock@example.com", "password": PW})
    assert r.status_code == 429  # locked, even with the right password
    assert b.post("/v1/auth/login", {"email": "nobody@example.com", "password": PW}).status_code == 401
    acts = [e["action"] for e in client.get("/v1/admin/audit", headers=ADMIN).json()]
    assert acts.count("account.login_failed") == 3


def test_idle_session_expires(client, Session):
    Browser(client)
    b = Browser(client)
    b.post("/v1/signup/driver", {"email": "idle@example.com", "password": PW, "home_state": "SC"})
    assert b.get("/v1/me/balance").status_code == 200
    with Session() as db:
        db.execute(update(WebSession).values(last_seen_at=utcnow() - timedelta(minutes=31)))
        db.commit()
    assert b.get("/v1/me/balance").status_code == 401


def test_driver_can_turn_on_optional_mfa(client, clock):
    b = Browser(client)
    b.post("/v1/signup/driver", {"email": "mfa@example.com", "password": PW, "home_state": "SC"})
    s = b.post("/v1/auth/mfa/setup").json()["secret"]
    assert b.get("/v1/auth/mfa/qr.svg").headers["content-type"].startswith("image/svg")
    assert b.post("/v1/auth/mfa/enable", {"code": "000000"}).status_code == 401
    assert b.post("/v1/auth/mfa/enable", {"code": code(clock, s)}).json()["account"]["mfa_enabled"] is True
    b2 = Browser(client)
    r = b2.post("/v1/auth/login", {"email": "mfa@example.com", "password": PW})
    assert r.json()["stage"] == "mfa"
    assert b2.get("/v1/me/balance").status_code == 401  # password alone isn't enough now
    good = code(clock, s)
    assert b2.post("/v1/auth/mfa", {"code": good}).json()["stage"] == "signed_in"
    assert b2.get("/v1/me/balance").status_code == 200
    b3 = Browser(client)
    b3.post("/v1/auth/login", {"email": "mfa@example.com", "password": PW})
    assert b3.post("/v1/auth/mfa", {"code": good}).status_code == 401  # replayed code


def test_forgot_password_link(client, clock):
    Browser(client).post("/v1/signup/driver", {"email": "f@example.com", "password": PW, "home_state": "SC"})
    b = Browser(client)
    assert b.post("/v1/auth/forgot", {"email": "f@example.com"}).status_code == 200
    assert b.post("/v1/auth/forgot", {"email": "missing@example.com"}).status_code == 200  # says nothing
    mails = notify.notifier.emails
    assert len(mails) == 1 and mails[0]["to"] == "f@example.com"
    token = mails[0]["body"].split("#reset=")[1].split()[0]
    assert b.post("/v1/auth/accept", {"token": token, "password": "a brand new passphrase"}).status_code == 200
    assert b.post("/v1/auth/accept", {"token": token, "password": "another new passphrase"}).status_code == 400
    assert Browser(client).post("/v1/auth/login", {"email": "f@example.com", "password": PW}).status_code == 401
    assert signin(client, clock, "f@example.com", "a brand new passphrase").get("/v1/me/balance").status_code == 200


# ---------------------------------------------------------------- device pairing

def test_pair_device_by_code_and_track_health(client, clock):
    b = Browser(client)
    b.post("/v1/signup/driver", {"email": "pair@example.com", "password": PW, "home_state": "SC"})
    start = client.post("/v1/pairing", json={"hardware_id": "pi-serial-1", "software_version": "0.5.1"}).json()
    assert len(start["code"]) == 9 and start["code"][4] == "-"
    poll = lambda: client.post("/v1/pairing/poll", json={"poll_token": start["poll_token"]})  # noqa: E731
    assert poll().json() == {"status": "pending"}
    assert b.post("/v1/me/devices/pair", {"code": "ZZZZ-ZZZZ"}).status_code == 404
    r = b.post("/v1/me/devices/pair", {"code": start["code"].lower().replace("-", " "), "name": "Truck"})
    assert r.status_code == 202, r.text
    assert b.get("/v1/me/devices").json()["waiting"][0]["name"] == "Truck"
    got = poll().json()
    assert got["status"] == "paired" and got["api_key"].startswith("alpr_dev_") and got["device_name"] == "Truck"
    assert poll().status_code == 404  # the key is handed out once
    # The device uploads with its own key; the driver sees its health.
    dev = {"X-API-Key": got["api_key"], "X-Device-Version": "0.5.2"}
    r = client.post("/v1/sightings", headers=dev, json={"sightings": [
        {"plate": "PAIR1", "observed_at": now_iso(2), "lat": AUSTIN_TX[0], "lon": AUSTIN_TX[1]}]})
    assert r.json()[0]["result"] == "accepted"
    d = b.get("/v1/me/devices").json()["devices"][0]
    assert d["name"] == "Truck" and d["software_version"] == "0.5.2" and d["uploads_today"] == 1
    assert d["last_state"] == "TX" and d["last_upload_at"]
    assert b.send("PATCH", f"/v1/me/devices/{d['device_id']}", {"name": "Van"}).json()["name"] == "Van"
    # A second driver can't touch it; revoking stops the key.
    other = Browser(client)
    other.post("/v1/signup/driver", {"email": "other@example.com", "password": PW, "home_state": "SC"})
    assert other.send("DELETE", f"/v1/me/devices/{d['device_id']}").status_code == 404
    b.c.cookies.clear()
    b2 = signin(client, clock, "pair@example.com")
    assert b2.send("DELETE", f"/v1/me/devices/{d['device_id']}").status_code == 200
    assert client.get("/v1/me/balance", headers=dev).status_code == 401


def test_wrong_pairing_codes_are_rate_limited(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "max_pair_failures_per_hour", 2)
    b = Browser(client)
    b.post("/v1/signup/driver", {"email": "guess@example.com", "password": PW, "home_state": "SC"})
    real = client.post("/v1/pairing", json={}).json()["code"]
    assert b.post("/v1/me/devices/pair", {"code": "AAAA-AAAA"}).status_code == 404
    assert b.post("/v1/me/devices/pair", {"code": "AAAA-AAAB"}).status_code == 404
    assert b.post("/v1/me/devices/pair", {"code": real}).status_code == 429


# ---------------------------------------------------------------- agencies

def test_agency_signup_needs_mfa_and_verification(client, clock):
    b = Browser(client)
    r = b.post("/v1/signup/agency", {"organization_name": "Repo Co", "organization_type": "repossession_agency",
                                     "ori": "X123", "jurisdiction": "TX", "name": "R", "email": "r@example.com",
                                     "password": PW})
    assert r.status_code == 422
    b = Browser(client)
    r = b.post("/v1/signup/agency", {"organization_name": "Test PD", "organization_type": "police_department",
                                     "ori": "tx1234567", "jurisdiction": "TX", "name": "Chief", "email": "c@pd.example.gov",
                                     "password": PW})
    assert r.json()["stage"] == "mfa_setup"
    assert b.get("/v1/agency/me").status_code == 401  # MFA first
    s = b.post("/v1/auth/mfa/setup").json()["secret"]
    b.post("/v1/auth/mfa/enable", {"code": code(clock, s)})
    assert b.get("/v1/agency/me").status_code == 403  # pending verification
    pending = client.get("/v1/admin/buyers", params={"status": "pending"}, headers=ADMIN).json()
    assert pending[0]["organization_name"] == "Test PD" and pending[0]["declared_purposes"] == ["law_enforcement"]
    verify_agency(client, b)
    assert b.get("/v1/agency/me").json()["organization_name"] == "Test PD"


def test_agency_admin_adds_officer_who_is_limited(client, clock):
    chief = agency_signup(client, clock)
    verify_agency(client, chief)
    assert chief.send("PUT", "/v1/agency/alert-settings",
                      {"webhook_url": "https://dispatch.example.gov/hook"}).status_code == 200
    r = chief.post("/v1/agency/users", {"email": "officer@pd.example.gov", "name": "Ofc. Lee", "role": "officer"})
    assert r.status_code == 201, r.text
    token = r.json()["invite_url"].split("#invite=")[1]
    assert notify.notifier.emails[-1]["to"] == "officer@pd.example.gov"
    assert Browser(client).post("/v1/auth/accept", {"token": token, "password": "patrol passphrase 1"}).status_code == 200
    ofc = signin(client, clock, "officer@pd.example.gov", "patrol passphrase 1")  # must set up MFA
    assert ofc.get("/v1/auth/me").json()["account"]["role"] == "officer"
    # Officers use the hotlist and lookups but can't manage the agency.
    t = ofc.post("/v1/taskings", {"plate": "OFC1", "reason": "stolen_vehicle", "case_reference": "PD-1"})
    assert t.status_code == 201, t.text
    assert ofc.send("PUT", "/v1/agency/alert-settings", {"alert_email": "x@pd.example.gov"}).status_code == 403
    assert ofc.get("/v1/agency/users").status_code == 403
    assert ofc.post("/v1/agency/api-key").status_code == 403
    assert ofc.get("/v1/agency/usage").json()["active_hotlist"] == 1
    # Every audit entry names the person.
    entry = next(e for e in client.get("/v1/admin/audit", headers=ADMIN).json() if e["action"] == "tasking.created")
    assert entry["detail"]["by_email"] == "officer@pd.example.gov"
    # The agency's audit export shows it, and neutralises spreadsheet formulas.
    chief.c.cookies.clear()
    chief = signin(client, clock, "chief@grovetown.example.gov", secret=chief.secret)
    rows = list(csv.DictReader(io.StringIO(chief.get("/v1/agency/audit", params={"format": "csv"}).text)))
    created = next(r for r in rows if r["action"] == "tasking.created")
    assert created["by_email"] == "officer@pd.example.gov" and created["case_reference"] == "PD-1"
    # Turning the officer off ends their sessions.
    users = chief.get("/v1/agency/users").json()
    oid = next(u["account_id"] for u in users if u["role"] == "officer")
    me_id = next(u["account_id"] for u in users if u["role"] == "agency_admin")
    assert chief.post(f"/v1/agency/users/{me_id}/deactivate").status_code == 409
    assert chief.post(f"/v1/agency/users/{oid}/deactivate").json()["active"] is False
    assert Browser(client).post("/v1/auth/login", {"email": "officer@pd.example.gov",
                                                   "password": "patrol passphrase 1"}).status_code == 401
    # An admin reset gives a new link that also clears the authenticator.
    assert chief.post(f"/v1/agency/users/{oid}/reactivate").json()["active"] is True
    link = chief.post(f"/v1/agency/users/{oid}/reset", {"clear_mfa": True}).json()["link"]
    assert "#reset=" in link
    # A new agency API key works for integrations; the agency's API key acts as its admin.
    key = chief.post("/v1/agency/api-key").json()["api_key"]
    assert client.get("/v1/agency/users", headers={"X-API-Key": key}).status_code == 200


def test_other_agencies_accounts_are_hidden(client, clock):
    a = agency_signup(client, clock, "a@pd-a.example.gov")
    verify_agency(client, a)
    b = agency_signup(client, clock, "b@pd-b.example.gov")
    verify_agency(client, b)
    bid = b.get("/v1/agency/users").json()[0]["account_id"]
    a2 = signin(client, clock, "a@pd-a.example.gov", secret=a.secret)
    assert a2.post(f"/v1/agency/users/{bid}/deactivate").status_code == 404


# ---------------------------------------------------------------- operator console

def test_staff_console_via_cli_invite(client, clock, Session):
    from app.cli import create_staff
    with Session() as db:
        out = create_staff(db, "ops@example.com", "Ops")
        db.commit()
    token = out.split("#invite=")[1].split()[0]
    assert Browser(client).post("/v1/auth/accept", {"token": token, "password": "staff passphrase 99"}).status_code == 200
    s = signin(client, clock, "ops@example.com", "staff passphrase 99")
    assert s.get("/v1/auth/me").json()["portal"] == "/portal/admin/"
    ov = s.get("/v1/admin/overview").json()
    assert set(ov) >= {"buyers_pending", "flagged_sightings", "drivers"}
    # Staff actions are recorded under the staff member.
    chief = agency_signup(client, clock)
    uid = next(x["user_id"] for x in s.get("/v1/admin/buyers").json() if x["email"] == "chief@grovetown.example.gov")
    assert s.post(f"/v1/admin/buyers/{uid}/verify", {"approve": True}).status_code == 200
    e = next(e for e in client.get("/v1/admin/audit", headers=ADMIN).json() if e["action"] == "buyer.verified")
    assert e["detail"]["by_email"] == "ops@example.com"
    assert s.post("/v1/admin/suppressions", {"plate": "safe 1", "reason": "court order"}).status_code == 201
    assert s.get("/v1/admin/suppressions").json()[0]["plate"] == "SAFE1"
    assert isinstance(s.get("/v1/admin/contributors").json(), list)
    assert isinstance(s.get("/v1/admin/purchases").json(), list)
    accts = s.get("/v1/admin/accounts").json()
    assert {a["role"] for a in accts} >= {"staff", "agency_admin"}
    me = next(a for a in accts if a["email"] == "ops@example.com")
    assert s.post(f"/v1/admin/accounts/{me['account_id']}/deactivate").status_code == 409
    r = s.post("/v1/admin/staff", {"email": "ops2@example.com", "name": "Two"})
    assert r.status_code == 201 and "#invite=" in r.json()["invite_url"]
    del chief


def test_admin_invites_first_agency_admin_for_api_buyer(client, clock):
    from tests.conftest import make_buyer
    _, uid = make_buyer(client, email="api-pd@example.gov", purposes=("law_enforcement",),
                        org_type="law_enforcement_agency")
    r = client.post(f"/v1/admin/buyers/{uid}/invite", json={"name": "Sgt. API"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    assert r.json()["account"]["email"] == "api-pd@example.gov" and r.json()["account"]["invite_pending"]
    token = r.json()["invite_url"].split("#invite=")[1]
    Browser(client).post("/v1/auth/accept", {"token": token, "password": "sergeant passphrase"})
    b = signin(client, clock, "api-pd@example.gov", "sergeant passphrase")
    assert b.get("/v1/agency/me").status_code == 200


def test_login_needs_browser_header(client):
    assert client.post("/v1/auth/login", json={"email": "a@b.c", "password": PW}).status_code == 400
    assert client.post("/v1/auth/accept", json={"token": "x", "password": PW}).status_code == 400
