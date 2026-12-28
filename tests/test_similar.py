"""Similar plates in the agency's plate check: leads for a person, never treated as matches."""
import pytest

from app import similar
from tests.conftest import ADMIN, buy, make_buyer, make_contributor, report
from tests.test_taskings import make_agency


def check(client, h, plate="ABC1234", **params):
    return client.get(f"/v1/plates/{plate}/availability", headers=h,
                      params={"purpose": "law_enforcement", "similar": True, **params})


def plates(r):
    assert r.status_code == 200, r.text
    return [s["plate"] for s in r.json()["similar"]]


@pytest.mark.parametrize("typed,other,expected", [
    ("ABC1234", "ABC1234", None),
    ("ABC1234", "A8C1234", 1),     # B read as 8
    ("ABC1234", "A8C4234", 2),     # and 1 read as 4
    ("ABC1234", "ABC1239", 3),     # one unrelated character
    ("ABC1234", "ABC123", 3),      # one missing
    ("ABC1234", "ABC12X34", 3),    # one extra
    ("ABC1234", "A8C1239", 4),     # a look-alike and an unrelated one
    ("ABC1234", "ABC1299", 5),     # two unrelated characters
    ("ABC1234", "BAC1234", 5),     # two swapped around
    ("ABC1234", "ABC1999", None),  # three changed
    ("ABC1234", "A8C1999", None),  # three, one a look-alike
    ("ABC1234", "ABX123", None),   # one missing and one changed
    ("ABC1234", "ABC12", None),
])
def test_closeness(typed, other, expected):
    assert similar.closeness(typed, other) == expected
    assert similar.closeness(other, typed) == expected


def test_similar_plates_are_listed_apart_from_the_exact_answer_closest_first(client):
    c, _ = make_contributor(client, "a@example.com")
    for p in ("ABC1299", "A8C1239", "ABC1239", "A8C1234", "XYZ9999"):
        assert report(client, c, plate=p)["result"] == "accepted"
    h, _, _ = make_agency(client)
    r = check(client, h, "abc-1234")
    assert plates(r) == ["A8C1234", "ABC1239", "A8C1239", "ABC1299"]
    body = r.json()
    assert body["plate"] == "ABC1234" and body["available"] is False and body["similar_more"] is False
    assert '"lat"' not in r.text and '"observed_at"' not in r.text  # where and when only come with a lookup
    # The exact plate is the answer itself, not one of the similar ones.
    report(client, c, plate="ABC1234")
    r = check(client, h)
    assert r.json()["available"] is True and "ABC1234" not in plates(r)


def test_similar_is_only_for_police_and_only_when_asked(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="A8C1234")
    h, _, _ = make_agency(client)
    plain = client.get("/v1/plates/ABC1234/availability", params={"purpose": "law_enforcement"}, headers=h).json()
    assert "similar" not in plain
    repo, _ = make_buyer(client)
    assert check(client, repo, purpose="vehicle_repossession").status_code == 403


def test_similar_plates_follow_the_same_rules_as_a_lookup(client, monkeypatch):
    from app import jurisdiction
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="A8C1234")
    report(client, c, plate="ABC1239")
    h, _, _ = make_agency(client)
    assert len(plates(check(client, h))) == 2
    r = client.post("/v1/admin/suppressions", json={"plate": "A8C1234", "reason": "owner opt-out"}, headers=ADMIN)
    assert r.status_code in (200, 201), r.text
    assert plates(check(client, h)) == ["ABC1239"]
    monkeypatch.setattr(jurisdiction, "sale_denial", lambda *a, **k: "not allowed here")
    assert plates(check(client, h)) == []


def test_short_plates_get_none_and_long_lists_are_cut(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="ABC2")
    for ch in "ABCDEFGHJKLMNPQRSTUVW":
        report(client, c, plate=f"XYZ123{ch}")
    h, _, _ = make_agency(client)
    assert plates(check(client, h, "ABC1")) == []
    r = check(client, h, "XYZ1239")
    assert len(plates(r)) == similar.MAX_RESULTS and r.json()["similar_more"] is True


def test_a_similar_plate_is_looked_up_as_itself_and_the_log_says_what_was_typed(client):
    c, _ = make_contributor(client, "a@example.com")
    report(client, c, plate="A8C1234")
    h, _, _ = make_agency(client)
    check(client, h)
    assert buy(client, h, plate="ABC1234", purpose="law_enforcement").status_code == 404  # never swapped in
    r = client.post("/v1/purchases", headers=h, json={
        "plate": "A8C1234", "searched_plate": "abc 1234", "purpose": "law_enforcement",
        "case_reference": "CASE-42", "idempotency_key": "idem-key-0002"})
    assert r.status_code == 201 and r.json()["plate"] == "A8C1234", r.text
    log = client.get("/v1/admin/audit", headers=ADMIN).json()
    seen = next(e for e in log if e["action"] == "plate.availability")
    done = next(e for e in log if e["action"] == "purchase.completed")
    assert seen["target"] == "ABC1234" and seen["detail"]["similar"] == ["A8C1234"]
    assert done["target"] == "A8C1234" and done["detail"]["searched_plate"] == "ABC1234"
