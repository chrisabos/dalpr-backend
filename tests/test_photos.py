from datetime import timedelta

from sqlalchemy import update

from app.db import utcnow
from app.models import Sighting
from tests.conftest import ADMIN, buy, jpeg, make_buyer, make_contributor, report, served
from tests.test_taskings import make_agency, task

JPEG = {"Content-Type": "image/jpeg"}


def put_photo(client, h, sid, data=None):
    return client.put(f"/v1/sightings/{sid}/photo", headers={**h, **JPEG}, content=data or jpeg())


def actions(client, **params):
    return [e["action"] for e in client.get("/v1/admin/audit", params=params, headers=ADMIN).json()]


def test_buyer_sees_photo_of_purchased_sighting_and_view_is_audited(client):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c)["sighting_id"]
    r = put_photo(client, c, sid, jpeg(b"car"))
    assert r.status_code == 200 and r.json()["result"] == "stored"
    assert put_photo(client, c, sid).json()["result"] == "already_stored"  # retry is harmless

    b, _ = make_buyer(client)
    pid = buy(client, b).json()["purchase_id"]
    rep = client.get(f"/v1/purchases/{pid}", headers=b).json()
    assert rep["photo_url"] == f"/v1/purchases/{pid}/photo"
    img = client.get(rep["photo_url"], headers=b)
    assert img.status_code == 200 and img.headers["content-type"] == "image/png"
    assert img.content == served(jpeg(b"car")) and "no-store" in img.headers["cache-control"]
    assert "purchase.photo_viewed" in actions(client, target="ABC123")


def test_photo_needs_the_purchase(client):
    c, _ = make_contributor(client, "a@example.com")
    put_photo(client, c, report(client, c)["sighting_id"])
    b1, _ = make_buyer(client)
    b2, _ = make_buyer(client, email="other@example.com")
    pid = buy(client, b1).json()["purchase_id"]
    assert client.get(f"/v1/purchases/{pid}/photo", headers=b2).status_code == 404   # someone else's purchase
    assert client.get(f"/v1/purchases/{pid}/photo", headers=c).status_code == 403    # contributors can't
    assert client.get(f"/v1/purchases/{pid}/photo").status_code in (401, 422)  # no key


def test_suspended_buyer_and_refunded_purchase_lose_the_photo(client):
    c, _ = make_contributor(client, "a@example.com")
    put_photo(client, c, report(client, c)["sighting_id"])
    b, bid = make_buyer(client)
    pid = buy(client, b).json()["purchase_id"]
    client.post(f"/v1/admin/purchases/{pid}/refund", json={"reason": "test"}, headers=ADMIN)
    assert client.get(f"/v1/purchases/{pid}/photo", headers=b).status_code == 404
    b2, bid2 = make_buyer(client, email="b2@example.com")
    report(client, c, minutes_ago=1, lat=30.30)
    pid2 = buy(client, b2).json()["purchase_id"]
    client.post(f"/v1/admin/buyers/{bid2}/suspend", headers=ADMIN)
    assert client.get(f"/v1/purchases/{pid2}/photo", headers=b2).status_code == 403


def test_only_the_latest_photo_per_plate_is_kept(client, photo_dir):
    c1, _ = make_contributor(client, "a@example.com")
    c2, _ = make_contributor(client, "b@example.com")
    old = report(client, c1, minutes_ago=60)["sighting_id"]
    new = report(client, c2, minutes_ago=5, lat=30.30)["sighting_id"]
    assert put_photo(client, c1, old).status_code == 200
    b, _ = make_buyer(client)
    assert put_photo(client, c2, new, jpeg(b"new")).status_code == 200
    assert sorted(p.name for p in photo_dir.iterdir()) == [f"{new}.png"]           # old one deleted
    assert put_photo(client, c1, old).json()["error"] == "newer_photo_exists"       # can't come back
    pid = buy(client, b).json()["purchase_id"]
    assert client.get(f"/v1/purchases/{pid}/photo", headers=b).content == served(jpeg(b"new"))
    # Another plate is unaffected.
    other = report(client, c1, plate="XYZ789", lat=30.5)["sighting_id"]
    assert put_photo(client, c1, other).status_code == 200 and len(list(photo_dir.iterdir())) == 2


def test_upload_rules(client):
    c, _ = make_contributor(client, "a@example.com")
    other, _ = make_contributor(client, "b@example.com")
    sid = report(client, c)["sighting_id"]
    assert put_photo(client, other, sid).status_code == 404                         # not your sighting
    assert put_photo(client, c, sid, b"GIF89a" + b"x" * 500).status_code == 422     # not a JPEG
    assert put_photo(client, c, sid, jpeg(size=1_600_000)).status_code == 413
    assert client.put(f"/v1/sightings/{sid}/photo", headers={**c, "Content-Type": "image/webp"},
                      content=jpeg()).status_code == 415


