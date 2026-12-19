"""Operator console: scan heat map and the latest uploaded plates."""
import gzip
import json

from tests.conftest import ADMIN, AUSTIN_TX, jpeg, make_contributor, report


def test_heatmap_counts_reads_per_cell_and_leaves_out_rejected(client):
    h, _ = make_contributor(client, "map@example.com")
    for i, p in enumerate(["AAA111", "BBB222", "CCC333"]):
        report(client, h, plate=p, minutes_ago=10 + i)
    report(client, h, plate="DDD444", lat=AUSTIN_TX[0] + 0.05, minutes_ago=30)
    newest = client.get("/v1/admin/sightings/recent?limit=1", headers=ADMIN).json()[0]
    r = client.get("/v1/admin/sightings/heatmap?days=7", headers=ADMIN)
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["total"] == 4 and not m["truncated"]
    cells = sorted(m["cells"], key=lambda c: -c[2])
    assert cells[0] == [round(AUSTIN_TX[0], 3), round(AUSTIN_TX[1], 3), 3]
    # No plate or driver in the map data, only places and counts.
    assert "AAA111" not in r.text and all(len(c) == 3 for c in cells)

    client.post(f"/v1/admin/sightings/{newest['id']}/review", headers=ADMIN, json={"accept": False})
    assert client.get("/v1/admin/sightings/heatmap", headers=ADMIN).json()["total"] == 3


def test_heatmap_day_window(client):
    h, _ = make_contributor(client, "old@example.com")
    report(client, h, plate="OLD111", minutes_ago=60 * 30)
    report(client, h, plate="NEW111", minutes_ago=5)
    assert client.get("/v1/admin/sightings/heatmap?days=1", headers=ADMIN).json()["total"] == 1
    assert client.get("/v1/admin/sightings/heatmap?days=0", headers=ADMIN).json()["total"] == 2


def test_recent_plates_newest_first_with_photo_and_audited(client):
    h, _ = make_contributor(client, "recent@example.com")
    ids = [report(client, h, plate=f"PL{i:04d}", minutes_ago=5)["sighting_id"] for i in range(12)]
    assert client.put(f"/v1/sightings/{ids[-1]}/photo", content=jpeg(b"p"),
                      headers={**h, "Content-Type": "image/jpeg"}).status_code == 200
    rows = client.get("/v1/admin/sightings/recent", headers=ADMIN).json()
    assert len(rows) == 10
    assert [r["plate"] for r in rows] == [f"PL{i:04d}" for i in range(11, 1, -1)]
    top = rows[0]
    assert top["driver_email"] == "recent@example.com" and top["photo_url"] and top["lat"] == AUSTIN_TX[0]
    assert rows[1]["photo_url"] is None
    log = client.get("/v1/admin/audit?limit=5", headers=ADMIN).json()
    seen = [a for a in log if a["action"] == "sightings.recent_viewed"]
    assert seen and seen[0]["detail"]["plates"][0] == "PL0011"


def test_map_and_recent_are_staff_only(client):
    h, _ = make_contributor(client, "nosy@example.com")
    for path in ("/v1/admin/sightings/heatmap", "/v1/admin/sightings/recent", "/v1/admin/map/states"):
        assert client.get(path, headers=h).status_code == 403
        assert client.get(path).status_code == 401


def test_state_outlines_served_small_and_gzipped(client):
    r = client.get("/v1/admin/map/states", headers={**ADMIN, "Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers["content-encoding"] == "gzip"
    fc = r.json()  # the test client undoes the gzip
    codes = {f["properties"]["code"] for f in fc["features"]}
    assert {"TX", "GA", "CA"} <= codes
    plain = client.get("/v1/admin/map/states", headers={**ADMIN, "Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and json.loads(plain.content)["type"] == "FeatureCollection"
    assert len(gzip.compress(plain.content)) < 120_000
