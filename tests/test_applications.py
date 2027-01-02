"""Driver applications: the public form, staff filters and decisions, and the limit on drivers with cameras."""
import pytest

from app import applications
from app.config import settings
from tests.conftest import ADMIN
from tests.test_accounts import PW, Browser, clock  # noqa: F401

LIST = "/v1/admin/driver-applications"


@pytest.fixture(autouse=True)
def closed_signup(monkeypatch):
    monkeypatch.setattr(settings, "driver_signup_open", False)
    applications._recent.clear()


def apply(client, email="a@example.com", **kw):
    body = {"name": "Ann Lee", "email": email, "city": "Columbia", "state": "SC", "hours_per_week": 12,
            "driving": "commute", "adult": True, **kw}
    return Browser(client).post("/v1/driver-applications", body)


def listed(client, **params):
    r = client.get(LIST, params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def app_id(client, email="a@example.com"):
    return next(a["id"] for a in listed(client)["applications"] if a["email"] == email)


def decide(client, email, what, body=None):
    return client.post(f"{LIST}/{app_id(client, email)}/{what}", json=body, headers=ADMIN)


def limit(client, n):
    assert client.put("/v1/admin/driver-places", json={"limit": n}, headers=ADMIN).status_code == 200


def join(client, email):
    """Approve, set a password from the link, and sign in."""
    url = decide(client, email, "approve").json()["invite_url"]
    b = Browser(client)
    assert b.post("/v1/auth/accept", {"token": url.split("#invite=")[1], "password": PW}).status_code == 200
    r = b.post("/v1/auth/login", {"email": email, "password": PW})
    b.csrf = r.json()["csrf_token"]
    return b


def pair(client, b, hw="hw-0001"):
    r = b.post("/v1/me/devices/setup-code")
    if r.status_code != 201:
        return r
    return client.post("/v1/pairing/redeem", json={"code": r.json()["code"], "hardware_id": hw})


def test_page_is_served_with_strict_headers(client):
    r = client.get("/drive/")
    assert r.status_code == 200 and "apply-form" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert client.get("/drive/drive.js").status_code == 200


def test_an_account_needs_an_application(client):
    assert Browser(client).post("/v1/signup/driver", {"email": "x@example.com", "password": PW, "home_state": "SC"}).status_code == 403
    assert client.post("/v1/contributors", json={"email": "x@example.com"}).status_code == 403


@pytest.mark.parametrize("bad", [{"state": "ME"}, {"hours_per_week": 0}, {"hours_per_week": 169}, {"adult": False},
                                 {"email": "nope"}, {"city": "  ,, "}, {"driving": "racing"}, {"name": "   "}])
def test_bad_answers_are_refused(client, bad):
    assert apply(client, **bad).status_code == 422
    assert listed(client)["applications"] == []


def test_filter_by_city_and_hours(client):
    apply(client, "a@example.com", city=" columbia, sc ", hours_per_week=5)
    apply(client, "b@example.com", city="COLUMBIA", hours_per_week=30)
    apply(client, "c@example.com", city="Aiken", hours_per_week=40)
    r = listed(client, status="new")
    assert [(c["name"], c["count"]) for c in r["cities"]] == [("Columbia, SC", 2), ("Aiken, SC", 1)]
    assert [a["email"][0] for a in r["applications"]] == ["c", "b", "a"]  # most driving first
    key = r["cities"][0]["key"]
    assert [a["email"][0] for a in listed(client, city=key, min_hours=10)["applications"]] == ["b"]
    assert listed(client, status="approved")["applications"] == []
    assert client.get("/v1/admin/overview", headers=ADMIN).json()["driver_applications_new"] == 3


def test_applying_again_updates_until_decided(client):
    apply(client, hours_per_week=5)
    assert apply(client, "A@example.com", hours_per_week=25).status_code == 202
    assert [a["hours_per_week"] for a in listed(client)["applications"]] == [25]
    decide(client, "a@example.com", "status", {"status": "declined"})
    assert apply(client, hours_per_week=90).status_code == 202  # the same answer, so it gives nothing away
    assert [(a["hours_per_week"], a["status"]) for a in listed(client)["applications"]] == [(25, "declined")]


def test_too_many_from_one_address(client, monkeypatch):
    monkeypatch.setattr(settings, "max_applications_per_hour", 2)
    assert [apply(client, f"{i}@example.com").status_code for i in range(3)] == [202, 202, 429]


def test_only_staff_see_and_decide(client):
    apply(client)
    b = join(client, "a@example.com")
    assert b.get(LIST).status_code == 403
    assert b.send("PUT", "/v1/admin/driver-places", {"limit": 5}).status_code == 403
    assert client.get(LIST).status_code == 401


def test_approve_then_pair(client):
    apply(client)
    b = join(client, "a@example.com")
    a = listed(client)["applications"][0]
    assert a["status"] == "approved" and not a["invite_pending"] and a["cameras"] == 0
    assert pair(client, b).status_code == 200
    r = listed(client)
    assert r["applications"][0]["cameras"] == 1 and r["places"] == {"limit": None, "used": 1, "with_camera": 1}
    assert decide(client, "a@example.com", "approve").status_code == 409
    assert decide(client, "a@example.com", "link").status_code == 409  # has a password already


def test_new_link_replaces_the_old_one(client):
    apply(client)
    old = decide(client, "a@example.com", "approve").json()["invite_url"]
    new = decide(client, "a@example.com", "link").json()["invite_url"]
    accept = lambda u: Browser(client).post("/v1/auth/accept", {"token": u.split("#invite=")[1], "password": PW}).status_code  # noqa: E731
    assert (accept(old), accept(new)) == (400, 200)


def test_limit_stops_approvals_and_taking_a_place_back_frees_it(client):
    limit(client, 1)
    apply(client)
    apply(client, "b@example.com")
    a = join(client, "a@example.com")
    dev = pair(client, a).json()["api_key"]
    assert decide(client, "b@example.com", "approve").status_code == 409
    with_key = lambda: client.get("/v1/me/balance", headers={"X-API-Key": dev}).status_code  # noqa: E731
    assert with_key() == 200
    assert decide(client, "a@example.com", "status", {"status": "waitlist"}).status_code == 200
    assert with_key() == 401                                    # the camera stopped
    assert pair(client, a, "hw-0002").status_code == 403        # and can't be added back
    assert decide(client, "b@example.com", "approve").status_code == 200
    assert listed(client)["places"]["used"] == 1
    assert decide(client, "a@example.com", "approve").status_code == 409  # full again
    limit(client, None)
    r = decide(client, "a@example.com", "approve")
    assert r.status_code == 200 and r.json()["invite_url"] is None  # already has a password


def test_limit_holds_for_drivers_from_before_applications(client, monkeypatch):
    monkeypatch.setattr(settings, "driver_signup_open", True)
    old, late = Browser(client), Browser(client)
    for b, email in ((old, "old@example.com"), (late, "late@example.com")):
        r = b.post("/v1/signup/driver", {"email": email, "password": PW, "home_state": "SC"})
        b.csrf = r.json()["csrf_token"]
    assert pair(client, old).status_code == 200
    limit(client, 1)
    assert pair(client, late, "hw-0002").status_code == 409
    assert late.post("/v1/me/devices/pair", {"code": "ABCDEFGH"}).status_code == 409
    assert pair(client, old).status_code == 200  # a driver with a place can set their camera up again


def test_approving_someone_who_already_has_an_account(client):
    r = Browser(client).post("/v1/signup/agency", {
        "organization_name": "Aiken PD", "organization_type": "police_department", "ori": "SC0020100", "jurisdiction": "SC",
        "name": "Chief", "email": "chief@example.com", "password": PW})
    assert r.status_code == 201
    apply(client, "chief@example.com")
    assert decide(client, "chief@example.com", "approve").json()["invite_url"] is None
    acct = next(a for a in client.get("/v1/admin/accounts", headers=ADMIN).json() if a["email"] == "chief@example.com")
    assert {p["portal"] for p in acct["portals"]} == {"agency", "driver"}


def test_delete_leaves_no_personal_details_in_the_audit_log(client):
    apply(client)
    i = app_id(client)
    decide(client, "a@example.com", "status", {"status": "declined"})
    assert client.delete(f"{LIST}/{i}", headers=ADMIN).status_code == 200
    assert listed(client)["applications"] == []
    log = client.get(f"/v1/admin/audit?target={i}", headers=ADMIN)
    assert len(log.json()) == 2 and "example.com" not in log.text and "Ann" not in log.text
    apply(client, "b@example.com")
    decide(client, "b@example.com", "approve")
    assert client.delete(f"{LIST}/{app_id(client, 'b@example.com')}", headers=ADMIN).status_code == 409


def test_pages_dont_tell_drivers_to_build_a_camera(client):
    for page in ("/", "/drive/", "/portal/driver/", "/portal/driver/driver.js"):
        text = client.get(page).text
        for words in ("BUILD.md", "build guide", "Build your own", "parts list", "Imager", "reflash"):
            assert words not in text, (page, words)
