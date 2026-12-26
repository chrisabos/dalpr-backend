"""Reads under 95% confidence are marked for a person to check, and nothing about them is held back."""
import pytest
from sqlalchemy import select

from app import tuning
from app.config import settings
from app.models import Sighting, TrainingImage, TuningBundle, TuningReview
from tests.conftest import ADMIN, buy, jpeg, make_buyer, make_contributor, report

URL = "/v1/admin/sightings/to-check"


def to_check(client):
    r = client.get(URL, headers=ADMIN)
    assert r.status_code == 200, r.text
    assert r.json()["total"] == r.json()["without_image"] == len(r.json()["sightings"])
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


@pytest.fixture
def images(client, driver, monkeypatch, tmp_path):
    """Upload reads with photos: images(plate=confidence, ...) -> {plate: training image id}."""
    monkeypatch.setattr(settings, "photo_dir", str(tmp_path / "photos"))
    monkeypatch.setattr(settings, "training_dir", str(tmp_path / "training"))

    def upload(**reads):
        for plate, conf in reads.items():
            sid = report(client, driver, plate=plate, confidence=conf)["sighting_id"]
            assert client.put(f"/v1/sightings/{sid}/photo", content=jpeg(plate.encode()),
                              headers={**driver, "Content-Type": "image/jpeg"}).status_code == 200
        return {i["guess"]: i["id"] for i in queue(client)}
    return upload


def queue(client):
    return client.get("/v1/admin/training/images", headers=ADMIN).json()


def label(client, image_id, plate):
    r = client.post(f"/v1/admin/training/images/{image_id}/label", headers=ADMIN, json={"plate": plate})
    assert r.status_code == 200, r.text
    return r.json()["read"]


def statuses(client):
    return {s["plate"]: s["status"] for s in client.get("/v1/admin/sightings/recent", headers=ADMIN).json()}


def summary(client):
    r = client.get(URL, headers=ADMIN).json()
    return r["total"], r["without_image"], r["misread"]


def test_labeling_an_image_also_settles_the_read(client, images):
    ids = images(GOOD11=0.94, MG257=0.94, SURE99=0.99)
    assert [i["guess"] for i in queue(client) if i["needs_check"]] == [i["guess"] for i in queue(client)][:2]  # first
    assert summary(client) == (2, 0, 0)
    assert label(client, ids["GOOD11"], "good 11") == "confirmed"
    assert label(client, ids["MG257"], "ZMG257") == "rejected"
    assert label(client, ids["SURE99"], "SURE98") == "rejected"      # a sure read can be wrong too
    assert statuses(client) == {"GOOD11": "accepted", "MG257": "rejected", "SURE99": "rejected"}
    assert summary(client) == (0, 0, 0)


def test_a_corrected_typing_mistake_takes_its_rejection_back(client, images):
    ids = images(ABC123=0.9)
    assert label(client, ids["ABC123"], "ABC124") == "rejected"
    assert label(client, ids["ABC123"], "ABC123") == "confirmed"
    assert statuses(client) == {"ABC123": "accepted"}


def test_labeling_never_undoes_a_rejection_or_clears_a_flag(client, driver, images):
    ids = images(ABC123=0.9)
    sid = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()[0]["id"]
    review(client, sid, False)
    assert label(client, ids["ABC123"], "ABC123") is None
    assert statuses(client)["ABC123"] == "rejected"
    r = report(client, driver, plate="FAR999", confidence=0.9, minutes_ago=4, lat=40.7128, lon=-74.0060)
    assert r["result"] == "flagged"
    client.put(f"/v1/sightings/{r['sighting_id']}/photo", content=jpeg(b"far"), headers={**driver, "Content-Type": "image/jpeg"})
    far, = [i["id"] for i in queue(client)]
    for typed in ("FAR999", "FAR990", "FAR999"):
        label(client, far, typed)
    assert statuses(client)["FAR999"] == "flagged"


def test_an_unreadable_image_leaves_the_read_but_takes_the_mark_off(client, images):
    ids = images(ABC123=0.9)
    assert client.delete(f"/v1/admin/training/images/{ids['ABC123']}", headers=ADMIN).status_code == 200
    assert statuses(client) == {"ABC123": "accepted"} and summary(client) == (0, 0, 0)


def test_reads_typed_differently_before_are_rejected_only_when_asked(client, images, Session):
    ids = images(MG257=0.94, GOOD11=0.94)
    with Session() as db:       # labeled before labeling settled the read
        for guess, typed in (("MG257", "ZMG257"), ("GOOD11", "GOOD11")):
            db.get(TrainingImage, ids[guess]).plate = typed
        db.commit()
    assert summary(client) == (0, 0, 1) and statuses(client)["MG257"] == "accepted"
    assert client.post("/v1/admin/sightings/reject-misread", headers=ADMIN).json() == {"rejected": 1}
    assert statuses(client) == {"MG257": "rejected", "GOOD11": "accepted"} and summary(client) == (0, 0, 0)


def test_not_a_plate_rejects_the_read_and_drops_the_image(client, images, Session, driver):
    ids = images(SIGN55=0.99, ABC123=0.99)
    with Session() as db:       # as if read with settings being compared
        tuning.advance(db, "night")
        s = db.scalar(select(Sighting).where(Sighting.plate == "SIGN55"))
        s.bundle_id, sid = db.scalars(select(TuningBundle.id)).first(), s.id
        db.commit()
    url = f"/v1/admin/training/images/{ids['SIGN55']}/not-a-plate"
    assert client.post(url, headers=driver).status_code == 403
    assert client.post(url, headers=ADMIN).json() == {"result": "deleted", "read": "rejected"}
    assert statuses(client) == {"SIGN55": "rejected", "ABC123": "accepted"}
    assert [i["guess"] for i in queue(client)] == ["ABC123"] and client.post(url, headers=ADMIN).status_code == 404
    with Session() as db:       # a wrong read for the settings, not an unreadable one
        r = db.get(TuningReview, sid)
        assert (r.right, r.unreadable) == (False, False)


def test_every_photo_comes_up_even_when_it_was_not_kept_for_training(client, images, monkeypatch):
    monkeypatch.setattr(settings, "keep_training_images", False)
    images(SURE99=0.99)
    assert summary(client) == (0, 1, 0)      # nothing unsure, one photo to look at
    sid, = [s["id"] for s in client.get(URL, headers=ADMIN).json()["sightings"]]
    review(client, sid, True)
    assert summary(client) == (0, 0, 0)


def test_the_audit_log_does_not_tie_an_image_to_its_sighting(client, images):
    ids = images(ABC123=0.9)
    sid = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()[0]["id"]
    label(client, ids["ABC123"], "ABC124")
    entry, = [a for a in client.get("/v1/admin/audit", headers=ADMIN).json() if a["action"] == "training.image_labeled"]
    assert entry["detail"]["read"] == "rejected" and sid not in str(entry) and "ABC12" not in str(entry)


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
