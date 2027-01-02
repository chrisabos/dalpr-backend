"""Camera tuning: bundles out, counts and reviews in, and a climb that stops at a local maximum."""
import pytest
from sqlalchemy import select

from app import tuning
from app.models import Sighting, TuningBundle, TuningReview
from app.tuning import MAX_FOUND, MAX_REVIEWED, MIN_FOUND, MIN_REVIEWED, Tally, chance_better, judge, neighbours
from tests.conftest import ADMIN, jpeg, now_iso
from tests.test_metrics import paired
from tests.test_photos import put_photo
from tests.test_training import expire, label, queue

RUN = "run-00000001"


def sync(client, dev, counts=(), run=RUN, unsupported=(), light="day"):
    r = client.post("/v1/device/tuning", headers=dev, json={
        "run_id": run, "unsupported": list(unsupported), "by_light": True,
        "counts": [dict(zip(("bundle", "found", "read", "seconds"), c)) for c in counts]})
    assert r.status_code == 200, r.text
    p = r.json()
    return {**p, "bundles": [b for b in p["bundles"] if b["light"] == light]}


def of(body, light="day"):
    return next(t for t in body["lights"] if t["light"] == light)


def summary(client, light="day"):
    r = client.get("/v1/admin/tuning", headers=ADMIN)
    assert r.status_code == 200, r.text
    return of(r.json(), light)


def read_plate(client, dev, bundle, plate="ABC123"):
    r = client.post("/v1/sightings", headers=dev, json={"sightings": [
        {"plate": plate, "observed_at": now_iso(5), "lat": 30.27, "lon": -97.74, "bundle": bundle}]}).json()[0]
    assert r["result"] == "accepted", r
    assert put_photo(client, dev, r["sighting_id"], jpeg(plate.encode())).status_code == 200
    return r["sighting_id"]


def changes(bundle):
    """A bundle's own settings, without those every camera gets."""
    return {k: v for k, v in bundle["settings"].items() if k not in tuning.FIXED}


def test_first_plan_is_the_defaults_and_three_single_changes(client):
    _, dev = paired(client)
    p = sync(client, dev)
    assert p["rotate_s"] == 180 and [len(changes(b)) for b in p["bundles"]] == [0, 1, 1, 1]
    assert len({next(iter(changes(b))) for b in p["bundles"][1:]}) == 3   # three different settings
    assert sync(client, dev) == p                                           # the same until something is decided


def test_reviews_decide_right_or_wrong_and_survive_the_purge_as_totals(client, Session):
    _, dev = paired(client)
    b = sync(client, dev)["bundles"][1]["id"]
    for i, plate in enumerate(("AAA111", "BBB222", "CCC333")):
        read_plate(client, dev, b, plate)
    ids = {i["guess"]: i["id"] for i in queue(client)}
    label(client, ids["AAA111"], "AAA111")
    label(client, ids["BBB222"], "BBB222")
    label(client, ids["BBB222"], "BBB22Z")                                          # corrected: replaces the answer
    client.delete(f"/v1/admin/training/images/{ids['CCC333']}", headers=ADMIN)      # couldn't read it: not confirmed
    sync(client, dev, [(b, 10, 6, 3600)])

    def row():
        return next(x for x in summary(client)["bundles"] if x["id"] == b)
    assert (row()["right"], row()["reviewed"], row()["found"]) == (1, 3, 10)
    assert row()["score"] == pytest.approx(0.2)
    expire(client, Session)
    with Session() as db:
        assert not db.scalars(select(TuningReview)).all() and not db.scalars(select(Sighting)).all()
    assert (row()["right"], row()["reviewed"]) == (1, 3)
    label(client, queue(client)[0]["id"] if queue(client) else ids["AAA111"], "ZZZ999")  # after the purge: no effect
    assert (row()["right"], row()["reviewed"]) == (1, 3)


def test_images_being_compared_come_first(client):
    _, dev = paired(client)
    b = sync(client, dev)["bundles"][0]["id"]
    for i in range(6):
        read_plate(client, dev, b if i % 2 else None, f"PLT{i}00")
    assert {i["guess"] for i in queue(client)[:3]} == {"PLT100", "PLT300", "PLT500"}


