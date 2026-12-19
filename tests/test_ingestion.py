import pytest

from datetime import datetime, timedelta, timezone

from tests.conftest import make_contributor, report


def test_plate_normalization_and_invalid_plate(client):
    c, _ = make_contributor(client, "a@example.com")
    assert report(client, c, plate="ab-c 12")["result"] == "accepted"
    r = report(client, c, plate="!", minutes_ago=1, lat=31)
    assert r["result"] == "rejected"


def test_dedupe_same_contributor_nearby(client):
    c, _ = make_contributor(client, "a@example.com")
    first = report(client, c, minutes_ago=5)
    dup = report(client, c, minutes_ago=3, lat=30.2673)
    assert first["result"] == "accepted" and dup["result"] == "duplicate"
    assert dup["sighting_id"] == first["sighting_id"]


def test_other_contributor_same_place_is_not_duplicate(client):
    c1, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    assert report(client, c1)["result"] == "accepted"
    assert report(client, c2)["result"] == "accepted"


def test_client_report_id_idempotent(client):
    c, _ = make_contributor(client, "a@example.com")
    a = report(client, c, client_report_id="dev-1")
    b = report(client, c, client_report_id="dev-1", plate="ZZZ999", lat=35)
    assert b["result"] == "duplicate" and b["sighting_id"] == a["sighting_id"]


def test_rejects_future_old_and_bad_coords(client):
    c, _ = make_contributor(client, "a@example.com")
    assert report(client, c, minutes_ago=-60)["result"] == "rejected"
    assert report(client, c, minutes_ago=60 * 24 * 10)["result"] == "rejected"
    assert report(client, c, lat=0, lon=0)["result"] == "rejected"
    assert report(client, c, lat=95)["result"] == "rejected"


@pytest.mark.parametrize("code,lat,lon", [
    ("ME", 43.6591, -70.2568),   # Portland
    ("NH", 43.2081, -71.5376),   # Concord
    ("AR", 34.7465, -92.2896),   # Little Rock
])
def test_blocked_states_reject_collection(client, code, lat, lon):
    c, _ = make_contributor(client, "a@example.com")
    r = report(client, c, lat=lat, lon=lon)
    assert r["result"] == "rejected" and f"not permitted in {code}" in r["reason"]


def test_georgia_collection_allowed(client):
    c, _ = make_contributor(client, "a@example.com")
    r = report(client, c, plate="GA1", lat=33.5124, lon=-82.0807)  # Grovetown, GA
    assert r["result"] == "accepted"


def test_border_buffer_around_blocked_state(client):
    c, _ = make_contributor(client, "a@example.com")
    near = report(client, c, plate="NEAR1", lat=42.735, lon=-71.2)          # in MA, ~0.7 km from NH
    assert near["result"] == "rejected" and "of NH" in near["reason"]
    far = report(client, c, plate="FAR1", lat=42.70, lon=-71.2, minutes_ago=30)  # in MA, ~4.5 km from NH
    assert far["result"] == "accepted"


def test_state_comes_from_gps_not_device(client, Session):
    from app.models import Sighting
    c, _ = make_contributor(client, "a@example.com")
    lied = report(client, c, plate="LIE1", lat=43.6591, lon=-70.2568, jurisdiction="TX")  # Maine, claims TX
    assert lied["result"] == "rejected" and "ME" in lied["reason"]
    ok = report(client, c, plate="TRUE1", jurisdiction="ME")  # Austin, claims ME
    assert ok["result"] == "accepted"
    with Session() as db:
        assert db.get(Sighting, ok["sighting_id"]).jurisdiction == "TX"


def test_outside_us_rejected(client):
    c, _ = make_contributor(client, "a@example.com")
    r = report(client, c, lat=43.6532, lon=-79.3832)  # Toronto
    assert r["result"] == "rejected" and "outside" in r["reason"]


def test_impossible_speed_is_flagged_and_not_sold(client):
    from tests.conftest import ADMIN, buy, make_buyer
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="AAA111", minutes_ago=10, lat=30.2672, lon=-97.7431)  # Austin
    r = report(client, c, plate="BBB222", minutes_ago=5, lat=40.7128, lon=-74.0060)  # NYC 5 min later
    assert r["result"] == "flagged"
    b, _ = make_buyer(client)
    assert buy(client, b, plate="BBB222").status_code == 404
    flagged = client.get("/v1/admin/sightings/flagged", headers=ADMIN).json()
    assert [f["plate"] for f in flagged] == ["BBB222"]


def test_batch_mixed_results(client):
    c, _ = make_contributor(client, "a@example.com")
    now = datetime.now(timezone.utc)
    body = {"sightings": [
        {"plate": "GOOD1", "observed_at": now.isoformat(), "lat": 30.0, "lon": -97.0, "jurisdiction": "TX"},
        {"plate": "?", "observed_at": now.isoformat(), "lat": 30.0, "lon": -97.0, "jurisdiction": "TX"},
        {"plate": "GOOD2", "observed_at": (now - timedelta(minutes=1)).isoformat(), "lat": 30.0, "lon": -97.0,
         "jurisdiction": "TX"},
    ]}
    res = client.post("/v1/sightings", json=body, headers=c).json()
    assert [r["result"] for r in res] == ["accepted", "rejected", "accepted"]


def test_no_gps_lock_flag_is_stored_and_given_to_the_buyer(client):
    from tests.conftest import buy, make_buyer
    c, _ = make_contributor(client, "a@example.com")
    assert report(client, c, gps_locked=False, gps_fix_age_s=95.5)["result"] == "accepted"
    b, _ = make_buyer(client)
    p = buy(client, b).json()
    s = client.get(f"/v1/purchases/{p['purchase_id']}", headers=b).json()["sighting"]
    assert s["gps_locked"] is False and s["gps_fix_age_s"] == 95.5


def test_older_cameras_without_the_flag_count_as_locked(client):
    from tests.conftest import ADMIN
    c, _ = make_contributor(client, "a@example.com")
    assert report(client, c)["result"] == "accepted"
    [s] = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()
    assert s["gps_locked"] is True and s["gps_fix_age_s"] is None


def test_existing_database_gets_the_gps_lock_columns(tmp_path):
    from sqlalchemy import create_engine, inspect, text
    from app.db import init_db
    eng = create_engine(f"sqlite:///{tmp_path}/old.db")
    with eng.begin() as conn:  # a sightings table from before the GPS lock columns
        conn.execute(text("CREATE TABLE sightings (id VARCHAR(32) PRIMARY KEY, plate VARCHAR(16), lat FLOAT, lon FLOAT)"))
        conn.execute(text("INSERT INTO sightings (id, plate, lat, lon) VALUES ('x', 'ABC123', 30.2, -97.7)"))
    init_db(eng)
    init_db(eng)  # idempotent
    cols = {c["name"] for c in inspect(eng).get_columns("sightings")}
    assert {"gps_locked", "gps_fix_age_s"} <= cols
    with eng.connect() as conn:
        assert conn.execute(text("SELECT gps_locked FROM sightings")).scalar() in (1, True)
