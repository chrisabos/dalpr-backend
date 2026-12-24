"""Marking the plates in whole training photos (app/frames.py), to train and check the plate finder.

Staff draw a box around every plate they can see, and flag the ones too small or blurred to read. A photo with no
plates is worth marking too: it teaches the finder what isn't a plate. The console shows what the camera
found only after a photo is saved, because boxes shown up front would hide the misses this is meant to count.
"""
from __future__ import annotations

import csv
import hashlib
import io

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import frames
from .models import TrainingFrame

SAME_PLATE = 0.5    # overlap (intersection over union) from which two boxes are the same plate


def save(row: TrainingFrame, plates: list[dict]) -> None:
    row.plates = plates


def next_photo(db: Session, after: str | None = None, marked: bool = False) -> TrainingFrame | None:
    """The next unmarked (or marked) photo. Ids are random, so any stretch of them is a fair sample of all photos."""
    is_marked = TrainingFrame.plates.is_not(None)
    return db.scalar(select(TrainingFrame).where(is_marked if marked else ~is_marked, TrainingFrame.id > (after or ""))
                     .order_by(TrainingFrame.id).limit(1))


def progress(db: Session) -> dict:
    total = frames.count(db)
    marked = db.scalar(select(func.count()).select_from(TrainingFrame).where(TrainingFrame.plates.is_not(None)))
    return {"total": total, "marked": marked, "unmarked": total - marked}


# ---------------------------------------------------------------- what the camera found and missed

def overlap(a, b) -> float:
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h)


def compare(plates: list[dict], finds: dict) -> dict:
    """What the camera's finder did in one marked photo. ``missed`` lists the boxes of readable plates it didn't
    find. Plates marked unreadable count neither as found nor missed, and finding one isn't false."""
    # The camera searches overlapping parts, so it can report one plate twice: keep the surer box.
    found = []
    for b in sorted(finds["boxes"], key=lambda b: -(b["conf"] or 0)):
        if all(overlap(b["box"], f) < 0.4 for f in found):
            found.append(b["box"])
    pairs = sorted(((overlap(f, p["box"]), i, j) for i, f in enumerate(found) for j, p in enumerate(plates)), reverse=True)
    used, hit = set(), set()
    for much, i, j in pairs:
        if much >= SAME_PLATE and i not in used and j not in hit:
            used.add(i)
            hit.add(j)
    readable = [j for j, p in enumerate(plates) if p["readable"]]
    false = [f for i, f in enumerate(found) if i not in used
             and all(p["readable"] or overlap(f, p["box"]) < 0.1 for p in plates)]
    return {"readable": len(readable), "found": sum(j in hit for j in readable),
            "missed": [plates[j]["box"] for j in readable if j not in hit], "false": len(false)}


def score(db: Session, light: str | None = None) -> dict:
    """How the cameras' finder did over all marked photos it was run on: photos, readable plates, found, missed, false."""
    q = select(TrainingFrame.plates, TrainingFrame.finds).where(TrainingFrame.plates.is_not(None),
                                                                TrainingFrame.finds.is_not(None))
    if light:
        q = q.where(TrainingFrame.light == light)
    out = {"photos": 0, "readable": 0, "found": 0, "missed": 0, "false": 0}
    for plates, finds in db.execute(q):
        c = compare(plates, finds)
        out["photos"] += 1
        out["missed"] += len(c["missed"])
        for k in ("readable", "found", "false"):
            out[k] += c[k]
    return out


# ---------------------------------------------------------------- download for training

def splits(rows: list[TrainingFrame]) -> dict[str, str]:
    """{photo id: "train" or "val"}, "val" (kept for checking) for about a fifth of drives. Photos of one drive look alike, so they
    stay on the same side. With at least two drives, both sides get some."""
    rank = {r.drive or r.id: hashlib.sha256((r.drive or r.id).encode()).digest() for r in rows}
    val = {d for d, h in rank.items() if h[0] < 51}
    if len(rank) > 1 and not val:
        val = {min(rank, key=rank.get)}
    elif len(rank) > 1 and len(val) == len(rank):
        val.remove(max(rank, key=rank.get))
    return {r.id: "val" if (r.drive or r.id) in val else "train" for r in rows}


def sheets(rows: list[TrainingFrame]) -> dict[str, str]:
    """photos.csv and boxes.csv, as dalpr-device ``trainer/data.py`` reads them."""
    photos, boxes = io.StringIO(), io.StringIO()
    p, b = csv.writer(photos, lineterminator="\n"), csv.writer(boxes, lineterminator="\n")
    p.writerow(["image_path", "split", "light", "gain", "shutter_us", "focus_m"])
    b.writerow(["image_path", "x1", "y1", "x2", "y2", "readable"])
    split = splits(rows)
    for r in rows:
        name = f"frames/{r.id}.jpg"
        p.writerow([name, split[r.id], r.light or "", *("" if v is None else v for v in (r.gain, r.shutter_us, r.focus_m))])
        for x in r.plates:
            b.writerow([name, *x["box"], int(x["readable"])])
    return {"photos.csv": photos.getvalue(), "boxes.csv": boxes.getvalue()}


def marked(db: Session) -> list[TrainingFrame]:
    return list(db.scalars(select(TrainingFrame).where(TrainingFrame.plates.is_not(None)).order_by(TrainingFrame.id)))
