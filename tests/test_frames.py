"""Training photos: whole frames, kept with nothing that says when, where or by whom they were taken."""
import io
import json
import os
import uuid
import zipfile

import cv2
import numpy as np
import pytest
from sqlalchemy import inspect, select

from app import faces, frames
from app.config import settings
from app.models import AuditLog, Sighting, TrainingFrame
from tests.conftest import ADMIN, make_buyer, make_contributor
from tests.test_accounts import clock  # noqa: F401  (fixture used by paired)
from tests.test_metrics import paired

URL = "/v1/admin/training/frames"


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch):
    monkeypatch.setattr(settings, "training_frames_min_free_mb", 0)


def frame(w=4608, h=2592, shade=90):
    img = np.full((h, w, 3), shade, np.uint8)
    cv2.rectangle(img, (w // 2, h // 2), (w // 2 + 200, h // 2 + 100), (255, 255, 255), -1)
    return cv2.imencode(".jpg", img)[1].tobytes()


def send(client, dev, data=None, key=None, state="GA", ctype="image/jpeg", info=None):
    return client.post("/v1/training/frames", content=frame() if data is None else data, headers={
        **dev, "Content-Type": ctype, "X-Upload-Key": key or str(uuid.uuid4()), "X-Captured-In": state,
        **({} if info is None else {"X-Frame-Info": info if isinstance(info, str) else json.dumps(info)})})


def test_frame_is_kept_whole_and_is_not_a_plate_read(client, Session, training_dir):
    _, dev = paired(client)
    key = str(uuid.uuid4())
    assert send(client, dev, key=key).json() == {"result": "stored"}
    assert send(client, dev, key=key).json() == {"result": "already_stored"}   # the reply was lost, so it came again
    r = client.get(URL, headers=ADMIN).json()
    assert r["total"] == 1 and r["collecting"]
    img = client.get(r["items"][0]["image_url"], headers=ADMIN)
    assert cv2.imdecode(np.frombuffer(img.content, np.uint8), 1).shape == (2592, 4608, 3)
    assert "no-store" in img.headers["cache-control"]
    small = client.get(r["items"][0]["image_url"], params={"small": True}, headers=ADMIN)
    assert cv2.imdecode(np.frombuffer(small.content, np.uint8), 1).shape == (324, 576, 3)
    with Session() as db:
        assert db.scalars(select(Sighting)).all() == []
    assert client.get("/v1/admin/training", headers=ADMIN).json()["total"] == 0  # not in the plate labeling queue


def test_nothing_says_when_where_or_who(client, Session, training_dir):
    _, dev = paired(client)
    key = str(uuid.uuid4())
    send(client, dev, key=key)
    assert {c.key for c in inspect(TrainingFrame).columns} == {
        "id", "drive", "light", "gain", "shutter_us", "focus_m", "finds", "plates"}
    with Session() as db:
        row = db.scalars(select(TrainingFrame)).one()
        assert key.replace("-", "") != row.id and key != row.id
        assert not [a for a in db.scalars(select(AuditLog)) if row.id in f"{a.target}{a.detail}"]
        f, = (training_dir / "frames").iterdir()
        os.utime(f, (1_700_000_000, 1_700_000_000))   # uploaded a while ago
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert f.stat().st_mtime == frames._NO_DATE


def test_refusals_are_answers_the_camera_can_act_on(client, monkeypatch, test_rules):
    _, dev = paired(client)
    old, _ = make_contributor(client, "old-style@example.com")
    assert send(client, old).json() == {"result": "not_kept", "reason": "camera not paired"}
    for state in ("ME", "OK", "", "Georgia"):   # blocked, shorter retention, unknown
        assert send(client, dev, state=state).json()["result"] == "not_kept", state
    monkeypatch.setattr(settings, "training_frames_max", 0)
    assert send(client, dev).json()["reason"] == "the store is full"
    monkeypatch.setattr(settings, "keep_training_frames", False)
    assert send(client, dev).json()["reason"] == "training photos are turned off"
    assert client.get(URL, headers=ADMIN).json()["total"] == 0


def test_bad_uploads_are_refused(client, monkeypatch):
    _, dev = paired(client)
    assert send(client, dev, data=b"\xff\xd8\xff" + b"x" * 500).status_code == 422
    assert send(client, dev, data=frame(4700, 2600)).status_code == 422
    assert send(client, dev, ctype="text/plain").status_code == 415
    assert send(client, dev, key="../../etc/passwd").status_code == 422
    monkeypatch.setattr(settings, "training_frame_max_bytes", 1000)
    assert send(client, dev).status_code == 413


def test_no_face_check_no_photo(client, monkeypatch, training_dir):
    _, dev = paired(client)

    def broken(*_):
        raise faces.FaceCheckUnavailable("no model")
    monkeypatch.setattr(faces, "blur_faces", broken)
    assert send(client, dev).status_code == 503     # the camera keeps it and tries again
    assert client.get(URL, headers=ADMIN).json()["total"] == 0


def test_staff_only(client):
    _, dev = paired(client)
    send(client, dev)
    buyer, _ = make_buyer(client)
    url = client.get(URL, headers=ADMIN).json()["items"][0]["image_url"]
    for path in (URL, url, f"{URL}/export"):
        for who in (dev, buyer):
            assert client.get(path, headers=who).status_code == 403
    assert client.delete(url.removesuffix("/image"), headers=dev).status_code == 403


DRIVE = str(uuid.uuid4())
BOX = {"box": [0.4, 0.5, 0.45, 0.53], "conf": 0.61, "view": "left"}
INFO = {"drive": DRIVE, "light": "night", "gain": 16.0, "shutter_us": 4000, "focus_m": 9.09,
        "finds": {"model": "yolo", "boxes": [BOX]}}


def test_what_the_camera_found_is_kept_with_the_photo(client):
    _, dev = paired(client)
    for info in (INFO, {**INFO, "finds": {"model": "yolo", "boxes": []}}, None):
        assert send(client, dev, info=info).json() == {"result": "stored"}
    items = client.get(URL, headers=ADMIN).json()["items"]
    by_finds = {json.dumps(i["finds"]): i for i in items}
    assert len(by_finds) == 3 and by_finds["null"]["drive"] is None     # not run is not the same as nothing found
    full = by_finds[json.dumps(INFO["finds"])]
    assert (full["light"], full["gain"], full["shutter_us"], full["focus_m"]) == ("night", 16.0, 4000, 9.09)
    assert len({i["drive"] for i in items} - {None}) == 1 and full["drive"] not in (DRIVE, DRIVE.replace("-", ""))


@pytest.mark.parametrize("info", ["not json", "[1]", '{"drive": 5, "light": "dusk", "gain": NaN, "shutter_us": "x"}',
                                  {"finds": {"boxes": [{"box": [0.5, 0.5, 0.4, 0.6]}]}}, {"finds": {"boxes": [3]}},
                                  {"finds": {"boxes": [BOX] * 61}}, {"finds": []}])
def test_nonsense_about_a_photo_is_dropped_and_the_photo_kept(client, info):
    _, dev = paired(client)
    assert send(client, dev, frame(640, 360), info=info).json() == {"result": "stored"}
    item, = client.get(URL, headers=ADMIN).json()["items"]
    assert [k for k, v in item.items() if v is not None] == ["id", "image_url"]


def test_found_plates_stay_sharp_but_a_huge_box_protects_nothing(client, monkeypatch):
    _, dev = paired(client)
    seen = []
    monkeypatch.setattr(faces, "blur_faces", lambda img, plate_box=None: (seen.append(plate_box), (img, 0))[1])
    huge = {"box": [0.1, 0.1, 0.9, 0.9], "conf": 0.9, "view": "center"}
    send(client, dev, frame(1000, 1000), info={"finds": {"model": "m", "boxes": [BOX, huge]}})
    assert len(seen[0]) == 1 and seen[0][0][:2] == (400, 500)


def test_a_nearly_full_disk_stops_new_photos(client, monkeypatch):
    _, dev = paired(client)
    monkeypatch.setattr(settings, "training_frames_min_free_mb", 10**9)
    assert send(client, dev).json() == {"result": "not_kept", "reason": "the server's disk is nearly full"}


def test_table_from_the_first_version_gets_the_new_columns():
    from sqlalchemy import create_engine, inspect as inspect_db, text
    from sqlalchemy.pool import StaticPool

    from app.db import add_missing_columns
    db = create_engine("sqlite://", poolclass=StaticPool)
    with db.begin() as c:
        c.execute(text("CREATE TABLE training_frames (id VARCHAR(32) PRIMARY KEY)"))
    add_missing_columns(db)
    assert {c["name"] for c in inspect_db(db).get_columns("training_frames")} == {
        c.key for c in inspect(TrainingFrame).columns}


def test_pages_export_and_delete(client, training_dir):
    _, dev = paired(client)
    for n in range(5):
        send(client, dev, frame(640, 360, 40 * n), info=INFO)
    first = client.get(URL, params={"limit": 3}, headers=ADMIN).json()["items"]
    rest = client.get(URL, params={"limit": 3, "after": first[-1]["id"]}, headers=ADMIN).json()["items"]
    assert len({i["id"] for i in first + rest}) == 5
    z = zipfile.ZipFile(io.BytesIO(client.get(f"{URL}/export", headers=ADMIN).content))
    assert z.testzip() is None and len(z.namelist()) == 6 and all(i.date_time[0] == 1980 for i in z.infolist())
    about = [json.loads(line) for line in z.read("frames.jsonl").splitlines()]
    assert len(about) == 5 and all(a["file"] in z.namelist() and a["finds"] == INFO["finds"] for a in about)
    assert client.delete(f"{URL}/{first[0]['id']}", headers=ADMIN).status_code == 200
    assert client.get(first[0]["image_url"], headers=ADMIN).status_code == 404
    assert len(list((training_dir / "frames").iterdir())) == 4


@pytest.mark.parametrize("age,left", [(0, 1), (7200, 0)])
def test_files_with_no_row_are_deleted_once_old(client, training_dir, age, left):
    import time
    d = training_dir / "frames"
    d.mkdir(parents=True)
    f = d / ("a" * 32 + ".jpg")
    f.write_bytes(b"x")
    os.utime(f, (time.time() - age,) * 2)
    client.post("/v1/admin/retention/purge", headers=ADMIN)
    assert len(list(d.iterdir())) == left