def test_client_cannot_choose_image_path(client, Session):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c, image_ref="../../etc/passwd")["sighting_id"]
    with Session() as db:
        assert db.get(Sighting, sid).image_ref is None


def test_retention_purge_deletes_photos(client, Session, photo_dir):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c)["sighting_id"]
    put_photo(client, c, sid)
    (photo_dir / ("f" * 32 + ".jpg")).write_bytes(b"orphan")
    with Session() as db:
        db.execute(update(Sighting).values(observed_at=utcnow() - timedelta(days=30)))
        db.commit()
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert list(photo_dir.iterdir()) == []


def test_police_alert_links_photo(client):
    from app import notify
    h, _, _ = make_agency(client)
    tid = task(client, h).json()["tasking_id"]
    c, _ = make_contributor(client, "c@example.com")
    sid = report(client, c, plate="WANTED1")["sighting_id"]
    hook = notify.notifier.webhooks[0]["payload"]
    assert hook["sighting"]["photo_url"] == f"/v1/taskings/{tid}/photo"
    assert client.get(f"/v1/taskings/{tid}/photo", headers=h).status_code == 404   # not uploaded yet
    put_photo(client, c, sid, jpeg(b"wanted"))
    assert client.get(f"/v1/taskings/{tid}/photo", headers=h).content == served(jpeg(b"wanted"))
    assert client.get(f"/v1/taskings/{tid}", headers=h).json()["latest_sighting"]["photo_url"]
    assert "tasking.photo_viewed" in actions(client, target="WANTED1")


def test_admin_can_review_flagged_photo(client):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c)["sighting_id"]
    put_photo(client, c, sid)
    assert client.get(f"/v1/admin/sightings/{sid}/photo", headers=ADMIN).status_code == 200


# ------------------------------------------------------------------ server-side face check (app/faces.py)
import numpy as np
import pytest

from app import faces, photos


def test_face_model_is_bundled_and_loads():
    assert faces.MODEL.is_file() and faces.available()


def test_server_blurs_faces_the_device_missed_and_audits_it(client, photo_dir, monkeypatch):
    import cv2
    monkeypatch.setattr(faces, "detect", lambda img: [(20, 20, 80, 90, 0.9)])
    rng = np.random.default_rng(2)
    img = rng.integers(0, 255, (192, 320, 3), dtype=np.uint8)
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    r = put_photo(client, c, sid, cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes())
    assert r.status_code == 200 and r.json()["faces_blurred_by_server"] == 1
    stored = cv2.imread(str(photo_dir / f"{sid}.png"))
    assert stored[20:90, 20:80].std() < img[20:90, 20:80].std() / 3      # face area destroyed
    assert "sighting.photo_faces_blurred" in actions(client, target="ABC123")


def test_photo_is_reencoded_without_metadata(client, photo_dir):
    payload = b"Exif\x00\x00GPS-SECRET-PAYLOAD"
    exif = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    data = jpeg(b"car")
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    assert put_photo(client, c, sid, data[:2] + exif + data[2:]).status_code == 200
    assert b"GPS-SECRET" not in (photo_dir / f"{sid}.png").read_bytes()


def test_no_face_check_means_upload_is_refused_and_retried(client, photo_dir, monkeypatch):
    def broken(img):
        raise faces.FaceCheckUnavailable("model missing")
    monkeypatch.setattr(faces, "detect", broken)
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    r = put_photo(client, c, sid, jpeg(b"car"))
    assert r.status_code == 503 and not any(photo_dir.glob("*.*"))      # 5xx: the device keeps it and retries


def test_huge_or_broken_images_are_refused_before_decoding(client):
    import cv2
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    big = cv2.imencode(".jpg", np.zeros((2000, 2000, 3), np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 10])[1].tobytes()
    assert put_photo(client, c, sid, big).json()["error"] == "bad_photo_size"
    assert put_photo(client, c, sid, b"\xff\xd8\xff\xe0" + b"x" * 500 + b"\xff\xd9").status_code == 422


def test_jpeg_size_reads_the_frame_header():
    assert photos._jpeg_size(jpeg(b"car")) == (320, 192)
    assert photos._jpeg_size(b"\xff\xd8\xff\xe0garbage") is None


def test_production_refuses_to_start_without_face_check(monkeypatch):
    from app.config import Settings
    monkeypatch.setattr(faces, "available", lambda: False)
    s = Settings()
    s.app_env = "production"
    with pytest.raises(RuntimeError, match="face detector"):
        s.check_production()


