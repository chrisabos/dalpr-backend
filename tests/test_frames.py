"""Training photos: whole frames, kept with nothing that says when, where or by whom they were taken."""
import io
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


def frame(w=2304, h=1296, shade=90):
    img = np.full((h, w, 3), shade, np.uint8)
    cv2.rectangle(img, (w // 2, h // 2), (w // 2 + 200, h // 2 + 100), (255, 255, 255), -1)
    return cv2.imencode(".jpg", img)[1].tobytes()


def send(client, dev, data=None, key=None, state="GA", ctype="image/jpeg"):
    return client.post("/v1/training/frames", content=frame() if data is None else data, headers={
        **dev, "Content-Type": ctype, "X-Upload-Key": key or str(uuid.uuid4()), "X-Captured-In": state})


def test_frame_is_kept_whole_and_is_not_a_plate_read(client, Session, training_dir):
    _, dev = paired(client)
    key = str(uuid.uuid4())
    assert send(client, dev, key=key).json() == {"result": "stored"}
    assert send(client, dev, key=key).json() == {"result": "already_stored"}   # the reply was lost, so it came again
    r = client.get(URL, headers=ADMIN).json()
    assert r["total"] == 1 and r["collecting"]
    img = client.get(r["items"][0]["image_url"], headers=ADMIN)
    assert cv2.imdecode(np.frombuffer(img.content, np.uint8), 1).shape == (1296, 2304, 3)
    assert "no-store" in img.headers["cache-control"]
    with Session() as db:
        assert db.scalars(select(Sighting)).all() == []
    assert client.get("/v1/admin/training", headers=ADMIN).json()["total"] == 0  # not in the plate labeling queue


def test_nothing_says_when_where_or_who(client, Session, training_dir):
    _, dev = paired(client)
    key = str(uuid.uuid4())
    send(client, dev, key=key)
    assert [c.key for c in inspect(TrainingFrame).columns] == ["id"]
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
    assert send(client, dev, data=frame(4608, 2592)).status_code == 422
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


def test_pages_export_and_delete(client, training_dir):
    _, dev = paired(client)
    for n in range(5):
        send(client, dev, frame(640, 360, 40 * n))
    first = client.get(URL, params={"limit": 3}, headers=ADMIN).json()["items"]
    rest = client.get(URL, params={"limit": 3, "after": first[-1]["id"]}, headers=ADMIN).json()["items"]
    assert len({i["id"] for i in first + rest}) == 5
    z = zipfile.ZipFile(io.BytesIO(client.get(f"{URL}/export", headers=ADMIN).content))
    assert len(z.namelist()) == 5 and all(i.date_time[0] == 1980 for i in z.infolist())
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
