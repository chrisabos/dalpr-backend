"""Marking the plates in whole training photos, and scoring the camera's finder on them."""
import csv
import io
import zipfile

import pytest

from app import marks
from app.models import AuditLog, TrainingFrame
from tests.conftest import ADMIN, make_buyer
from tests.test_accounts import clock  # noqa: F401  (fixture used by paired)
from tests.test_frames import URL, frame, roomy_disk, send  # noqa: F401
from tests.test_metrics import paired

NEAR, FAR, BLURRED = [0.4, 0.5, 0.5, 0.55], [0.7, 0.4, 0.71, 0.405], [0.1, 0.4, 0.11, 0.405]
MARKS = "/v1/admin/training/marks"


def finds(*boxes):
    return {"model": "m", "boxes": [{"box": b, "conf": 0.9 - i / 10, "view": "left"} for i, b in enumerate(boxes)]}


def plate(box, readable=True):
    return {"box": box, "readable": readable}


def get(client, **params):
    r = client.get(MARKS, params=params, headers=ADMIN)
    assert r.status_code == 200
    return r.json()


def put(client, frame_id, *plates):
    return client.put(f"{URL}/{frame_id}/plates", json={"plates": list(plates)}, headers=ADMIN)


def test_marking_hides_the_cameras_finds_until_saved(client, training_dir):
    _, dev = paired(client)
    send(client, dev, frame(640, 360), info={"finds": finds(NEAR)})
    r = get(client)
    assert (r["total"], r["marked"], r["unmarked"]) == (1, 0, 1)
    assert "finds" not in r["item"] and r["item"]["camera"] is None and r["camera"]["photos"] == 0
    done = put(client, r["item"]["id"], plate(NEAR), plate(FAR), plate(BLURRED, False)).json()
    assert done["camera"] == {"readable": 2, "found": 1, "missed": [FAR], "false": 0}
    r = get(client)
    assert r["item"] is None and r["camera"] == {"photos": 1, "readable": 2, "found": 1, "missed": 1, "false": 0}
    again = get(client, marked=True)["item"]
    assert again["finds"] and len(again["plates"]) == 3 and again["camera"]["missed"] == [FAR]


def test_a_photo_without_plates_counts_as_marked(client, training_dir):
    _, dev = paired(client)
    send(client, dev, frame(640, 360), info={"finds": finds(NEAR)})
    assert put(client, get(client)["item"]["id"]).json()["camera"] == {"readable": 0, "found": 0, "missed": [], "false": 1}
    assert get(client)["marked"] == 1


def test_a_photo_the_camera_did_not_search_is_not_scored(client, training_dir):
    _, dev = paired(client)
    send(client, dev, frame(640, 360))
    assert put(client, get(client)["item"]["id"], plate(NEAR)).json()["camera"] is None
    assert get(client)["camera"]["photos"] == 0


@pytest.mark.parametrize("box", [[0.5, 0.5, 0.4, 0.6], [0, 0, 1.2, 1], [0.1, 0.1, 0.2], [0.1, 0.1, 0.1, 0.2]])
def test_bad_boxes_are_refused(client, training_dir, box):
    _, dev = paired(client)
    send(client, dev, frame(640, 360))
    i = get(client)["item"]["id"]
    assert put(client, i, plate(box)).status_code == 422
    assert get(client)["marked"] == 0


def test_only_staff_and_every_mark_is_logged(client, Session, training_dir):
    _, dev = paired(client)
    send(client, dev, frame(640, 360))
    i = get(client)["item"]["id"]
    for headers in (dev, make_buyer(client)[0], {}):
        assert client.get(MARKS, headers=headers).status_code in (401, 403)
        assert client.get(f"{MARKS}/export", headers=headers).status_code in (401, 403)
        assert client.put(f"{URL}/{i}/plates", json={"plates": []}, headers=headers).status_code in (401, 403)
    assert client.put(f"{URL}/{'0' * 32}/plates", json={"plates": []}, headers=ADMIN).status_code == 404
    put(client, i, plate(NEAR))
    with Session() as db:
        assert db.query(AuditLog).filter_by(action="training.frame_marked", target=i).count() == 1


def test_compare():
    # The same plate reported from two overlapping views is one find, not a find and a false one.
    twice = finds(NEAR, [0.401, 0.501, 0.5, 0.55])
    assert marks.compare([plate(NEAR)], twice) == {"readable": 1, "found": 1, "missed": [], "false": 0}
    # Finding a plate nobody can read is neither right nor wrong.
    assert marks.compare([plate(BLURRED, False)], finds(BLURRED))["false"] == 0
    # Two plates can't both be found by one box.
    beside = [0.41, 0.5, 0.51, 0.55]
    assert marks.compare([plate(NEAR), plate(beside)], finds(NEAR))["missed"] == [beside]


def test_download_is_what_the_trainer_reads(client, training_dir):
    _, dev = paired(client)
    for n in range(3):
        send(client, dev, frame(640, 360, 40 * n), info={"light": "day"})
    first = get(client)["item"]["id"]
    put(client, first, plate(NEAR), plate(BLURRED, False))
    second = get(client)["item"]["id"]
    put(client, second)   # the third stays unmarked and is left out
    z = zipfile.ZipFile(io.BytesIO(client.get(f"{MARKS}/export", headers=ADMIN).content))
    photos = {r["image_path"]: r for r in csv.DictReader(io.StringIO(z.read("photos.csv").decode()))}
    boxes = list(csv.DictReader(io.StringIO(z.read("boxes.csv").decode())))
    assert set(photos) == {f"frames/{first}.jpg", f"frames/{second}.jpg"} <= set(z.namelist())
    assert [(b["image_path"], b["readable"]) for b in boxes] == [(f"frames/{first}.jpg", "1"), (f"frames/{first}.jpg", "0")]
    assert [float(boxes[0][k]) for k in ("x1", "y1", "x2", "y2")] == NEAR


def test_split_keeps_drives_whole_and_both_sides_filled():
    rows = [TrainingFrame(id=f"{n:032x}", drive=f"d{n % 40}") for n in range(400)]
    s = marks.splits(rows)
    assert all(len({s[r.id] for r in rows if r.drive == d}) == 1 for d in {r.drive for r in rows})
    assert 0.05 < sum(v == "val" for v in s.values()) / 400 < 0.4
    for two in range(20):   # with two drives, there is always something to train on and something to check
        pair = [TrainingFrame(id="a" * 32, drive=f"x{two}"), TrainingFrame(id="b" * 32, drive=f"y{two}")]
        assert set(marks.splits(pair).values()) == {"train", "val"}


def test_the_tuning_tab_shows_what_the_first_scan_missed(client, training_dir):
    _, dev = paired(client)
    send(client, dev, frame(640, 360), info={"finds": finds(NEAR), "light": "day"})
    put(client, get(client)["item"]["id"], plate(NEAR), plate(FAR))
    day, night = client.get("/v1/admin/tuning", headers=ADMIN).json()["lights"]
    assert (day["light"], day["first_scan"]["found"], day["first_scan"]["readable"]) == ("day", 1, 2)
    assert night["first_scan"]["readable"] == 0
