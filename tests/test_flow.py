from sqlalchemy import update

from app.models import AuditLog
from tests.conftest import bypass_append_only, restore_append_only, ADMIN, buy, make_buyer, make_contributor, report


def test_sells_only_latest_sighting_and_pays_its_reporter(client):
    c1, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    assert report(client, c1, plate="abc-123", minutes_ago=60)["result"] == "accepted"
    latest = report(client, c1, plate="ABC123", minutes_ago=5, lat=30.30)
    assert latest["result"] == "accepted"
    assert report(client, c2, plate="ABC 123", minutes_ago=10, lat=30.31)["result"] == "accepted"

    b, _ = make_buyer(client)
    avail = client.get("/v1/plates/ABC123/availability", params={"purpose": "vehicle_repossession"}, headers=b).json()
    assert avail == {"plate": "ABC123", "available": True, "price_cents": 800, "lookback_days": 21}

    r = buy(client, b)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["price_cents"] == 800

    # Exactly one location delivered: the most recent one, never the trail.
    rep = client.get(f"/v1/purchases/{p['purchase_id']}", headers=b).json()
    assert rep["sighting"]["lat"] == 30.30 and rep["purged"] is False
    assert "sightings" not in rep

    # Flat $10: platform max($3, 40%) = $4; the whole $6 goes to the reporter of the sold sighting.
    assert client.get("/v1/me/balance", headers=c1).json()["total_cents"] == 600
    assert client.get("/v1/me/balance", headers=c2).json()["total_cents"] == 0
    assert client.get("/v1/me/balance", headers=c1).json()["available_cents"] == 0  # hold period

    fin = client.get("/v1/admin/finance", headers=ADMIN).json()
    assert fin["gross_sales_cents"] == 800 and fin["platform_revenue_cents"] == 200
    assert fin["contributor_liability_cents"] == 600 and fin["ledger_balanced"]

    # Idempotent retry does not double charge
    assert buy(client, b).json()["purchase_id"] == p["purchase_id"]
    # A new lookup with nothing newer is refused, not charged again
    again = buy(client, b, key="idem-key-0002")
    assert again.status_code == 409 and again.json()["error"] == "no_new_sighting"
    assert client.get("/v1/admin/finance", headers=ADMIN).json()["gross_sales_cents"] == 800

    # A newer sighting from c2 can be bought, and c2 is paid for it
    report(client, c2, plate="ABC123", minutes_ago=1, lat=30.40)
    third = buy(client, b, key="idem-key-0003")
    assert third.status_code == 201
    assert client.get(f"/v1/purchases/{third.json()['purchase_id']}", headers=b).json()["sighting"]["lat"] == 30.40
    assert client.get("/v1/me/balance", headers=c2).json()["total_cents"] == 600