def test_unknown_bundle_is_ignored_but_the_sighting_kept(client, Session):
    _, dev = paired(client)
    read_plate(client, dev, "nope")
    with Session() as db:
        assert db.scalars(select(Sighting)).one().bundle_id is None
    sync(client, dev, [("nope", 5, 5, 60)])


def test_counts_only_grow_and_a_reinstalled_camera_adds_to_them(client):
    _, dev = paired(client)
    b = sync(client, dev)["bundles"][0]["id"]
    sync(client, dev, [(b, 10, 5, 100)])
    sync(client, dev, [(b, 8, 4, 90)])               # an old resend
    sync(client, dev, [(b, 3, 9, 50)], run="run-00000002")  # can't read more than it found
    row = summary(client)["bundles"][0]
    assert (row["found"], row["read"]) == (13, 8)


def test_judging():
    best = Tally(400, 200, 36000, 60, 48)
    assert judge(best, Tally(MIN_FOUND - 1, 149, 9000, 60, 60)) is None
    assert judge(best, Tally(400, 390, 36000, MIN_REVIEWED - 1, 29)) is None
    assert judge(best, Tally(400, 300, 36000, 60, 54)) == "won"
    assert judge(best, Tally(400, 100, 36000, 60, 48)) == "worse"
    assert judge(best, Tally(400, 201, 36000, 60, 48)) is None
    assert judge(best, Tally(200, 190, 36000, 60, 58)) == "fewer_found"  # better share of far fewer plates
    big = Tally(MAX_FOUND, 400, 72000, MAX_REVIEWED, 120)
    assert judge(big, big) == "no_difference"
    assert chance_better(best, best) == pytest.approx(0.5, abs=0.03)


def feed(client, Session, dev, rates):
    """One round's worth of data: ``rates(settings)`` is the share of found plates each bundle reads right."""
    plan = sync(client, dev)["bundles"]
    n = MAX_FOUND
    with Session() as db:
        for b in plan:
            row = db.get(TuningBundle, b["id"])
            row.past_reviewed, row.past_right = MAX_REVIEWED, MAX_REVIEWED
        db.commit()
    return sync(client, dev, [(b["id"], n, int(n * rates(b["settings"])), 36000) for b in plan])["bundles"]


def test_climbs_to_the_best_bundle_and_stops(client, Session):
    _, dev = paired(client)
    good = {"shutter_us": 250, "vote_frames": 6}

    def rates(s):  # each step towards ``good`` adds 10 points
        steps = 0
        for name, target in good.items():
            values, default = tuning.SPACE[name]
            steps += abs(values.index(s.get(name, default)) - values.index(target))
        return 0.9 - 0.1 * steps - 0.1 * sum(k not in good for k in s)
    for _ in range(60):
        feed(client, Session, dev, rates)
        s = summary(client)
        if s["at_maximum"]:
            break
    assert s["at_maximum"] and s["bundles"][0]["settings"] == good
    assert len(sync(client, dev)["bundles"]) == 1
    with Session() as db:  # nothing judged was tried twice
        judged = [tuning._key(b.settings) for b in db.scalars(select(TuningBundle)) if b.status in tuning.JUDGED and not b.is_best]
    assert len(judged) == len(set(judged))


def test_paused_cameras_run_only_the_best(client):
    _, dev = paired(client)
    best = sync(client, dev)["bundles"][0]
    r = client.post("/v1/admin/tuning", headers=ADMIN, json={"light": "day", "enabled": False})
    assert of(r.json())["enabled"] is False and of(r.json())["at_maximum"] is False
    assert of(r.json(), "night")["enabled"] and len(sync(client, dev, light="night")["bundles"]) == 4
    assert sync(client, dev)["bundles"] == [best]
    client.post("/v1/admin/tuning", headers=ADMIN, json={"light": "day", "enabled": True})
    assert len(sync(client, dev)["bundles"]) == 4


