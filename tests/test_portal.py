from tests.conftest import make_buyer
from tests.test_taskings import make_agency


def test_portal_is_served_with_strict_headers(client):
    r = client.get("/portal", follow_redirects=False)
    assert r.status_code == 308 and r.headers["location"] == "/portal/"
    r = client.get("/portal/")
    assert r.status_code == 200 and "Agency portal" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
    assert r.headers["x-frame-options"] == "DENY"
    for asset in ("agency.js", "common.js", "portal.css", "driver/", "driver/driver.js", "admin/", "admin/admin.js"):
        a = client.get(f"/portal/{asset}")
        assert a.status_code == 200 and "content-security-policy" in a.headers, asset
    assert "Driver portal" in client.get("/portal/driver/").text
    assert "Operator console" in client.get("/portal/admin/").text
    assert "content-security-policy" not in client.get("/health").headers  # API responses untouched


def test_agency_me(client):
    h, _, _ = make_agency(client)
    me = client.get("/v1/agency/me", headers=h).json()
    assert me["jurisdiction"] == "TX" and "law_enforcement" in me["approved_purposes"]
    assert me["alert_settings"]["webhook_secret_set"] is True
    assert "webhook_secret" not in me["alert_settings"]  # never re-shown
    assert "stolen_vehicle" in me["tasking_options"]["reasons"]
    repo, _ = make_buyer(client, email="repo2@example.com")
    assert client.get("/v1/agency/me", headers=repo).status_code == 403
    assert client.get("/v1/agency/me").status_code == 401


def test_list_purchases_shows_only_own_and_no_location(client):
    from tests.conftest import make_contributor, report
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="LIST1")
    a, _ = make_buyer(client, email="a@example.com")
    b, _ = make_buyer(client, email="b@example.com")
    r = client.post("/v1/purchases", headers=a, json={"plate": "LIST1", "purpose": "vehicle_repossession",
                                                      "case_reference": "CASE-1", "idempotency_key": "idem-list-1"})
    assert r.status_code == 201, r.text
    rows = client.get("/v1/purchases", headers=a).json()
    assert [p["plate"] for p in rows] == ["LIST1"]
    assert "sighting" not in rows[0] and "lat" not in rows[0]
    assert client.get("/v1/purchases", headers=b).json() == []
