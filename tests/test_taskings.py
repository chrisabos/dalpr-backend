import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from sqlalchemy import update

from app import notify
from app.db import utcnow
from app.models import Sighting, Tasking
from tests.conftest import ADMIN, OKLAHOMA_CITY, make_buyer, make_contributor, report

HOOK = "https://dispatch.example-pd.gov/alpr-hook"


def make_agency(client, email="pd@example.gov", jurisdiction="TX", webhook=HOOK, email_to="watch@example.gov"):
    h, uid = make_buyer(client, email=email, purposes=("law_enforcement",), jurisdiction=jurisdiction,
                        org_type="law_enforcement_agency")
    r = client.put("/v1/agency/alert-settings", headers=h, json={"webhook_url": webhook, "alert_email": email_to})
    assert r.status_code == 200, r.text
    return h, uid, r.json()["webhook_secret"]


def task(client, h, plate="WANTED1", reason="stolen_vehicle", **kw):
    return client.post("/v1/taskings", headers=h, json={"plate": plate, "reason": reason,
                                                         "case_reference": "PD-2026-0042", **kw})


def actions(client, **params):
    return [e["action"] for e in client.get("/v1/admin/audit", params=params, headers=ADMIN).json()]


def test_only_verified_police_can_task(client):
    repo, _ = make_buyer(client)
    assert task(client, repo).status_code == 403
    assert client.put("/v1/agency/alert-settings", headers=repo, json={"webhook_url": HOOK}).status_code == 403
    pending, _ = make_buyer(client, email="pd2@example.gov", verify=False, purposes=("law_enforcement",),
                            org_type="law_enforcement_agency")
    assert task(client, pending).status_code == 403
    c, _ = make_contributor(client, "c@example.com")
    assert task(client, c).status_code == 403


def test_tasking_validation(client):
    h, uid = make_buyer(client, email="pd@example.gov", purposes=("law_enforcement",), org_type="law_enforcement_agency")
    assert task(client, h).json()["error"] == "no_alert_destination"
    assert client.put("/v1/agency/alert-settings", headers=h,
                      json={"webhook_url": "http://insecure.example/x"}).status_code == 422
    client.put("/v1/agency/alert-settings", headers=h, json={"webhook_url": HOOK})
    assert task(client, h, reason="speeding").status_code == 422
    assert task(client, h, days=5).status_code == 422
    assert task(client, h, days=31).status_code == 422
    r = task(client, h)
    assert r.status_code == 201
    t = r.json()
    assert t["status"] == "active" and t["plate"] == "WANTED1"
    assert abs((utcnow() + timedelta(days=14)) - __import__("datetime").datetime.fromisoformat(t["expires_at"])) < timedelta(minutes=1)
    assert task(client, h).json()["tasking_id"] == t["tasking_id"]  # same plate + case = same tasking
    assert {"tasking.denied", "tasking.created"} <= set(actions(client, actor_id=uid))


def test_match_alerts_agency_and_contributor_sees_nothing(client):
    h, uid, secret = make_agency(client)
    tid = task(client, h).json()["tasking_id"]
    c, _ = make_contributor(client, "c@example.com")
    wanted = report(client, c, plate="WANTED-1")
    normal = report(client, c, plate="OTHER1", lat=30.4, minutes_ago=30)
    assert set(wanted) == set(normal) and wanted["result"] == normal["result"] == "accepted"
    assert wanted["reason"] is None

    hooks = notify.notifier.webhooks
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["url"] == HOOK and hook["payload"]["tasking_id"] == tid
    assert hook["payload"]["sighting"]["lat"] == pytest.approx(30.2672)
    body = json.dumps(hook["payload"], separators=(",", ":"), default=str).encode()
    assert hook["signature"] == "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert len(notify.notifier.emails) == 1 and "WANTED1" in notify.notifier.emails[0]["subject"]

    view = client.get(f"/v1/taskings/{tid}", headers=h).json()
    assert view["match_count"] == 1 and view["latest_sighting"]["lat"] == pytest.approx(30.2672)
    assert {"tasking.matched", "alert.delivered"} <= set(actions(client, target="WANTED1"))


def test_cooldown_and_latest_only(client, Session):
    h, _, _ = make_agency(client)
    tid = task(client, h).json()["tasking_id"]
    c1, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    report(client, c1, plate="WANTED1", minutes_ago=3)
    report(client, c2, plate="WANTED1", lat=30.28, minutes_ago=2)  # within cooldown: no new alert
    assert len(notify.notifier.webhooks) == 1
    with Session() as db:
        db.execute(update(Tasking).values(last_alert_at=utcnow() - timedelta(minutes=20)))
        db.commit()
    report(client, c2, plate="WANTED1", lat=30.29, minutes_ago=1)
    assert len(notify.notifier.webhooks) == 2
    view = client.get(f"/v1/taskings/{tid}", headers=h).json()
    assert view["match_count"] == 2
    assert view["latest_sighting"]["lat"] == pytest.approx(30.29)
    assert "sightings" not in view  # never a trail


def test_expired_and_cancelled_taskings_do_not_match(client, Session):
    h, _, _ = make_agency(client)
    t1 = task(client, h, plate="EXP1").json()["tasking_id"]
    t2 = task(client, h, plate="CAN1").json()["tasking_id"]
    with Session() as db:
        db.execute(update(Tasking).where(Tasking.id == t1).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    assert client.delete(f"/v1/taskings/{t2}", headers=h).json()["status"] == "cancelled"
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="EXP1")
    report(client, c, plate="CAN1", lat=30.4, minutes_ago=30)
    assert notify.notifier.webhooks == []
    assert client.get(f"/v1/taskings/{t1}", headers=h).json()["status"] == "expired"
    assert client.get("/v1/taskings", headers=h).json() == []


