from datetime import timedelta

from sqlalchemy import update

from app.db import utcnow
from app.models import Sighting
from tests.conftest import ADMIN, buy, jpeg, make_buyer, make_contributor, report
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
    assert img.status_code == 200 and img.headers["content-type"] == "image/jpeg"
    assert img.content == jpeg(b"car") and "no-store" in img.headers["cache-control"]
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
    assert sorted(p.name for p in photo_dir.iterdir()) == [f"{new}.jpg"]           # old one deleted
    assert put_photo(client, c1, old).json()["error"] == "newer_photo_exists"       # can't come back
    pid = buy(client, b).json()["purchase_id"]
    assert client.get(f"/v1/purchases/{pid}/photo", headers=b).content == jpeg(b"new")
    # Another plate is unaffected.
    other = report(client, c1, plate="XYZ789", lat=30.5)["sighting_id"]
    assert put_photo(client, c1, other).status_code == 200 and len(list(photo_dir.iterdir())) == 2


def test_upload_rules(client):
    c, _ = make_contributor(client, "a@example.com")
    other, _ = make_contributor(client, "b@example.com")
    sid = report(client, c)["sighting_id"]
    assert put_photo(client, other, sid).status_code == 404                         # not your sighting
    assert put_photo(client, c, sid, b"GIF89a" + b"x" * 500).status_code == 422     # not a JPEG
    assert put_photo(client, c, sid, jpeg(size=400_000)).status_code == 413
    assert client.put(f"/v1/sightings/{sid}/photo", headers={**c, "Content-Type": "image/png"},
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
    assert client.get(f"/v1/taskings/{tid}/photo", headers=h).content == jpeg(b"wanted")
    assert client.get(f"/v1/taskings/{tid}", headers=h).json()["latest_sighting"]["photo_url"]
    assert "tasking.photo_viewed" in actions(client, target="WANTED1")


def test_admin_can_review_flagged_photo(client):
    c, _ = make_contributor(client, "a@example.com")
    sid = report(client, c)["sighting_id"]
    put_photo(client, c, sid)
    assert client.get(f"/v1/admin/sightings/{sid}/photo", headers=ADMIN).status_code == 200
