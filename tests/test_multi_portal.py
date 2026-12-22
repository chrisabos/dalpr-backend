"""One sign-in, several portals: the home page, the shared sign-in page, and accounts linked to more
than one of the agency portal, the driver portal and the operator console."""
from app import accounts
from app.auth import hash_key, new_api_key
from app.models import Role, User
from tests.conftest import ADMIN
from tests.test_accounts import PW, Browser, agency_signup, clock, code, signin, verify_agency  # noqa: F401


def make_driver(Session, email, password=PW):
    """A driver account made directly, so these tests don't depend on the driver sign-up form."""
    with Session() as db:
        u = User(email=email, role=Role.contributor, api_key_hash=hash_key(new_api_key()))
        db.add(u)
        db.flush()
        a = accounts.create_account(db, email=email, role=accounts.PortalRole.driver, user_id=u.id, password=password)
        db.commit()
        return a.id, u.id


def portals(b):
    return {p["portal"]: p for p in b.get("/v1/auth/me").json()["account"]["portals"]}


def test_home_and_signin_pages_are_served_with_strict_headers(client):
    r = client.get("/")
    assert r.status_code == 200 and "Distributed ALPR" in r.text and "/signin/" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert client.get("/site.css").headers["content-type"].startswith("text/css")
    s = client.get("/signin/")
    assert s.status_code == 200 and "/portal/common.js" in s.text and "signin.js" in s.text
    assert "script-src 'self'" in s.headers["content-security-policy"]
    assert client.get("/signin/signin.js").status_code == 200
    assert client.get("/signin", follow_redirects=False).headers["location"] == "/signin/"
    assert client.get("/health").json() == {"ok": True, "staging": False}


def test_transparency_page_is_served_and_matches_the_published_limits(client):
    from app.config import Settings

    r = client.get("/transparency/")
    assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert client.get("/transparency", follow_redirects=False).headers["location"] == "/transparency/"
    assert 'href="/transparency/"' in client.get("/").text
    s, text = Settings(), " ".join(r.text.split())
    assert f"{s.default_retention_days} days, then deleted" in text
    assert f"stop collecting at {s.training_max_images:,} images" in text
    assert f"for {s.tasking_min_days} to {s.tasking_max_days} days" in text
    assert f"once every {s.tasking_alert_cooldown_minutes} minutes" in text


def test_single_portal_account_lists_one_portal(client, clock, Session):
    make_driver(Session, "solo@example.com")
    b = signin(client, clock, "solo@example.com")
    me = b.get("/v1/auth/me").json()
    assert [p["portal"] for p in me["account"]["portals"]] == ["driver"]
    assert me["portal"] == "/portal/driver/"


def test_agency_adds_existing_driver_who_then_opens_both_portals(client, clock, Session):
    _, driver_uid = make_driver(Session, "both@example.com")
    chief = agency_signup(client, clock)
    agency_id = verify_agency(client, chief)

    d = signin(client, clock, "both@example.com")
    r = chief.post("/v1/agency/users", {"email": "both@example.com", "role": "officer"})
    assert r.status_code == 201, r.text
    assert r.json()["invite_url"] is None and r.json()["linked_existing"] is True
    assert r.json()["account"]["role"] == "officer"
    # Agency roles need an authenticator app, so the driver's open session ended.
    assert d.get("/v1/auth/me").status_code == 401

    d = signin(client, clock, "both@example.com")  # now walks through authenticator setup
    p = portals(d)
    assert set(p) == {"driver", "agency"} and p["agency"]["role"] == "officer"
    assert d.get("/v1/auth/me").json()["organization"]["organization_name"] == "Test PD"
    # The same cookie acts as the driver for driver endpoints and as the agency for agency ones.
    assert d.get("/v1/me/devices").status_code == 200
    assert d.get("/v1/me/profile").json()["email"] == "both@example.com"
    assert d.get("/v1/agency/me").status_code == 200
    assert d.get("/v1/agency/users").status_code == 403  # officers can't manage people
    # A driver-only endpoint never sees the agency, and vice versa.
    with Session() as db:
        assert db.get(User, driver_uid).role == Role.contributor
    # Admin-only endpoints stay closed.
    assert d.get("/v1/admin/overview").status_code == 403

    rows = chief.get("/v1/agency/users").json()
    row = next(x for x in rows if x["email"] == "both@example.com")
    assert row["other_portals"] is True and "portals" not in row and row["role"] == "officer"
    # Reset is refused (their sign-in isn't only the agency's); removing takes away just the agency.
    assert chief.post(f"/v1/agency/users/{row['account_id']}/reset", {"clear_mfa": True}).status_code == 409
    r = chief.post(f"/v1/agency/users/{row['account_id']}/deactivate")
    assert r.status_code == 200 and r.json()["removed"] is True
    assert all(x["email"] != "both@example.com" for x in chief.get("/v1/agency/users").json())

    d = signin(client, clock, "both@example.com", secret=d.secret)
    assert set(portals(d)) == {"driver"}
    assert d.get("/v1/agency/me").status_code == 403
    assert d.get("/v1/me/devices").status_code == 200
    assert agency_id


