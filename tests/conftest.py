import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["ADMIN_API_KEY"] = "test-admin"
# Made-up business numbers for the tests (not the production values, which live only on the server).
for _k, _v in {"LOOKUPS_FREE": "0", "PRICE_CENTS": "800", "PLATFORM_MIN_FEE_CENTS": "100", "PLATFORM_TAKE_RATE_BPS": "2500",
               "EARNINGS_HOLD_DAYS": "10", "MIN_PAYOUT_CENTS": "500", "MAX_SPEED_KMH": "300",
               "MAX_REPORTS_PER_HOUR": "1000", "MAX_PURCHASES_PER_DAY": "40"}.items():
    os.environ.setdefault(_k, _v)

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app import auth, payments  # noqa: E402
from app.db import Base  # noqa: E402
from app.main import app  # noqa: E402

ADMIN = {"X-API-Key": "test-admin"}


@pytest.fixture
def engine():
    from app import models  # noqa: F401
    pg = os.environ.get("TEST_POSTGRES_URL")
    if pg:  # run the suite against real Postgres, including the append-only triggers
        from app.db import init_db
        eng = create_engine(pg)
        Base.metadata.drop_all(eng)
        init_db(eng)
        yield eng
        eng.dispose()
        return
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng


@pytest.fixture
def Session(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@pytest.fixture
def client(Session, monkeypatch):
    def _get_db():
        db = Session()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
    app.dependency_overrides[auth.get_db] = _get_db
    app.dependency_overrides[auth.get_session_factory] = lambda: Session
    monkeypatch.setattr(payments, "provider", payments.FakeProvider())
    from app import notify
    monkeypatch.setattr(notify, "notifier", notify.RecordingNotifier())
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def now_iso(minutes_ago=0):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def make_contributor(client, email):
    r = client.post("/v1/contributors", json={"email": email})
    assert r.status_code == 201, r.text
    return {"X-API-Key": r.json()["api_key"]}, r.json()["user_id"]


def make_buyer(client, email="repo@example.com", verify=True, purposes=("vehicle_repossession",), jurisdiction="TX",
               org_type="repossession_agency"):
    r = client.post("/v1/buyers", json={
        "email": email, "organization_name": "Acme Recovery", "organization_type": org_type,
        "license_number": "LIC-1", "jurisdiction": jurisdiction, "declared_purposes": list(purposes)})
    assert r.status_code == 201, r.text
    uid = r.json()["user_id"]
    if verify:
        v = client.post(f"/v1/admin/buyers/{uid}/verify", json={"approve": True}, headers=ADMIN)
        assert v.status_code == 200, v.text
    return {"X-API-Key": r.json()["api_key"]}, uid


AUSTIN_TX = (30.2672, -97.7431)
OKLAHOMA_CITY = (35.4676, -97.5164)  # "OK" gets stricter test rules below
PORTLAND_ME = (43.6591, -70.2568)


@pytest.fixture(autouse=True)
def test_rules(monkeypatch):
    """Shipped default rules plus a stricter OK entry used to exercise per-state behaviour."""
    import json
    import pathlib

    from app.config import settings
    rules = json.loads((pathlib.Path(__file__).parent.parent / "jurisdiction_rules.example.json").read_text())
    rules["OK"] = {"retention_days": 14, "allowed_purposes": ["law_enforcement", "stolen_vehicle_recovery"]}
    monkeypatch.setattr(settings, "jurisdiction_rules", rules)
    return rules


@pytest.fixture(autouse=True)
def photo_dir(tmp_path, monkeypatch):
    from app.config import settings
    d = tmp_path / "photos"
    monkeypatch.setattr(settings, "photo_dir", str(d))
    return d


@pytest.fixture(autouse=True)
def training_dir(tmp_path, monkeypatch):
    from app.config import settings
    d = tmp_path / "training"
    monkeypatch.setattr(settings, "training_dir", str(d))
    return d


def jpeg(tag: bytes = b"x", size: int = 0) -> bytes:
    """A real 320x192 JPEG whose colour depends on ``tag``. ``size`` > 0 gives junk of that length
    that only passes the cheap SOI/EOI check (for the size-limit test)."""
    if size:
        return b"\xff\xd8\xff\xe0" + tag * (size // max(len(tag), 1)) + b"\xff\xd9"
    import cv2
    import numpy as np
    img = np.zeros((192, 320, 3), np.uint8)
    img[:] = [sum(tag) % 256, len(tag) * 40 % 256, 90]
    cv2.rectangle(img, (110, 120), (210, 150), (255, 255, 255), -1)  # a "plate"
    return cv2.imencode(".jpg", img)[1].tobytes()


def served(data: bytes) -> bytes:
    """What the server stores and serves for an uploaded photo: face-checked and re-encoded."""
    from app.photos import clean
    return clean(data, lossless=True)[0]


def report(client, headers, plate="ABC123", lat=AUSTIN_TX[0], lon=AUSTIN_TX[1], minutes_ago=5, **kw):
    body = {"plate": plate, "observed_at": now_iso(minutes_ago), "lat": lat, "lon": lon, **kw}
    r = client.post("/v1/sightings", json={"sightings": [body]}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()[0]


def buy(client, headers, plate="ABC123", purpose="vehicle_repossession", key="idem-key-0001"):
    return client.post("/v1/purchases", headers=headers, json={
        "plate": plate, "purpose": purpose, "case_reference": "CASE-42", "idempotency_key": key})


def bypass_append_only(db, table):
    """On Postgres, audit_log / ledger_entries reject UPDATE (sql/postgres_hardening.sql). Tests that
    deliberately rewrite those rows (to simulate tampering or time passing) disable the trigger for
    this transaction only, as a database owner could. No-op on SQLite."""
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy import text
        db.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER USER"))
        return True
    return False


def restore_append_only(db, table):
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy import text
        db.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER USER"))
