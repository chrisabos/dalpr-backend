import csv
import io
import zipfile
from datetime import timedelta

from sqlalchemy import select, update

from app import training
from app.config import settings
from app.db import utcnow
from app.models import Sighting, TrainingImage
from tests.conftest import ADMIN, OKLAHOMA_CITY, jpeg, make_contributor, report, served
from tests.test_photos import put_photo

URL = "/v1/admin/training"


def seen(client, c, plate="ABC123", tag=b"car", **kw):
    sid = report(client, c, plate=plate, **kw)["sighting_id"]
    assert put_photo(client, c, sid, jpeg(tag)).status_code == 200
    return sid


def queue(client, **params):
    r = client.get(f"{URL}/images", params=params, headers=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()


def label(client, image_id, plate, region=None):
    return client.post(f"{URL}/images/{image_id}/label", headers=ADMIN, json={"plate": plate, "plate_region": region})


def expire(client, Session):
    with Session() as db:
        db.execute(update(Sighting).values(observed_at=utcnow() - timedelta(days=22)))
        db.commit()
    assert client.post("/v1/admin/retention/purge", headers=ADMIN).status_code == 200


def test_only_the_image_outlives_retention(client, Session, photo_dir, training_dir):
    c, _ = make_contributor(client, "a@example.com")
    sid = seen(client, c)
    item, = queue(client)
    assert item["guess"] == "ABC123" and item["id"] != sid
    expire(client, Session)
    assert list(photo_dir.iterdir()) == []
    item, = queue(client)
    assert item["guess"] is None and item["guess_confidence"] is None
    img = client.get(item["image_url"], headers=ADMIN)
    assert img.content == served(jpeg(b"car")) and "no-store" in img.headers["cache-control"]
    with Session() as db:
        assert db.scalars(select(Sighting)).all() == []
        assert db.scalars(select(TrainingImage)).one().sighting_id is None
    f, = training_dir.iterdir()
    assert f.stat().st_mtime == training._NO_DATE     # the file's date doesn't give away the capture time


def test_every_sighting_of_a_plate_is_kept_and_retries_add_nothing(client):
    c, _ = make_contributor(client, "a@example.com")
    seen(client, c, minutes_ago=60)
    sid = seen(client, c, minutes_ago=5, lat=30.30, tag=b"new")
    assert put_photo(client, c, sid).json()["result"] == "already_stored"
    assert len(queue(client)) == 2


def test_photos_from_before_the_feature_are_picked_up_once(client, monkeypatch):
    c, _ = make_contributor(client, "a@example.com")
    monkeypatch.setattr(settings, "keep_training_images", False)
    seen(client, c)
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert queue(client) == []
    monkeypatch.setattr(settings, "keep_training_images", True)
    for _ in range(2):
        client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert len(queue(client)) == 1


def test_label_fix_and_export(client):
    c, _ = make_contributor(client, "a@example.com")
    for n in range(12):
        seen(client, c, plate=f"PLT{n:03d}", tag=bytes([n + 1]))
    items = queue(client)
    for it in items:
        assert label(client, it["id"], it["guess"].lower(), "ga").json()["result"] == "labeled"
    assert label(client, items[0]["id"], "FIXED 1").json()["plate"] == "FIXED1"
    assert label(client, items[0]["id"], "!").status_code == 422
    assert label(client, items[0]["id"], "ABC", "Georgia").status_code == 422
    assert queue(client) == [] and len(queue(client, labeled=True)) == 12
    page = queue(client, labeled=True, limit=5)
    assert len(queue(client, labeled=True, after=page[-1]["id"])) == 7
    s = client.get(URL, headers=ADMIN).json()
    assert (s["labeled"], s["unlabeled"]) == (12, 0)

    r = client.get(f"{URL}/export", headers=ADMIN)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    rows = {k: list(csv.DictReader(io.StringIO(z.read(f"{k}.csv").decode()))) for k in ("train", "val")}
    assert len(rows["train"]) + len(rows["val"]) == 12
    assert {x["plate_text"] for x in rows["train"]}.isdisjoint(x["plate_text"] for x in rows["val"])
    assert all(x["image_path"] in z.namelist() for k in rows for x in rows[k])
    assert all(i.date_time[0] == 1980 for i in z.infolist())
    share = sum(training.split_for(f"P{i}") == "val" for i in range(2000)) / 2000
    assert 0.12 < share < 0.18


def test_deleted_image_does_not_come_back(client, Session, training_dir):
    c, _ = make_contributor(client, "a@example.com")
    seen(client, c)
    item, = queue(client)
    assert client.delete(f"{URL}/images/{item['id']}", headers=ADMIN).status_code == 200
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert queue(client) == [] and list(training_dir.iterdir()) == []
    assert client.get(item["image_url"], headers=ADMIN).status_code == 404
    expire(client, Session)
    with Session() as db:
        assert db.scalars(select(TrainingImage)).all() == []


def test_suppressed_plates_are_not_kept(client, training_dir):
    c, _ = make_contributor(client, "a@example.com")
    for plate, tag in (("SAFE1", b"a"), ("M1SREAD", b"b"), ("M1SREAD2", b"c")):
        seen(client, c, plate=plate, tag=tag)
    ids = {i["guess"]: i["id"] for i in queue(client)}
    label(client, ids["M1SREAD"], "SAFE1")            # a misread of the same plate, already corrected
    client.post("/v1/admin/suppressions", json={"plate": "SAFE1", "reason": "protective order"}, headers=ADMIN)
    assert [i["guess"] for i in queue(client)] == ["M1SREAD2"] and queue(client, labeled=True) == []
    assert label(client, ids["M1SREAD2"], "SAFE1").json()["result"] == "deleted_suppressed"
    seen(client, c, plate="SAFE1", lat=30.5)
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert queue(client) == [] and list(training_dir.iterdir()) == []


def test_stricter_states_and_a_full_store_are_left_out(client, monkeypatch, test_rules):
    c, _ = make_contributor(client, "a@example.com")
    lat, lon = OKLAHOMA_CITY                         # 14 days in the test rules, shorter than the default
    seen(client, c, plate="OKLA1", lat=lat, lon=lon)
    assert queue(client) == []
    test_rules["OK"]["training_images"] = True
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert len(queue(client)) == 1
    monkeypatch.setattr(settings, "training_max_images", 1)
    c2, _ = make_contributor(client, "b@example.com")
    seen(client, c2, plate="TEX1")
    assert len(queue(client)) == 1


def test_staff_only_and_audited_without_the_plate(client):
    c, _ = make_contributor(client, "a@example.com")
    seen(client, c)
    item, = queue(client)
    for path in (URL, f"{URL}/images", item["image_url"], f"{URL}/export"):
        assert client.get(path, headers=c).status_code == 403
        assert client.get(path).status_code == 401
    client.get(item["image_url"], headers=ADMIN)
    label(client, item["id"], "ABC124")
    log = [e for e in client.get("/v1/admin/audit", headers=ADMIN).json() if e["action"].startswith("training.")]
    assert {"training.image_viewed", "training.image_labeled"} <= {e["action"] for e in log}
    assert "ABC12" not in str(log)


def test_orphan_files_are_swept(client, training_dir):
    import os
    training_dir.mkdir()
    old, new = training_dir / ("f" * 32 + ".jpg"), training_dir / ("e" * 32 + ".tmp")
    old.write_bytes(b"x")
    os.utime(old, (0, 0))
    new.write_bytes(b"x")                            # an upload in progress
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert list(training_dir.iterdir()) == [new]