def test_contributor_cannot_see_buyer_identity(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, buyer_id = make_buyer(client)
    buy(client, b)
    earnings = client.get("/v1/me/earnings", headers=c).json()
    assert earnings and all(set(e) == {"amount_cents", "kind", "created_at", "available_at"} for e in earnings)
    assert buyer_id not in str(earnings)


def test_unverified_buyer_cannot_query_or_buy(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client, verify=False)
    assert buy(client, b).status_code == 403
    assert client.get("/v1/plates/ABC123/availability", params={"purpose": "vehicle_repossession"},
                      headers=b).status_code == 403


def test_purpose_must_be_approved(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client)
    r = buy(client, b, purpose="insurance_claim")
    assert r.status_code == 403 and r.json()["error"] == "purpose_not_approved"


def test_cannot_approve_undeclared_purpose(client):
    _, uid = make_buyer(client, verify=False)
    r = client.post(f"/v1/admin/buyers/{uid}/verify", headers=ADMIN,
                    json={"approve": True, "approved_purposes": ["law_enforcement"]})
    assert r.status_code == 422


def test_suspended_buyer_blocked(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, uid = make_buyer(client)
    client.post(f"/v1/admin/buyers/{uid}/suspend", headers=ADMIN)
    assert buy(client, b).status_code == 403


def test_role_separation(client):
    c, _ = make_contributor(client, "a@example.com")
    b, _ = make_buyer(client)
    assert buy(client, c).status_code == 403  # contributors can't buy
    assert client.post("/v1/sightings", headers=b, json={"sightings": [
        {"plate": "X1", "observed_at": "2026-12-01T00:00:00Z", "lat": 1, "lon": 1, "jurisdiction": "TX"}]}).status_code == 403
    assert client.get("/v1/admin/audit", headers=b).status_code == 403


def test_suppressed_plate_looks_like_no_data_but_is_audited(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    client.post("/v1/admin/suppressions", headers=ADMIN, json={"plate": "abc123", "reason": "protective order"})
    b, _ = make_buyer(client)
    r = buy(client, b)
    assert r.status_code == 404 and r.json()["error"] == "no_data"
    log = client.get("/v1/admin/audit", params={"target": "ABC123"}, headers=ADMIN).json()
    denied = [e for e in log if e["action"] == "purchase.denied"]
    assert denied and denied[0]["detail"]["reason"] == "suppressed"


def test_no_charge_when_nothing_to_sell(client):
    b, _ = make_buyer(client)
    assert buy(client, b, plate="NOPE1").status_code == 404
    assert client.get("/v1/admin/finance", headers=ADMIN).json()["gross_sales_cents"] == 0


def test_payment_failure_creates_no_purchase(client):
    from app import payments
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client)
    payments.provider.fail_next_charge = True
    assert buy(client, b).status_code == 402
    assert client.get("/v1/admin/finance", headers=ADMIN).json()["purchases"] == 0


def test_refund_reverses_ledger(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client)
    pid = buy(client, b).json()["purchase_id"]
    assert client.post(f"/v1/admin/purchases/{pid}/refund", json={"reason": "duplicate"}, headers=ADMIN).status_code == 200
    fin = client.get("/v1/admin/finance", headers=ADMIN).json()
    assert fin["gross_sales_cents"] == 0 and fin["platform_revenue_cents"] == 0 and fin["ledger_balanced"]
    assert client.get("/v1/me/balance", headers=c).json()["total_cents"] == 0


def test_audit_chain_detects_tampering(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client)
    buy(client, b)
    assert client.get("/v1/admin/audit/verify", headers=ADMIN).json() == {"ok": True, "first_bad_seq": None}
    tamper = update(AuditLog).where(AuditLog.action == "purchase.completed").values(detail={"purpose": "edited"})
    with Session() as db:
        if db.bind.dialect.name == "postgresql":  # the app's own connection can't edit the log
            import pytest
            from sqlalchemy.exc import DBAPIError
            with pytest.raises(DBAPIError, match="append-only"):
                db.execute(tamper)
            db.rollback()
        bypass_append_only(db, "audit_log")  # simulate someone with owner rights editing it anyway
        db.execute(tamper)
        restore_append_only(db, "audit_log")
        db.commit()
    res = client.get("/v1/admin/audit/verify", headers=ADMIN).json()
    assert res["ok"] is False and res["first_bad_seq"] is not None


def test_every_purchase_and_view_is_audited(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, buyer_id = make_buyer(client)
    client.get("/v1/plates/ABC123/availability", params={"purpose": "vehicle_repossession"}, headers=b)
    pid = buy(client, b).json()["purchase_id"]
    client.get(f"/v1/purchases/{pid}", headers=b)
    actions = [e["action"] for e in client.get("/v1/admin/audit", params={"actor_id": buyer_id}, headers=ADMIN).json()]
    assert {"plate.availability", "purchase.completed", "purchase.viewed"} <= set(actions)
    done = next(e for e in client.get("/v1/admin/audit", params={"actor_id": buyer_id}, headers=ADMIN).json()
                if e["action"] == "purchase.completed")
    assert done["detail"]["case_reference"] == "CASE-42" and done["detail"]["purpose"] == "vehicle_repossession"


def test_lookups_are_free_unless_switched_on(client, monkeypatch):
    from app import payments
    from app.config import Settings, settings
    monkeypatch.delenv("LOOKUPS_FREE")
    assert Settings().lookups_free  # the default, whatever PRICE_CENTS says
    monkeypatch.setattr(settings, "lookups_free", True)
    payments.provider.fail_next_charge = True  # a free lookup must not reach the payment provider
    try:
        c, _ = make_contributor(client, "a@example.com")
        report(client, c)
        b, _ = make_buyer(client)
        avail = client.get("/v1/plates/ABC123/availability", params={"purpose": "vehicle_repossession"}, headers=b).json()
        assert avail["available"] and avail["price_cents"] == 0
        r = buy(client, b)
        assert r.status_code == 201 and r.json()["price_cents"] == 0
        pid = r.json()["purchase_id"]
        assert client.get(f"/v1/purchases/{pid}", headers=b).json()["sighting"]
        assert client.get("/v1/me/balance", headers=c).json()["total_cents"] == 0
        assert client.post(f"/v1/admin/purchases/{pid}/refund", json={"reason": "mistake"}, headers=ADMIN).status_code == 200
        fin = client.get("/v1/admin/finance", headers=ADMIN).json()
        assert fin["gross_sales_cents"] == 0 and fin["ledger_balanced"]
    finally:
        payments.provider.fail_next_charge = False