def test_a_bundle_the_camera_cannot_run_is_dropped(client):
    _, dev = paired(client)
    p = sync(client, dev)["bundles"]
    after = sync(client, dev, unsupported=[p[0]["id"], p[1]["id"]])["bundles"]
    assert [b["id"] for b in after] == [p[0]["id"], p[2]["id"], p[3]["id"]]  # the best always stays


def test_every_neighbour_is_one_step_and_leaves_out_defaults():
    for s, change in neighbours({"shutter_us": 500}):
        name = change.split(":")[0]
        assert s.get(name) != tuning.SPACE[name][1] and set(s) <= {"shutter_us", name}
    assert {} in [s for s, _ in neighbours({"shutter_us": 500})]


def test_needs_a_camera_key_and_staff(client):
    b, dev = paired(client)
    body = {"run_id": RUN}
    assert client.post("/v1/device/tuning", json=body).status_code == 401
    assert b.post("/v1/device/tuning", body).status_code == 403
    assert client.get("/v1/admin/tuning", headers=dev).status_code == 403


def test_day_and_night_are_judged_apart(client, Session):
    _, dev = paired(client)
    day, night = sync(client, dev)["bundles"], sync(client, dev, light="night")["bundles"]
    assert {"shutter_us": 500} in [changes(b) for b in day]
    assert {"night_shutter_us": 2000} in [changes(b) for b in night]
    assert not {b["id"] for b in day} & {b["id"] for b in night}
    with Session() as db:   # at night the first trial is clearly worse
        for b in night:
            db.get(TuningBundle, b["id"]).past_reviewed = 100
            db.get(TuningBundle, b["id"]).past_right = 0 if b is night[1] else 90
        db.commit()
    sync(client, dev, [(b["id"], 400, 300, 36000) for b in night])
    assert summary(client, "night")["past"][0]["settings"] == changes(night[1])
    assert sync(client, dev)["bundles"] == day and not summary(client)["past"]      # still being tried by day


def test_a_camera_that_cannot_tell_day_from_night_gets_no_bundles(client):
    _, dev = paired(client)
    r = client.post("/v1/device/tuning", headers=dev, json={"run_id": RUN})
    assert r.status_code == 200 and r.json()["bundles"] == []


def test_results_from_before_the_split_are_set_aside_as_night(client):
    """The bundles and the state row (id 1) of a server that ran one test for everything, then both tests start fresh."""
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.orm import Session as S
    from app.db import ADDED_COLUMNS, Base, add_missing_columns
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    row = ("INSERT INTO tuning_bundles (id, round, position, is_best, settings, change, status, past_reviewed, past_right,"
           " created_at) VALUES ('{}', 1, {}, {}, '{}', '{}', 'running', 98, 3, '2026-12-24 01:00:00')")
    with eng.begin() as c:
        for table, column, _ in ADDED_COLUMNS:
            if table.startswith("tuning"):
                c.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        c.execute(text("INSERT INTO tuning_state (id, enabled, round) VALUES (1, 0, 1)"))
        c.exec_driver_sql(row.format("best", 0, 1, "{}", ""))
        c.exec_driver_sql(row.format("fast", 1, 0, '{"shutter_us": 500}', "shutter_us: 1000 to 500"))
    add_missing_columns(eng)
    assert "light" in {c["name"] for c in inspect(eng).get_columns("tuning_bundles")}
    with S(eng) as db:
        s = tuning.summary(db)
    day, night = of(s), of(s, "night")
    assert [(b["id"], b["status"], b["reviewed"]) for b in night["past"]] == [("best", "restarted", 98), ("fast", "restarted", 98)]
    assert night["round"] == 2 and night["enabled"] is False                # a pause carries over to night
    assert day["enabled"] and not day["past"]
    for t in (day, night):
        assert len(t["bundles"]) == 4 and all(b["reviewed"] == 0 for b in t["bundles"])


