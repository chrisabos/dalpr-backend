from datetime import timedelta

from sqlalchemy import select, update

from app import services
from app.db import utcnow
from app.models import LedgerEntry, Sighting
from tests.conftest import bypass_append_only, restore_append_only, ADMIN, OKLAHOMA_CITY, buy, make_buyer, make_contributor, report


def test_jurisdiction_purpose_restriction(client):
    """OK (test rules) only allows law_enforcement / stolen_vehicle_recovery."""
    c, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    report(client, c2, lat=OKLAHOMA_CITY[0], lon=OKLAHOMA_CITY[1])
    report(client, c, lat=30.5, minutes_ago=60)
    b, _ = make_buyer(client)
    r = buy(client, b)
    assert r.status_code == 201
    # The newer OK sighting is skipped for this purpose; the latest sellable one (TX) is sold.
    rep = client.get(f"/v1/purchases/{r.json()['purchase_id']}", headers=b).json()
    assert rep["sighting"]["jurisdiction"] == "TX"


def test_custom_jurisdiction_check(client, monkeypatch):
    from app import jurisdiction
    monkeypatch.setattr(jurisdiction, "_checks", {})

    @jurisdiction.register_check("TX")
    def need_warrant(ctx):
        if ctx["purpose"] == "law_enforcement" and not str(ctx.get("case_reference", "")).startswith("W-"):
            return "warrant number required"

    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client, purposes=("law_enforcement",))
    assert buy(client, b, purpose="law_enforcement").status_code == 404
    ok = client.post("/v1/purchases", headers=b, json={"plate": "ABC123", "purpose": "law_enforcement",
                                                        "case_reference": "W-2026-1", "idempotency_key": "k-warrant-1"})
    assert ok.status_code == 201


def test_lookback_window_limits_history(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c)["sighting_id"]
    with Session() as db:
        db.execute(update(Sighting).where(Sighting.id == sid).values(observed_at=utcnow() - timedelta(days=45)))
        db.commit()
    b, _ = make_buyer(client)
    assert buy(client, b).status_code == 404


def test_retention_purge_by_jurisdiction(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    tx = report(client, c)["sighting_id"]
    ok_ = report(client, c2, lat=OKLAHOMA_CITY[0], lon=OKLAHOMA_CITY[1])["sighting_id"]
    b, _ = make_buyer(client)
    pid = buy(client, b).json()["purchase_id"]
    with Session() as db:  # age both by 17 days: past OK's 14-day limit, within default 21
        db.execute(update(Sighting).values(observed_at=utcnow() - timedelta(days=17)))
        db.commit()
    res = client.post("/v1/admin/retention/purge", headers=ADMIN).json()
    assert res["deleted_by_jurisdiction"] == {"OK": 1}
    with Session() as db:
        assert db.get(Sighting, ok_) is None and db.get(Sighting, tx) is not None
        # Ledger survives purge
        assert db.execute(select(LedgerEntry).where(LedgerEntry.purchase_id == pid)).first() is not None


def test_purchase_report_after_purge_hides_locations(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c)
    b, _ = make_buyer(client)
    pid = buy(client, b).json()["purchase_id"]
    with Session() as db:
        db.execute(update(Sighting).values(observed_at=utcnow() - timedelta(days=200)))
        db.commit()
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    rep = client.get(f"/v1/purchases/{pid}", headers=b).json()
    assert rep["sighting"] is None and rep["purged"] is True


def test_payout_after_hold_period(client, Session):
    c, cid = make_contributor(client, "a@example.com")
    for i in range(30):
        report(client, c, plate=f"P{i:04d}", lat=30 + i * 0.01, minutes_ago=60 - i)
    b, _ = make_buyer(client)
    for i in range(30):
        assert buy(client, b, plate=f"P{i:04d}", key=f"key-{i:06d}").status_code == 201
    assert client.post("/v1/me/payouts", headers=c).json()["error"] == "no_payout_account"
    client.put("/v1/me/payout-account", json={"payout_account_ref": "acct_test123"}, headers=c)
    assert client.post("/v1/me/payouts", headers=c).json()["error"] == "below_minimum"  # all held
    with Session() as db:
        bypass_append_only(db, "ledger_entries")  # simulate the hold period passing
        db.execute(update(LedgerEntry).values(available_at=utcnow() - timedelta(seconds=1)))
        restore_append_only(db, "ledger_entries")
        db.commit()
    bal = client.get("/v1/me/balance", headers=c).json()
    r = client.post("/v1/me/payouts", headers=c)
    assert r.status_code == 201 and r.json()["amount_cents"] == bal["available_cents"] > 0
    assert client.get("/v1/me/balance", headers=c).json()["total_cents"] == 0
    assert client.get("/v1/admin/finance", headers=ADMIN).json()["ledger_balanced"]


def test_daily_purchase_limit(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "max_purchases_per_buyer_per_day", 1)
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="ONE1")
    report(client, c, plate="TWO2", lat=30.5, minutes_ago=30)
    b, _ = make_buyer(client)
    assert buy(client, b, plate="ONE1", key="k-limit-0001").status_code == 201
    assert buy(client, b, plate="TWO2", key="k-limit-0002").status_code == 429


def test_sighting_past_jurisdiction_retention_not_sold_before_purge(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c, lat=OKLAHOMA_CITY[0], lon=OKLAHOMA_CITY[1])["sighting_id"]
    with Session() as db:  # 15 days: inside the 21-day lookback, past OK's 14-day retention
        db.execute(update(Sighting).where(Sighting.id == sid).values(observed_at=utcnow() - timedelta(days=15)))
        db.commit()
    b, _ = make_buyer(client, purposes=("law_enforcement",))
    assert buy(client, b, purpose="law_enforcement").status_code == 404


def test_default_retention_is_21_days(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    old = report(client, c)["sighting_id"]
    keep = report(client, c, plate="KEEP1", lat=31)["sighting_id"]
    with Session() as db:
        db.execute(update(Sighting).where(Sighting.id == old).values(observed_at=utcnow() - timedelta(days=22)))
        db.execute(update(Sighting).where(Sighting.id == keep).values(observed_at=utcnow() - timedelta(days=20)))
        db.commit()
    assert client.post("/v1/admin/retention/purge", headers=ADMIN).json()["deleted_by_jurisdiction"] == {"TX": 1}
