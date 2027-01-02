"""Camera tuning: cameras try bundles of settings, staff review the reads, and the best bundle wins.

The score of a bundle is the share of plates that end up read correctly:

    score = plates read correctly, as confirmed by staff / plates the camera's first scan found

The first scan (the plate detector, and the parts of the picture it looks at) is the same in every bundle, so
only what happens around it changes: the camera's shutter, brightness and focus, and how found plates are read.
Not every read gets reviewed, so the score is worked out as (read / found) x (right / reviewed).

It is a climb, in rounds. A round has the best bundle so far and up to ``TRIALS`` others, each with one setting
moved one step. A camera switches between them every few minutes, so they all see the same roads, light and
weather, and every round counts from zero, so nothing is compared with last month's weather. A trial that is
clearly better becomes the best and starts the next round; trials that are clearly worse, or still
no different after a lot of data, are dropped. When no single step from the best is left to try, it is a local
maximum: cameras then simply run it.

Day and night are two separate climbs, each with its own rounds, best bundle and pause button, because what helps in
daylight can hurt in the dark. The camera tells them apart by the height of the sun, and counts nothing around
sunrise and sunset. A camera too old to do that gets no bundles, so it can't mix them up.

What is kept: counts per bundle, and per reviewed sighting whether the read was right. That last link goes when
the sighting is purged (``fold_purged``), leaving only the totals. A training image never says which bundle it
came from, because a bundle's dates would hint at when the picture was taken.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, Field
from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from . import marks
from .db import utcnow
from .models import Sighting, TuningBundle, TuningCount, TuningReview, TuningState, new_id

# What may change, in the order it is tried: (values in order, the camera's own default). Settings and limits
# must match dalpr-device device/tuning.py, which refuses anything else.
# The order: what can't be tried off the road first, and last the two that did worse on labeled photos.
SPACE: dict[str, tuple[list, object]] = {
    "shutter_us": ([250, 500, 1000, 2000], 1000),
    # Dioptres (1 / meters). 0.11 is the operator's choice of 5 to 50 m in focus, blur under a pixel at both
    # ends. 0.3 is a big step on purpose: it only helps if the lens really focuses farther than it is told, which
    # ``dalpr focus-check`` measures exactly. (Smaller steps change the blur by under half a pixel.) It is also the
    # most that cameras accept.
    "lens_position": ([0.08, 0.11, 0.3], 0.11),
    "target_luma": ([80, 110, 140], 110),
    "vote_frames": ([1, 3, 6, 10], 3),
    "vote_wait_s": ([0.5, 1.0, 2.0, 4.0], 1.0),
    "ocr_red_channel": ([False, True], True),
    "ocr_large_model": ([False, True], False),
    "ocr_pad": ([0.0, 0.05], 0.0),
}
# In the dark ``shutter_us`` is only where the camera starts: once its gain is at the maximum it lengthens the
# shutter, up to ``night_shutter_us``. So that is what is tried at night.
SPACES = {
    "day": SPACE,
    "night": {"night_shutter_us": ([2000, 4000, 8000], 4000), **{k: v for k, v in SPACE.items() if k != "shutter_us"}},
}
# Decided by the operator, so not tried: sent with every bundle, so cameras with an older default follow it too.
# (The score could only ever argue for a lower bar: it never counts what the extra wrong reads cost.)
FIXED = {"min_confidence": 0.7}
LIGHTS = {"day": 2, "night": 1}   # name -> id of its tuning_state row (1 was there first, from drives after dark)
# How a plate looked in the camera's picture, and how far one that the first scan found then got (dalpr-device
# device/looks.py and finds.py): no text read, text but never confident enough, or read.
LOOKS = ("clear", "small", "dark", "washed", "blurred")
STAGES = ("unread", "unsure", "read")
STEPS = {f"{look}.{stage}" for look in LOOKS for stage in STAGES} | {"kept"}
TRIALS = 3
ROTATE_S = 180

# When a trial can be judged. Reviews are the scarce part: they are staff's time.
MIN_FOUND, MIN_REVIEWED = 150, 30      # both bundles need this much first
MAX_FOUND, MAX_REVIEWED = 800, 150     # still no clear difference by here: drop the trial
WIN, LOSE = 0.95, 0.10                 # chance that the trial is better
# Shutter, brightness and focus also change how many plates the first scan finds. A bundle must not win by
# finding only the easy ones, so it has to find at least this share of what the best finds per hour.
MIN_FIND_RATE = 0.75

RUNNING = "running"
# Settings that ended in one of these were judged, and aren't tried again.
JUDGED = ("won", "beaten", "worse", "no_difference", "fewer_found", "unsupported")


class CountIn(BaseModel):
    bundle: str = Field(max_length=32)
    found: int = Field(ge=0, le=100_000_000)
    read: int = Field(ge=0, le=100_000_000)
    seconds: int = Field(ge=0, le=1_000_000_000)
    steps: dict[str, Annotated[int, Field(ge=0, le=100_000_000)]] = Field(default={}, max_length=50)


class DeviceTuningIn(BaseModel):
    # The camera's counters only grow; a new run_id means it started again from zero (a reinstall).
    run_id: str = Field(min_length=8, max_length=32)
    counts: list[CountIn] = Field(default=[], max_length=200)
    unsupported: list[str] = Field(default=[], max_length=50, description="Bundles this camera's software can't run")
    by_light: bool = Field(default=False, description="This camera runs each bundle only in its own light, day or night")


class TuningStateIn(BaseModel):
    light: Literal["day", "night"]
    enabled: bool


@dataclass(frozen=True)
class Tally:
    found: int = 0
    read: int = 0
    seconds: int = 0
    reviewed: int = 0
    right: int = 0

    @property
    def score(self) -> float | None:
        if not self.found or not self.reviewed:
            return None
        return self.read / self.found * self.right / self.reviewed

    @property
    def per_hour(self) -> float | None:
        return self.found / (self.seconds / 3600) if self.seconds >= 600 else None


def _key(settings: dict) -> str:
    return json.dumps(settings, sort_keys=True)


def neighbours(settings: dict, light: str = "day") -> list[tuple[dict, str]]:
    """Every bundle one step from ``settings``: [(settings, what changed)]. Defaults are left out of a bundle."""
    out = []
    for name, (values, default) in SPACES[light].items():
        now = settings.get(name, default)
        at = values.index(now) if now in values else values.index(default)
        for i in (at - 1, at + 1):
            if 0 <= i < len(values):
                new = {k: v for k, v in settings.items() if k != name}
                if values[i] != default:
                    new[name] = values[i]
                out.append((new, f"{name}: {json.dumps(now)} to {json.dumps(values[i])}"))
    return out


# ---------------------------------------------------------------- counting

def tallies(db: Session, bundles: list[TuningBundle]) -> dict[str, Tally]:
    ids = [b.id for b in bundles]
    if not ids:
        return {}
    counts = {r[0]: r[1:] for r in db.execute(
        select(TuningCount.bundle_id, func.sum(TuningCount.found), func.sum(TuningCount.read),
               func.sum(TuningCount.seconds)).where(TuningCount.bundle_id.in_(ids)).group_by(TuningCount.bundle_id))}
    reviews = {r[0]: r[1:] for r in db.execute(
        select(TuningReview.bundle_id, func.count(), func.sum(case((TuningReview.right, 1), else_=0)))
        .where(TuningReview.bundle_id.in_(ids)).group_by(TuningReview.bundle_id))}
    out = {}
    for b in bundles:
        found, read, seconds = (int(x or 0) for x in counts.get(b.id, (0, 0, 0)))
        reviewed, right = (int(x or 0) for x in reviews.get(b.id, (0, 0)))
        out[b.id] = Tally(found, read, seconds, reviewed + b.past_reviewed, right + b.past_right)
    return out


def record_counts(db: Session, device_id: str, body: DeviceTuningIn) -> None:
    known = {b.id: b for b in db.scalars(select(TuningBundle).where(
        TuningBundle.id.in_([c.bundle for c in body.counts] + body.unsupported)))}
    for c in body.counts:
        if c.bundle not in known:
            continue
        row = db.get(TuningCount, (c.bundle, device_id, body.run_id))
        if row is None:
            row = TuningCount(bundle_id=c.bundle, device_id=device_id, run_id=body.run_id, found=0, read=0, seconds=0)
            db.add(row)
        # Resends and retries are harmless: the larger value is kept.
        row.found = max(row.found, c.found)
        row.read = max(row.read, min(c.read, c.found))
        row.seconds = max(row.seconds, c.seconds)
        old = row.steps or {}
        row.steps = {k: max(old.get(k, 0), c.steps.get(k, 0)) for k in sorted(STEPS & (set(old) | set(c.steps)))}
    for bundle_id in body.unsupported:
        b = known.get(bundle_id)
        if b is not None and b.status == RUNNING and not b.is_best:
            _end(b, "unsupported")
    db.flush()


def bundle_for(db: Session, bundle_id: str | None) -> str | None:
    """The bundle a camera says a sighting was read with, if it exists."""
    return bundle_id if bundle_id and db.get(TuningBundle, bundle_id) is not None else None


def received(db: Session, bundle_id: str | None) -> None:
    """A plate read with this bundle has arrived."""
    if bundle_id:
        db.execute(update(TuningBundle).where(TuningBundle.id == bundle_id)
                   .values(received=TuningBundle.received + 1).execution_options(synchronize_session=False))


def record_review(db: Session, sighting_id: str | None, plate: str | None) -> None:
    """Staff typed ``plate`` for this sighting's photo, or None when they couldn't read it (which means
    the read isn't confirmed), or ``checks.NOT_A_PLATE``: a wrong read, like any other. Typing it again replaces the earlier answer."""
    s = db.get(Sighting, sighting_id) if sighting_id else None
    if s is None or not s.bundle_id:
        return
    row = db.get(TuningReview, s.id)
    if row is None:
        row = TuningReview(sighting_id=s.id, bundle_id=s.bundle_id)
        db.add(row)
    row.right, row.unreadable, row.look = plate == s.plate, plate is None, s.look
    db.flush()
    advance(db, db.get(TuningBundle, s.bundle_id).light)


def _add_review(looks: dict[str, list[int]], r: TuningReview) -> None:
    """Add a review to {look: [reviewed, right, unreadable]}."""
    t = looks.setdefault(r.look or "unknown", [0, 0, 0])
    t[0] += 1
    t[1] += int(r.right)
    t[2] += int(r.unreadable)


def fold_purged(db: Session) -> int:
    """Add the reviews of purged sightings to their bundle's totals, and drop the link to the sighting."""
    rows = db.scalars(select(TuningReview).where(TuningReview.sighting_id.not_in(select(Sighting.id)))).all()
    for r in rows:
        b = db.get(TuningBundle, r.bundle_id)
        b.past_reviewed += 1
        b.past_right += int(r.right)
        past = {k: list(v) for k, v in (b.past_looks or {}).items()}
        _add_review(past, r)
        b.past_looks = past
        db.delete(r)
    db.flush()
    return len(rows)


# ---------------------------------------------------------------- judging

def chance_better(a: Tally, b: Tally, draws: int = 4000) -> float:
    """How likely it is that ``b``'s true score is higher than ``a``'s, given how little or much was counted."""
    rng = random.Random(0)

    def draw(t: Tally) -> float:
        return (rng.betavariate(t.read + 1, t.found - t.read + 1)
                * rng.betavariate(t.right + 1, t.reviewed - t.right + 1))
    return sum(draw(b) > draw(a) for _ in range(draws)) / draws


def judge(best: Tally, trial: Tally) -> str | None:
    """"won", or why the trial is dropped, or None while it's too early to say."""
    if min(best.found, trial.found) < MIN_FOUND or min(best.reviewed, trial.reviewed) < MIN_REVIEWED:
        return None
    if best.per_hour and trial.per_hour and trial.per_hour < MIN_FIND_RATE * best.per_hour:
        return "fewer_found"
    chance = chance_better(best, trial)
    if chance >= WIN:
        return "won"
    if chance <= LOSE:
        return "worse"
    if min(best.found, trial.found) >= MAX_FOUND and min(best.reviewed, trial.reviewed) >= MAX_REVIEWED:
        return "no_difference"
    return None


def _end(b: TuningBundle, status: str) -> None:
    b.status, b.ended_at = status, utcnow()


def _state(db: Session, light: str) -> TuningState:
    db.flush()
    row = db.scalars(select(TuningState).where(TuningState.id == LIGHTS[light]).with_for_update()).first()
    if row is None:
        row = TuningState(id=LIGHTS[light], enabled=True, round=0)
        db.add(row)
        db.flush()
    return row


def running(db: Session, light: str) -> list[TuningBundle]:
    """The bundles of the current round, the best first."""
    return list(db.scalars(select(TuningBundle).where(TuningBundle.status == RUNNING, TuningBundle.light == light)
                           .order_by(TuningBundle.is_best.desc(), TuningBundle.position)))


def _start_round(db: Session, light: str, settings: dict, next_up: list[tuple[dict, str]]) -> None:
    state = _state(db, light)
    state.round += 1
    rows = [(settings, "", True)] + [(s, change, False) for s, change in next_up]
    for i, (s, change, is_best) in enumerate(rows):
        db.add(TuningBundle(id=new_id()[:12], light=light, round=state.round, position=i, is_best=is_best, settings=s, change=change,
                            status=RUNNING, past_reviewed=0, past_right=0))
    db.flush()


def _next_up(db: Session, light: str, settings: dict) -> list[tuple[dict, str]]:
    judged = {_key(s) for s in db.scalars(select(TuningBundle.settings).where(
        TuningBundle.status.in_(JUDGED), TuningBundle.light == light,
        TuningBundle.round > _state(db, light).void_round))}
    left = [n for n in neighbours(settings, light) if _key(n[0]) not in judged]
    # One step per setting first, so a round doesn't spend all its trials on one setting.
    first, rest, names = [], [], set()
    for n in left:
        name = n[1].split(":")[0]
        (rest if name in names else first).append(n)
        names.add(name)
    return (first + rest)[:TRIALS]


def advance(db: Session, light: str) -> None:
    """Judge the running trials, and start the next round when this one is settled."""
    state = _state(db, light)
    now = running(db, light)
    if not now:
        _start_round(db, light, {}, _next_up(db, light, {}))
        return
    best, trials = now[0], now[1:]
    space = SPACES[light]
    if any(set(b.settings) - set(space) for b in now):  # trying something that is no longer tried in this light
        for b in now:
            _end(b, "restarted")
        db.flush()
        settings = {k: v for k, v in best.settings.items() if k in space}
        _start_round(db, light, settings, _next_up(db, light, settings))
        return
    if state.enabled and trials:
        t = tallies(db, now)
        verdicts = {b.id: judge(t[best.id], t[b.id]) for b in trials}
        winners = [b for b in trials if verdicts[b.id] == "won"]
        if winners:
            winner = max(winners, key=lambda b: t[b.id].score)
            for b in trials:
                verdict = verdicts[b.id]
                _end(b, "won" if b is winner else "stopped" if verdict in (None, "won") else verdict)
            _end(best, "beaten")
            db.flush()
            _start_round(db, light, winner.settings, _next_up(db, light, winner.settings))
            return
        for b in trials:
            if verdicts[b.id]:
                _end(b, verdicts[b.id])
        db.flush()
    if state.enabled and not any(b.status == RUNNING for b in trials):
        next_up = _next_up(db, light, best.settings)
        if next_up:  # else: a local maximum, and the best simply keeps running
            _end(best, "kept")
            _start_round(db, light, best.settings, next_up)


# ---------------------------------------------------------------- views

def plan(db: Session, by_light: bool) -> dict:
    """What a camera should run: the bundles to rotate through in each light, or only the best of a light whose
    test is paused. Nothing for a camera that doesn't tell day from night: it keeps its own settings."""
    out = []
    for light in LIGHTS if by_light else ():
        advance(db, light)
        now = running(db, light)
        if not _state(db, light).enabled:
            now = now[:1]
        out += [{"id": b.id, "light": light, "settings": {**b.settings, **FIXED}} for b in now]
    return {"rotate_s": ROTATE_S, "bundles": out}


def _looks(db: Session, bundles: list[TuningBundle]) -> dict[str, dict[str, int]]:
    """{bundle id: {look: plates found}}, for how many of a bundle's plates were blurred. Unlike the score, this
    needs nobody to check a read."""
    out: dict[str, dict[str, int]] = {b.id: {} for b in bundles}
    for row in db.scalars(select(TuningCount).where(TuningCount.bundle_id.in_(list(out)))):
        for k, n in (row.steps or {}).items():
            look, _, stage = k.partition(".")
            if stage:
                out[row.bundle_id][look] = out[row.bundle_id].get(look, 0) + n
    return out


def _view(b: TuningBundle, t: Tally, looks: dict[str, int]) -> dict:
    total = sum(looks.values())
    return {"blurred": round(looks.get("blurred", 0) / total, 4) if total else None, "id": b.id, "round": b.round, "is_best": b.is_best, "status": b.status, "change": b.change,
            "settings": b.settings, "found": t.found, "read": t.read, "reviewed": t.reviewed, "right": t.right,
            "score": round(t.score, 4) if t.score is not None else None,
            "found_per_hour": round(t.per_hour, 1) if t.per_hour is not None else None,
            "started_at": b.created_at, "ended_at": b.ended_at}


def steps(db: Session, bundles: list[TuningBundle]) -> dict:
    """Where plates are lost in this round, from the camera's first scan to a read that staff confirmed. The camera's
    counts are of plates whose pass is over; those from cameras before 0.21.0 have no steps and are left out."""
    ids = [b.id for b in bundles]
    sums: dict[str, int] = {}
    for row in db.scalars(select(TuningCount).where(TuningCount.bundle_id.in_(ids))):
        for k, n in (row.steps or {}).items():
            sums[k] = sums.get(k, 0) + n
    reviews: dict[str, list[int]] = {}
    for b in bundles:
        for look, t in (b.past_looks or {}).items():
            reviews[look] = [x + y for x, y in zip(reviews.get(look, [0, 0, 0]), t)]
    for r in db.scalars(select(TuningReview).where(TuningReview.bundle_id.in_(ids))):
        _add_review(reviews, r)
    looks = []
    for look in LOOKS:
        unread, unsure, read = (sums.get(f"{look}.{s}", 0) for s in STAGES)
        reviewed, right, unreadable = reviews.get(look, [0, 0, 0])
        looks.append({"look": look, "found": unread + unsure + read, "text": unsure + read, "read": read,
                      "reviewed": reviewed, "right": right, "unreadable": unreadable})
    total = {k: sum(x[k] for x in looks) for k in ("found", "text", "read", "reviewed", "right", "unreadable")}
    return {**total, "kept": sums.get("kept", 0), "received": sum(b.received for b in bundles), "looks": looks}


def summary(db: Session) -> dict:
    """For the operator console, for day and for night: the current round, what is still needed, and past rounds."""
    return {"lights": [_summary(db, light) for light in LIGHTS]}


def _summary(db: Session, light: str) -> dict:
    advance(db, light)
    state, now = _state(db, light), running(db, light)
    past = list(db.scalars(select(TuningBundle).where(TuningBundle.status != RUNNING, TuningBundle.light == light)
                           .order_by(TuningBundle.round.desc(), TuningBundle.position).limit(60)))
    t, looks = tallies(db, now + past), _looks(db, now + past)
    bundles = []
    for b in now:
        v = _view(b, t[b.id], looks[b.id])
        v["needs_found"] = max(0, MIN_FOUND - t[b.id].found)
        v["needs_reviews"] = max(0, MIN_REVIEWED - t[b.id].reviewed)
        if not b.is_best and not (v["needs_found"] or v["needs_reviews"] or now[0].id == b.id):
            v["chance_better"] = round(chance_better(t[now[0].id], t[b.id]), 2)
        bundles.append(v)
    return {"light": light, "defaults": {**{k: d for k, (_, d) in SPACES[light].items()}, **FIXED}, "enabled": state.enabled, "round": state.round,
            "at_maximum": len(now) == 1 and state.enabled, "bundles": bundles, "steps": steps(db, now),
            "first_scan": marks.score(db, light),
            "past": [_view(b, t[b.id], looks[b.id]) for b in past]}


def start_over(db: Session) -> None:
    """The camera itself has changed (its focus corrected, its glass cleaned, a new lens), so what was measured before
    says little about it now: test everything again, by day and by night, from the camera's default settings."""
    for light in LIGHTS:
        state = _state(db, light)
        for b in running(db, light):
            _end(b, "restarted")
        state.void_round = state.round
        db.flush()
        _start_round(db, light, {}, _next_up(db, light, {}))


def set_enabled(db: Session, light: str, enabled: bool) -> None:
    _state(db, light).enabled = enabled
    db.flush()
