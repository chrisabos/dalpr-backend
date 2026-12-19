"""The staging demo seed: fills the agency portal, keeps the ledger and audit chain intact, runs once."""
import pytest

from app import audit, demo, services
from app.models import BuyerProfile, Purchase, Sighting, Tasking, User


def test_seed_fills_agency(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(demo.settings, "photo_dir", str(tmp_path))
    with Session() as db:
        out = demo.seed(db, "chief@example.com")
        db.commit()
        assert "Grovetown" in out
        agency = db.query(User).filter_by(email=demo.AGENCY_EMAIL).one()
        assert db.get(BuyerProfile, agency.id).status.value == "verified"
        assert db.query(Tasking).filter_by(agency_id=agency.id).count() == len(demo.HOTLIST)
        assert db.query(Purchase).filter_by(buyer_id=agency.id).count() > 10
        assert db.query(Sighting).count() > 500
        assert all(s.jurisdiction == "GA" for s in db.query(Sighting))
        assert services.ledger_is_balanced(db)
        assert audit.verify_chain(db) == (True, None)
        with pytest.raises(demo.DemoError):
            demo.seed(db, "chief@example.com")


def test_seed_refuses_production(Session, monkeypatch):
    monkeypatch.setattr(demo.settings, "app_env", "production")
    monkeypatch.delenv("DALPR_STAGING", raising=False)
    with Session() as db, pytest.raises(demo.DemoError, match="production"):
        demo.seed(db, "chief@example.com")


def test_seed_driver_adds_filled_driver_portal(Session, tmp_path, monkeypatch):
    from app import accounts
    from app.models import Account
    monkeypatch.setattr(demo.settings, "photo_dir", str(tmp_path))
    with Session() as db:
        with pytest.raises(demo.DemoError, match="no sign-in"):
            demo.seed_driver(db, "chief@example.com")
        demo.seed(db, "chief@example.com")
        out = demo.seed_driver(db, "Chief@example.com")
        db.commit()
        assert "Driver portal added" in out
        acct = db.query(Account).filter_by(email="chief@example.com").one()
        role, uid = accounts.membership(acct, "driver")
        bal = services.contributor_balance(db, uid)
        assert bal["total_cents"] > 0 and bal["pending_cents"] > 0
        assert services.ledger_is_balanced(db)
        assert audit.verify_chain(db) == (True, None)
        with pytest.raises(demo.DemoError, match="already opens"):
            demo.seed_driver(db, "chief@example.com")
