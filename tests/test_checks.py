"""Reads under 95% confidence are marked for a person to check, and nothing about them is held back."""
import pytest

from app.config import settings
from tests.conftest import ADMIN, buy, jpeg, make_buyer, make_contributor, report

URL = "/v1/admin/sightings/to-check"


def to_check(client):
    r = client.get(URL, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["total"] == len(r.json()["sightings"])
    assert client.get("/v1/admin/overview", headers=ADMIN).json()["sightings_to_check"] == r.json()["total"]
    return [s["plate"] for s in r.json()["sightings"]]


def review(client, sid, accept):
    assert client.post(f"/v1/admin/sightings/{sid}/review", headers=ADMIN, json={"accept": accept}).status_code == 200


@pytest.fixture
def driver(client):
    return make_contributor(client, "driver@example.com")[0]


def test_only_reads_under_95_percent_are_marked_newest_first(client, driver):
    for plate, conf in [("LOW940", 0.94), ("EDGE95", 0.95), ("SURE99", 0.99), ("ALM949", 0.9499), ("LOW500", 0.5)]:
        assert report(client, driver, plate=plate, confidence=conf)["result"] == "accepted"
    report(client, driver, plate="NOCONF")       # not from a camera: no confidence to judge
    assert to_check(client) == ["LOW500", "ALM949", "LOW940"]
    recent = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()
    assert {s["plate"] for s in recent if s["needs_check"]} == {"LOW500", "ALM949", "LOW940"}


def test_accepting_or_rejecting_takes_the_mark_off(client, driver):
    ids = {p: report(client, driver, plate=p, confidence=0.9)["sighting_id"] for p in ("RIGHT1", "WRONG1", "LATER1")}
    review(client, ids["RIGHT1"], True)
    review(client, ids["WRONG1"], False)
    assert to_check(client) == ["LATER1"]
    status = {s["plate"]: s["status"] for s in client.get("/v1/admin/sightings/recent", headers=ADMIN).json()}
    assert status == {"RIGHT1": "accepted", "WRONG1": "rejected", "LATER1": "accepted"}


def test_typing_the_same_plate_for_training_counts_as_a_check(client, driver, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path / "photos"))
    monkeypatch.setattr(settings, "training_dir", str(tmp_path / "training"))
    for i, plate in enumerate(("GOOD11", "MG257")):
        sid = report(client, driver, plate=plate, confidence=0.94)["sighting_id"]
        assert client.put(f"/v1/sightings/{sid}/photo", content=jpeg(plate.encode()),
                          headers={**driver, "Content-Type": "image/jpeg"}).status_code == 200
    images = {i["guess"]: i["id"] for i in client.get("/v1/admin/training/images", headers=ADMIN).json()}
    for guess, typed in (("GOOD11", "GOOD11"), ("MG257", "ZMG257")):
        assert client.post(f"/v1/admin/training/images/{images[guess]}/label", headers=ADMIN,
                           json={"plate": typed}).status_code == 200
    left, = client.get(URL, headers=ADMIN).json()["sightings"]     # a different plate was typed: still marked
    assert (left["plate"], left["typed_plate"]) == ("MG257", "ZMG257")


def test_a_marked_read_is_still_sold_until_rejected(client, driver):
    b, _ = make_buyer(client)
    sid = report(client, driver, plate="LOWSOLD", confidence=0.6)["sighting_id"]
    assert to_check(client) == ["LOWSOLD"]
    assert buy(client, b, plate="LOWSOLD").status_code in (200, 201)
    review(client, sid, False)
    assert buy(client, b, plate="LOWSOLD", key="idem-key-0002").status_code == 404


def test_the_list_is_for_staff_only_and_logged(client, driver):
    report(client, driver, plate="LOW940", confidence=0.94)
    assert client.get(URL, headers=driver).status_code == 403 and client.get(URL).status_code == 401
    to_check(client)
    log = client.get("/v1/admin/audit?limit=5", headers=ADMIN).json()
    assert any(a["action"] == "sightings.to_check_viewed" and a["detail"]["plates"] == ["LOW940"] for a in log)