def test_sighting_before_tasking_does_not_alert(client):
    h, _, _ = make_agency(client)
    task(client, h)
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="WANTED1", minutes_ago=120)  # late upload of an old drive
    assert notify.notifier.webhooks == []


def test_suppressed_and_flagged_sightings_do_not_alert(client):
    h, _, _ = make_agency(client)
    task(client, h, plate="SUPP1")
    task(client, h, plate="FLAG1")
    client.post("/v1/admin/suppressions", headers=ADMIN, json={"plate": "SUPP1", "reason": "protective order"})
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="SUPP1")
    report(client, c, plate="ZZZ1", minutes_ago=3, lat=30.2672, lon=-97.7431)
    assert report(client, c, plate="FLAG1", minutes_ago=2, lat=40.7128, lon=-74.0060)["result"] == "flagged"
    assert notify.notifier.webhooks == []


def test_optional_bonus_looks_like_ordinary_earning(client, monkeypatch):
    from app.config import settings
    h, _, _ = make_agency(client)
    task(client, h)
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="WANTED1")
    assert client.get("/v1/me/balance", headers=c).json()["total_cents"] == 0  # off by default

    monkeypatch.setattr(settings, "tasking_bonus_cents", 250)
    task(client, h, plate="WANTED2")
    report(client, c, plate="WANTED2", lat=30.4, minutes_ago=1)
    assert client.get("/v1/me/balance", headers=c).json()["total_cents"] == 250
    earnings = client.get("/v1/me/earnings", headers=c).json()
    assert [e["kind"] for e in earnings] == ["earning"]
    assert client.get("/v1/admin/finance", headers=ADMIN).json()["ledger_balanced"]


def test_state_restricts_reasons_sources_and_duration(client, test_rules):
    test_rules["OK"]["tasking_reasons"] = ["amber_alert", "silver_alert"]
    test_rules["TX"] = {"tasking_sources": ["agency_entry"], "tasking_max_days": 10}
    ok_pd, _, _ = make_agency(client, email="okpd@example.gov", jurisdiction="OK")
    assert task(client, ok_pd).status_code == 403                       # stolen_vehicle not allowed in OK
    assert task(client, ok_pd, plate="AMBER1", reason="amber_alert").status_code == 201
    tx_pd, _, _ = make_agency(client)
    assert task(client, tx_pd, source="ncic").status_code == 403          # source not allowed in TX
    assert task(client, tx_pd, days=14).status_code == 403                # TX max 10 days
    assert task(client, tx_pd, days=10).status_code == 201
    # A TX agency's stolen_vehicle tasking isn't matched on a sighting captured in OK
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="WANTED1", lat=OKLAHOMA_CITY[0], lon=OKLAHOMA_CITY[1])
    assert notify.notifier.webhooks == []
    assert "tasking.match_suppressed" in actions(client, target="WANTED1")


def test_state_can_block_taskings_entirely_and_custom_hook(client, test_rules, monkeypatch):
    from app import jurisdiction
    monkeypatch.setattr(jurisdiction, "_tasking_checks", {})
    test_rules["OK"]["tasking_allowed"] = False
    ok_pd, _, _ = make_agency(client, email="okpd@example.gov", jurisdiction="OK")
    assert task(client, ok_pd, reason="amber_alert").json()["error"] == "jurisdiction_denied"

    @jurisdiction.register_tasking_check("TX")
    def warrant_number(ctx):
        if ctx["stage"] == "create" and ctx["reason"] == "felony_warrant":
            return "TX requires warrant taskings to come from the state hotlist"
    tx_pd, _, _ = make_agency(client)
    assert task(client, tx_pd, reason="felony_warrant").status_code == 403
    assert task(client, tx_pd, reason="felony_warrant", source="state_hotlist").status_code == 403
    assert task(client, tx_pd, reason="stolen_vehicle").status_code == 201


def test_webhook_retry_then_fail_email_sent_once(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "alert_max_attempts", 3)
    h, _, _ = make_agency(client)
    task(client, h)
    notify.notifier.fail_webhooks = True
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="WANTED1")                      # attempt 1 (background)
    assert client.post("/v1/admin/alerts/deliver", headers=ADMIN).json()["retry"] == 1   # attempt 2
    assert client.post("/v1/admin/alerts/deliver", headers=ADMIN).json()["failed"] == 1  # attempt 3
    assert len(notify.notifier.emails) == 1
    assert "alert.failed" in actions(client, target="WANTED1")


def test_purged_sighting_leaves_no_location(client, Session):
    h, _, _ = make_agency(client)
    tid = task(client, h).json()["tasking_id"]
    notify.notifier.fail_webhooks = True
    c, _ = make_contributor(client, "c@example.com")
    report(client, c, plate="WANTED1")
    with Session() as db:
        db.execute(update(Sighting).values(observed_at=utcnow() - timedelta(days=22)))
        db.commit()
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    notify.notifier.fail_webhooks = False
    assert client.post("/v1/admin/alerts/deliver", headers=ADMIN).json()["undeliverable"] == 1
    assert client.get(f"/v1/taskings/{tid}", headers=h).json()["latest_sighting"] is None