# A false alarm of the face check on the plate must not blur the plate.

PLATE = (120, 114, 200, 154)      # where the camera's crop puts the plate in a 320x192 photo


def _uploaded(client, photo_dir, monkeypatch, found, headers=None, size=(320, 192)):
    """(sent, stored) pixels of a photo in which the face check finds ``found``."""
    import cv2
    monkeypatch.setattr(faces, "detect", lambda img: found)
    img = cv2.resize(np.random.default_rng(3).integers(0, 255, (size[1] // 8, size[0] // 8, 3), dtype=np.uint8), size,
                     interpolation=cv2.INTER_NEAREST)
    c, _ = make_contributor(client, "p@example.com")
    sid = report(client, c)["sighting_id"]
    data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
    assert put_photo(client, {**c, **(headers or {})}, sid, data).status_code == 200
    return img, cv2.imread(str(photo_dir / f"{sid}.png"))


def _sharp(sent, stored, box):
    x1, y1, x2, y2 = box
    return stored[y1:y2, x1:x2].std() > sent[y1:y2, x1:x2].std() * 0.7


def test_false_alarm_on_the_plate_leaves_it_sharp(client, photo_dir, monkeypatch):
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(110, 90, 210, 180, 0.52)])
    assert _sharp(sent, stored, PLATE)
    assert not _sharp(sent, stored, (115, 70, 205, 105))      # the rest of what it found is still blurred


def test_characters_taken_for_a_face_stay_sharp_however_sure_the_detector_is(client, photo_dir, monkeypatch):
    # Size and place of the patch that hid the first two letters of a real plate: 60% of the plate's height.
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(125, 124, 142, 148, 0.95)])
    assert _sharp(sent, stored, PLATE) and _sharp(sent, stored, (120, 114, 146, 154))


def test_clear_face_on_the_plate_is_blurred(client, photo_dir, monkeypatch):
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(110, 90, 210, 180, 0.88)])
    assert not _sharp(sent, stored, PLATE)


def test_clear_face_next_to_the_plate_is_blurred_and_the_plate_kept(client, photo_dir, monkeypatch):
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(60, 100, 118, 160, 0.9)])
    assert _sharp(sent, stored, PLATE) and not _sharp(sent, stored, (60, 100, 108, 160))


def test_camera_says_where_the_plate_is(client, photo_dir, monkeypatch):
    # A photo cut off by the edge of the camera's view: the usual place would be wrong.
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(100, 0, 220, 60, 0.6)], size=(320, 120),
                             headers={"X-Plate-Box": "0.375,0.0,0.625,0.3334"})
    assert _sharp(sent, stored, (120, 0, 200, 40))


def test_plate_unknown_in_a_cut_off_photo_means_blur(client, photo_dir, monkeypatch):
    sent, stored = _uploaded(client, photo_dir, monkeypatch, [(100, 0, 220, 60, 0.6)], size=(320, 120))
    assert not _sharp(sent, stored, (120, 0, 200, 40))


def test_plate_box_header_must_be_plausible():
    assert photos.parse_plate_box("0.375,0.6,0.625,0.8") == (0.375, 0.6, 0.625, 0.8)
    for bad in (None, "", "1,2,3", "a,b,c,d", "nan,0,1,1", "0,0,1,1", "0.5,0.5,0.4,0.6", "-0.1,0,0.2,0.2", "0,0,0.2,inf"):
        assert photos.parse_plate_box(bad) is None


def test_whole_pictures_get_no_plate_area(monkeypatch):
    seen = []
    monkeypatch.setattr(faces, "blur_faces", lambda img, plate_box=None: (seen.append(plate_box), (img, 0))[1])
    photos.clean(jpeg(b"car"))
    photos.clean(jpeg(b"car"), keep_plate=True)
    assert seen[0] is None and seen[1] == (120, 114, 200, 155)


def test_whole_pictures_have_their_own_limits_and_keep_several_plates(monkeypatch):
    import cv2
    import numpy as np
    img = cv2.imencode(".jpg", np.full((1296, 2304, 3), 90, np.uint8))[1].tobytes()
    with pytest.raises(photos.PhotoError):
        photos.clean(img)
    seen = []
    monkeypatch.setattr(faces, "blur_faces", lambda img, plate_box=None: (seen.append(plate_box), (img, 0))[1])
    photos.clean(img, plates=[(0.25, 0.5, 0.5, 0.75), (0, 0, 0.1, 0.1)], max_pixels=4000 * 3000, quality=85)
    assert seen == [[(576, 648, 1152, 972), (0, 0, 231, 130)]]


