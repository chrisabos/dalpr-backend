from datetime import timedelta

import pytest
from sqlalchemy import update

from app import scenes
from app.config import settings
from app.db import utcnow
from app.models import ScenePhoto, Sighting
from tests.conftest import ADMIN, buy, jpeg, make_buyer, make_contributor, report
from tests.test_taskings import actions, make_agency, task

BOX = "0.3500,0.6000,0.6500,0.8000"
AGENCY_BUY = {"purpose": "law_enforcement"}


def put_scene(client, h, sid, data=None, box=BOX):
    return client.put(f"/v1/sightings/{sid}/scene", content=data or jpeg(b"scene"),
                      headers={**h, "Content-Type": "image/jpeg", **({"X-Plate-Box": box} if box else {})})


def lookup(client, h, plate="ABC123"):
    r = buy(client, h, plate=plate, **AGENCY_BUY)
    assert r.status_code == 201, r.text
    return r.json()["purchase_id"]


@pytest.fixture
def driver(client):
    return make_contributor(client, "a@example.com")[0]


def test_agency_sees_the_full_photo_of_its_lookup_and_the_view_is_audited(client, driver):
    sid = report(client, driver)["sighting_id"]
    assert put_scene(client, driver, sid).json()["result"] == "stored"
    assert put_scene(client, driver, sid).json()["result"] == "already_stored"
    pd, _, _ = make_agency(client)
    pid = lookup(client, pd)
    rep = client.get(f"/v1/purchases/{pid}", headers=pd).json()
    assert rep["scene_url"] == f"/v1/purchases/{pid}/scene" and rep["scene_plate_box"] == [0.35, 0.6, 0.65, 0.8]
    assert rep["photo_url"] is None                      # the two photos arrive apart
    img = client.get(rep["scene_url"], headers=pd)
    assert img.status_code == 200 and img.content[:3] == b"\xff\xd8\xff" and "no-store" in img.headers["cache-control"]
    assert "purchase.scene_viewed" in actions(client, target="ABC123")


def test_only_police_get_it(client, driver):
    put_scene(client, driver, report(client, driver)["sighting_id"])
    repo, _ = make_buyer(client)
    pid = buy(client, repo).json()["purchase_id"]
    assert client.get(f"/v1/purchases/{pid}", headers=repo).json()["scene_url"] is None
    assert client.get(f"/v1/purchases/{pid}/scene", headers=repo).status_code == 403
    pd, _, _ = make_agency(client)
    assert client.get(f"/v1/purchases/{pid}/scene", headers=pd).status_code == 404       # not its lookup
    assert client.get(f"/v1/purchases/{pid}/scene", headers=driver).status_code == 403


def test_hotlist_alert_leads_to_the_full_photo(client, driver):
    pd, _, _ = make_agency(client)
    tid = task(client, pd, plate="WANTED1").json()["tasking_id"]
    sid = report(client, driver, plate="WANTED1")["sighting_id"]
    assert client.get(f"/v1/taskings/{tid}/scene", headers=pd).status_code == 404        # not uploaded yet
    assert client.get(f"/v1/taskings/{tid}", headers=pd).json()["latest_sighting"]["scene_url"] is None
    put_scene(client, driver, sid)
    seen = client.get(f"/v1/taskings/{tid}", headers=pd).json()["latest_sighting"]
    assert client.get(seen["scene_url"], headers=pd).status_code == 200
    assert "tasking.scene_viewed" in actions(client, target="WANTED1")


def test_only_the_newest_full_photo_of_a_plate_is_kept(client, driver):
    old = report(client, driver, minutes_ago=60)["sighting_id"]
    new = report(client, driver, minutes_ago=5, lat=30.30)["sighting_id"]
    put_scene(client, driver, old)
    assert put_scene(client, driver, new).status_code == 200
    assert scenes.read(old) is None and scenes.read(new)
    assert put_scene(client, driver, old).status_code == 409


def test_deleted_with_the_sighting_and_never_a_training_image(client, driver, Session):
    from app import photos
    from app.services import purge_expired
    from app.models import TrainingImage
    sid = report(client, driver)["sighting_id"]
    put_scene(client, driver, sid)
    stray = photos.photo_dir() / f"{'0' * 32}.scene.jpg"
    stray.write_bytes(b"x")
    with Session() as db:
        purge_expired(db)
        db.commit()
        assert scenes.read(sid) and not stray.exists()   # the plate photo sweep leaves it alone
        db.execute(update(Sighting).where(Sighting.id == sid).values(observed_at=utcnow() - timedelta(days=22)))
        purge_expired(db)
        db.commit()
        assert scenes.read(sid) is None and db.get(ScenePhoto, sid) is None
        assert db.query(TrainingImage).count() == 0


def test_someone_elses_sighting_bad_input_and_a_full_disk_are_refused(client, driver, monkeypatch):
    sid = report(client, driver)["sighting_id"]
    other, _ = make_contributor(client, "b@example.com")
    assert put_scene(client, other, sid).status_code == 404
    assert put_scene(client, driver, sid, b"not a jpeg" * 50).status_code == 422
    assert put_scene(client, driver, sid, jpeg(size=settings.scene_max_bytes + 10)).status_code == 413
    monkeypatch.setattr(settings, "scene_min_free_mb", 10**12)
    assert put_scene(client, driver, sid).status_code == 507   # 5xx: the camera keeps it and tries again


def test_server_checks_the_full_photo_for_faces_and_keeps_the_plate(client, driver, monkeypatch):
    from app import faces
    seen = []
    monkeypatch.setattr(faces, "blur_faces", lambda img, plate=None: (seen.append(plate), (img, 1))[1])
    r = put_scene(client, driver, report(client, driver)["sighting_id"])
    assert r.json()["faces_blurred_by_server"] == 1 and seen == [[(112, 115, 208, 154)]]
    assert "sighting.scene_faces_blurred" in actions(client, target="ABC123")


def test_staff_can_check_it(client, driver):
    sid = report(client, driver)["sighting_id"]
    put_scene(client, driver, sid)
    [row] = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()
    assert client.get(row["scene_url"], headers=ADMIN).status_code == 200
    assert "sighting.scene_viewed" in actions(client, target="ABC123")