def test_steps_show_where_plates_are_lost(client, Session):
    _, dev = paired(client)
    plan = sync(client, dev)["bundles"]
    for i, (plate, look) in enumerate((("AAA111", "clear"), ("BBB222", "dark"), ("CCC333", "dark"), ("DDD444", None), ("EEE555", "?"))):
        r = client.post("/v1/sightings", headers=dev, json={"sightings": [
            {"plate": plate, "observed_at": now_iso(5), "lat": 30.27, "lon": -97.74, "bundle": plan[i % 2]["id"], "look": look}]}).json()[0]
        assert put_photo(client, dev, r["sighting_id"], jpeg(plate.encode())).status_code == 200
    ids = {i["guess"]: i["id"] for i in queue(client)}
    label(client, ids["AAA111"], "AAA111")
    label(client, ids["BBB222"], "BBB22Z")
    client.delete(f"/v1/admin/training/images/{ids['CCC333']}", headers=ADMIN)

    def report(b, **steps):
        r = client.post("/v1/device/tuning", headers=dev, json={"run_id": RUN, "by_light": True, "counts": [
            {"bundle": b["id"], "found": 12, "read": 4, "seconds": 600, "steps": steps}]})
        assert r.status_code == 200, r.text
    report(plan[0], **{"clear.read": 2, "dark.unread": 5, "kept": 2, "made.up": 9})
    report(plan[0], **{"clear.read": 1})                                    # an old resend
    report(plan[1], **{"dark.read": 2, "dark.unsure": 3, "kept": 1})
    want = {"found": 12, "text": 7, "read": 4, "kept": 3, "received": 3, "reviewed": 3, "right": 1, "unreadable": 1}

    def check():
        s = summary(client)["steps"]
        assert {k: s[k] for k in want} == want
        dark = next(x for x in s["looks"] if x["look"] == "dark")
        assert dark == {"look": "dark", "found": 10, "text": 5, "read": 2, "reviewed": 2, "right": 0, "unreadable": 1}
    check()
    assert {b["id"]: b["blurred"] for b in summary(client)["bundles"]}[plan[0]["id"]] == 0
    report(plan[2], **{"clear.read": 1, "blurred.unread": 2, "blurred.read": 1, "kept": 2})
    assert [b["blurred"] for b in summary(client)["bundles"]] == [0, 0, 0.75, None]
    want.update(found=16, text=9, read=6, kept=5)
    expire(client, Session)
    check()                                                                 # totals outlive the sightings
    assert summary(client, "night")["steps"]["found"] == 0


def test_every_camera_gets_the_operators_confidence_bar(client, Session):
    """A test of another bar, begun before it was fixed, ends, and no bundle of the new round lowers it."""
    _, dev = paired(client)
    old = sync(client, dev)["bundles"]
    with Session() as db:
        db.get(TuningBundle, old[1]["id"]).settings = {"min_confidence": 0.4}
        db.commit()
    new = sync(client, dev)["bundles"]
    assert new and all(b["settings"]["min_confidence"] == 0.7 for b in new)
    light = old[1]["light"]
    assert not {b["id"] for b in old if b["light"] == light} & {b["id"] for b in new}
    assert {b["id"] for b in old if b["light"] != light} <= {b["id"] for b in new}
    assert "min_confidence" not in tuning.SPACE and summary(client)["defaults"]["min_confidence"] == 0.7


def test_start_over_after_the_camera_changed(client, Session):
    """Both tests count from zero again, and what lost before the change is tried again."""
    _, dev = paired(client)
    sync(client, dev)
    with Session() as db:
        first = tuning.running(db, "day")
        tuning._end(first[1], "worse")
        lost, night = first[1].settings, [b.id for b in tuning.running(db, "night")]
        db.commit()
    assert client.post("/v1/admin/tuning/start-over").status_code in (401, 403)
    r = client.post("/v1/admin/tuning/start-over", headers=ADMIN)
    assert r.status_code == 200, r.text
    day = of(r.json())
    assert day["round"] == 2 and len(day["bundles"]) == 4 and not any(b["found"] for b in day["bundles"])
    assert lost in [b["settings"] for b in day["bundles"]]
    assert {b["status"] for b in day["past"]} == {"worse", "restarted"}
    assert not set(night) & {b["id"] for b in of(r.json(), "night")["bundles"]}
    assert {b["id"] for b in sync(client, dev)["bundles"]} == {b["id"] for b in day["bundles"]}