def test_each_plate_in_a_whole_picture_stays_sharp_unless_a_face_is_on_it(monkeypatch):
    import numpy as np
    img = np.random.default_rng(0).integers(0, 255, (300, 600, 3), np.uint8)
    before, plates = img.copy(), [(50, 50, 150, 100), (300, 50, 400, 100)]
    monkeypatch.setattr(faces, "detect", lambda img: [(40, 40, 160, 110, 0.6), (310, 40, 390, 110, 0.95)])
    faces.blur_faces(img, plates)
    assert (img[50:100, 50:150] == before[50:100, 50:150]).all()
    assert (img[50:100, 320:380] != before[50:100, 320:380]).any()


# ------------------------------------------------------------------ lossless
def noisy_png():
    import cv2
    img = np.random.default_rng(5).integers(0, 40, (384, 640, 3), dtype=np.uint8)   # dark, like a plate at night
    return img, cv2.imencode(".png", img)[1].tobytes()


def test_a_png_is_kept_pixel_for_pixel_up_to_the_check_plates_screen(client, photo_dir, training_dir):
    import cv2
    img, data = noisy_png()
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    r = client.put(f"/v1/sightings/{sid}/photo", headers={**c, "Content-Type": "image/png"}, content=data)
    assert r.status_code == 200, r.text
    item, = client.get("/v1/admin/training/images", headers=ADMIN).json()
    for url in (f"/v1/admin/sightings/{sid}/photo", item["image_url"]):
        got = client.get(url, headers=ADMIN)
        assert got.headers["content-type"] == "image/png"
        assert (cv2.imdecode(np.frombuffer(got.content, np.uint8), cv2.IMREAD_COLOR) == img).all()
    assert [p.suffix for p in training_dir.iterdir()] == [".png"]


def test_a_jpeg_from_an_older_camera_loses_nothing_more(client, photo_dir):
    import cv2
    sent = cv2.imencode(".jpg", noisy_png()[0], [cv2.IMWRITE_JPEG_QUALITY, 70])[1]
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    put_photo(client, c, sid, sent.tobytes())
    assert (cv2.imread(str(photo_dir / f"{sid}.png")) == cv2.imdecode(sent, cv2.IMREAD_COLOR)).all()


def test_bad_pngs_are_refused_and_metadata_is_dropped(client, photo_dir):
    import cv2
    import zlib
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    _, data = noisy_png()
    send = lambda d: client.put(f"/v1/sightings/{sid}/photo", headers={**c, "Content-Type": "image/png"}, content=d)
    assert send(data[:-200]).status_code == 422                                      # cut short
    big = cv2.imencode(".png", np.zeros((2000, 2000, 3), np.uint8))[1].tobytes()
    assert send(big).json()["error"] == "bad_photo_size"
    text = b"tEXtComment\x00GPS-SECRET"
    chunk = (len(text) - 4).to_bytes(4, "big") + text + zlib.crc32(text).to_bytes(4, "big")
    assert send(data[:33] + chunk + data[33:]).status_code == 200
    assert b"GPS-SECRET" not in (photo_dir / f"{sid}.png").read_bytes()


def test_photos_stored_as_jpeg_before_still_work(client, Session, photo_dir, training_dir):
    from app import training
    from app.models import TrainingImage, new_id
    c, _ = make_contributor(client, "f@example.com")
    sid = report(client, c)["sighting_id"]
    photo_dir.mkdir(exist_ok=True), training_dir.mkdir(exist_ok=True)
    (photo_dir / f"{sid}.jpg").write_bytes(jpeg(b"old"))
    with Session() as db:
        db.get(Sighting, sid).image_ref = f"{sid}.jpg"
        image = new_id()
        db.add(TrainingImage(id=image, sighting_id=sid))
        db.commit()
        (training_dir / f"{image}.jpg").write_bytes(jpeg(b"old"))
        photos.sweep_orphans(db), training.sweep_orphans(db)
    for url in (f"/v1/admin/sightings/{sid}/photo", f"/v1/admin/training/images/{image}/image"):
        got = client.get(url, headers=ADMIN)
        assert got.content == jpeg(b"old") and got.headers["content-type"] == "image/jpeg"
    assert client.delete(f"/v1/admin/training/images/{image}", headers=ADMIN).status_code == 200
    assert not list(training_dir.iterdir())


def test_no_training_copy_while_the_disk_is_nearly_full(client, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "training_frames_min_free_mb", 10**9)
    c, _ = make_contributor(client, "f@example.com")
    put_photo(client, c, report(client, c)["sighting_id"])
    assert client.get("/v1/admin/training/images", headers=ADMIN).json() == []