def test_agency_cannot_add_someone_from_another_agency(client, clock):
    chief = agency_signup(client, clock)
    verify_agency(client, chief)
    other = agency_signup(client, clock, email="chief@other.example.gov")
    verify_agency(client, other)
    r = chief.post("/v1/agency/users", {"email": "chief@other.example.gov", "role": "officer"})
    assert r.status_code == 409


def test_operator_links_and_unlinks_portals(client, clock, Session):
    acct_id, _ = make_driver(Session, "staffer@example.com")
    # Operator console for a driver.
    r = client.post(f"/v1/admin/accounts/{acct_id}/portals", json={"portal": "admin"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    assert {p["portal"] for p in r.json()["portals"]} == {"driver", "admin"}
    assert r.json()["mfa_required"] is True
    assert client.post(f"/v1/admin/accounts/{acct_id}/portals", json={"portal": "admin"}, headers=ADMIN).status_code == 409

    s = signin(client, clock, "staffer@example.com")
    assert s.get("/v1/admin/overview").status_code == 200
    assert s.get("/v1/me/devices").status_code == 200

    # The console's account list shows every portal and filters by any of them.
    staff = client.get("/v1/admin/accounts?role=staff", headers=ADMIN).json()
    assert any(a["email"] == "staffer@example.com" for a in staff)

    # Removing the driver portal (its first) leaves the console.
    r = client.delete(f"/v1/admin/accounts/{acct_id}/portals/driver", headers=ADMIN)
    assert r.status_code == 200 and [p["portal"] for p in r.json()["portals"]] == ["admin"]
    assert r.json()["role"] == "staff"
    # The last portal can't be removed.
    assert client.delete(f"/v1/admin/accounts/{acct_id}/portals/admin", headers=ADMIN).status_code == 409


def test_operator_gives_an_agency_admin_a_driver_portal(client, clock):
    chief = agency_signup(client, clock)
    verify_agency(client, chief)
    acct_id = chief.get("/v1/auth/me").json()["account"]["account_id"]
    r = client.post(f"/v1/admin/accounts/{acct_id}/portals", json={"portal": "driver"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    chief = signin(client, clock, "chief@grovetown.example.gov", secret=chief.secret)
    assert set(portals(chief)) == {"agency", "driver"}
    assert chief.get("/v1/agency/users").status_code == 200  # still the agency's administrator
    assert chief.get("/v1/me/profile").json()["email"] == "chief@grovetown.example.gov"
    assert chief.get("/v1/me/devices").json()["devices"] == []


def test_operator_links_existing_account_as_agency_admin(client, clock, Session):
    acct_id, _ = make_driver(Session, "newchief@example.com")
    chief = agency_signup(client, clock)
    agency_id = verify_agency(client, chief)
    r = client.post(f"/v1/admin/buyers/{agency_id}/invite", json={"email": "newchief@example.com"}, headers=ADMIN)
    assert r.status_code == 201 and r.json()["invite_url"] is None
    b = signin(client, clock, "newchief@example.com")
    assert b.get("/v1/agency/users").status_code == 200


def test_operator_links_staff_to_their_existing_driver_record(client, clock, Session):
    # A driver record from `python -m device register --email` has no sign-in. When staff with the same
    # email get the driver portal, it opens that record (and its cameras), not a new empty one.
    with Session() as db:
        u = User(email="owner@example.com", role=Role.contributor, api_key_hash=hash_key(new_api_key()))
        db.add(u)
        db.flush()
        driver_uid = u.id
        a = accounts.create_account(db, email="owner@example.com", role=accounts.PortalRole.staff, user_id=None,
                                    password=PW)
        db.commit()
        acct_id = a.id
    r = client.post(f"/v1/admin/accounts/{acct_id}/portals", json={"portal": "driver"}, headers=ADMIN)
    assert r.status_code == 201, r.text
    with Session() as db:
        acct = db.get(accounts.Account, acct_id)
        assert accounts.membership(acct, "driver") == (accounts.PortalRole.driver, driver_uid)
        assert db.query(User).filter(User.role == Role.contributor).count() == 1
