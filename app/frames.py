"""Training photos: whole camera frames, taken about once a minute, to train our own plate finder and reader.

These are not plate reads. A frame never becomes a sighting, is never matched to a hotlist, and no buyer,
agency or driver can see it: only staff, in the operator console. Cameras send them only when their owner
turns the setting on (``training_photo_every_s`` in dalpr-device).

A whole frame can show more than a plate photo, so the store keeps nothing about where it came from:

* no time, place, state, driver or camera, only day or night and the picture's settings, in the database, the audit log or the file. The camera names
  the state it was in so that state's rules can be applied; the name is then dropped. Each upload carries a
  random key so a retry isn't stored twice; the frame's id is a hash of it, so an id can't be matched to a
  web server log line. Frames of one camera start share a random number, hashed the same way, so they can be
  kept on the same side of a train/check split;
* faces are blurred on the camera and checked again here (``photos.clean``). No check, no photo. Plates the
  camera found stay sharp, unless a face is clearly there.

The camera also sends what its plate finder saw in the picture (``TrainingFrame.finds``). Once somebody has
marked the plates that are really there, that tells how many it misses.

Only paired cameras can add frames. Frames are kept until staff delete them, and
``TRAINING_FRAMES_MAX`` and ``TRAINING_FRAMES_MIN_FREE_MB`` stop them from filling the disk. Nobody has read the plates in them, so
suppressing a plate can't find it here: staff have to look and delete.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import jurisdiction, photos, training
from .config import settings
from .models import TrainingFrame

_ID = re.compile(r"^[0-9a-f]{32}$")
_KEY = re.compile(r"^[0-9a-f-]{32,36}$")
_NO_DATE = training._NO_DATE
MAX_BOXES = 60
MAX_PLATE_SHARE = 0.03   # of the picture: a plate 2 m away covers about 1%. Larger boxes don't keep a face sharp


def _dir() -> Path:
    d = Path(settings.training_dir) / "frames"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(frame_id: str) -> Path:
    if not _ID.match(frame_id):
        raise ValueError(f"bad frame id {frame_id!r}")
    return _dir() / f"{frame_id}.jpg"


def count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(TrainingFrame))


def why_not(db: Session, device, state: str) -> str | None:
    """Why a frame from this camera, taken in ``state``, isn't kept; None if it is."""
    if not settings.keep_training_frames:
        return "training photos are turned off"
    if device is None:
        return "camera not paired"
    if not re.fullmatch(r"[A-Z]{2}", state):
        return "state unknown"
    if not jurisdiction.can_collect(state) or not training.allowed_in(state):
        return "not kept from this state"
    if count(db) >= settings.training_frames_max:
        return "the store is full"
    if shutil.disk_usage(_dir()).free < settings.training_frames_min_free_mb * 1_000_000:
        return "the server's disk is nearly full"
    return None


def _hashed(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _number(v, low: float, high: float) -> float | None:
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and low <= v <= high
    return v if ok else None


def _finds(v) -> dict | None:
    if not isinstance(v, dict) or not isinstance(v.get("boxes"), list) or len(v["boxes"]) > MAX_BOXES:
        return None
    boxes = []
    for b in v["boxes"]:
        box = b.get("box") if isinstance(b, dict) else None
        if not isinstance(box, list) or len(box) != 4 or any(_number(n, 0, 1) is None for n in box):
            return None
        if box[0] >= box[2] or box[1] >= box[3]:
            return None
        boxes.append({"box": box, "conf": _number(b.get("conf"), 0, 1), "view": str(b.get("view", ""))[:16]})
    return {"model": str(v.get("model", ""))[:80], "boxes": boxes}


def parse_info(header: str) -> dict:
    """The ``X-Frame-Info`` header as columns of ``TrainingFrame``. What is missing or makes no sense is None:
    the photo is still worth keeping, and it must not look as if the finder ran and found nothing."""
    try:
        d = json.loads(header or "{}")
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        d = {}
    drive, shutter = d.get("drive"), _number(d.get("shutter_us"), 1, 10_000_000)
    return {"drive": _hashed(drive) if isinstance(drive, str) and _KEY.match(drive) else None,
            "light": d.get("light") if d.get("light") in ("day", "night") else None,
            "gain": _number(d.get("gain"), 0, 1000), "shutter_us": None if shutter is None else int(shutter),
            "focus_m": _number(d.get("focus_m"), 0, 100_000), "finds": _finds(d.get("finds"))}


def store(db: Session, device, key: str, state: str, data: bytes, info: str = "") -> dict:
    """Keep one frame. A refusal that a retry won't change is a normal answer, so the camera drops the photo."""
    if not _KEY.match(key):
        raise photos.PhotoError(422, "bad_upload_key", "X-Upload-Key must be a random UUID")
    reason = why_not(db, device, state)
    if reason:
        return {"result": "not_kept", "reason": reason}
    frame_id = _hashed(key)
    if db.get(TrainingFrame, frame_id) is not None:
        return {"result": "already_stored"}
    photos.validate_jpeg(data, settings.training_frame_max_bytes)
    about = parse_info(info)
    boxes = [b["box"] for b in (about["finds"] or {"boxes": []})["boxes"]]
    data, _ = photos.clean(data, max_pixels=settings.training_frame_max_pixels,
                           quality=settings.training_frame_jpeg_quality,
                           plates=[b for b in boxes if (b[2] - b[0]) * (b[3] - b[1]) <= MAX_PLATE_SHARE])
    final = _path(frame_id)
    tmp = final.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    try:
        with db.begin_nested():
            db.add(TrainingFrame(id=frame_id, **about))
    except IntegrityError:  # the same upload, twice at once
        return {"result": "already_stored"}
    return {"result": "stored"}


def read(frame_id: str) -> bytes | None:
    try:
        return _path(frame_id).read_bytes()
    except (FileNotFoundError, ValueError):
        return None


def preview(data: bytes) -> bytes:
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_REDUCED_COLOR_8)
    return data if img is None else cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes()


def delete(db: Session, row: TrainingFrame) -> None:
    """The only way a frame is deleted, so anything that hangs on a frame can be removed here too."""
    _path(row.id).unlink(missing_ok=True)
    db.delete(row)
    db.flush()


def listing(db: Session, limit: int, after: str | None = None) -> list[dict]:
    """By id, which is random: the order says nothing about when frames were taken."""
    rows = db.scalars(select(TrainingFrame).where(TrainingFrame.id > (after or "")).order_by(TrainingFrame.id)
                      .limit(min(max(limit, 1), 200)))
    return [{**describe(r), "image_url": f"/v1/admin/training/frames/{r.id}/image"} for r in rows]


def describe(row: TrainingFrame) -> dict:
    return {k: getattr(row, k) for k in ("id", "drive", "light", "gain", "shutter_us", "focus_m", "finds", "plates")}


def summary(db: Session) -> dict:
    return {"collecting": settings.keep_training_frames, "total": count(db), "max_frames": settings.training_frames_max}


def tidy(db: Session) -> int:
    """Run with the purge: clear the upload time from stored files, and delete files that have no row.
    Files under an hour old are left alone, as they may be uploads in progress."""
    if not (Path(settings.training_dir) / "frames").is_dir():
        return 0
    keep = {f"{i}.jpg" for i in db.scalars(select(TrainingFrame.id))}
    n = 0
    for p in _dir().iterdir():
        mtime = p.stat().st_mtime
        if time.time() - mtime <= 3600:
            continue
        if p.name not in keep:
            p.unlink(missing_ok=True)
            n += 1
        elif mtime != _NO_DATE:
            os.utime(p, (_NO_DATE, _NO_DATE))
    return n


class _Pipe:
    """A file to write a zip into and read it back from in pieces."""

    def __init__(self):
        self.parts, self.n = [], 0

    def write(self, b) -> int:
        self.parts.append(bytes(b))
        self.n += len(b)
        return len(b)

    def tell(self) -> int:
        return self.n

    def flush(self) -> None:
        pass

    def take(self) -> bytes:
        out, self.parts = b"".join(self.parts), []
        return out


def export_zip(rows: list[dict], sheets: dict[str, str] | None = None):
    """Yields a zip of the photos and ``frames.jsonl`` (one ``describe`` per line), a photo at a time: all of them
    together can be several GB, too much for memory or a temporary file. ``sheets`` are more files to put in."""
    pipe, lines = _Pipe(), []
    with zipfile.ZipFile(pipe, "w", zipfile.ZIP_STORED) as z:
        for r in rows:
            data = read(r["id"])
            if data is None:  # deleted meanwhile
                continue
            z.writestr(zipfile.ZipInfo(f"frames/{r['id']}.jpg"), data)  # ZipInfo's default date is 1980
            lines.append(json.dumps({"file": f"frames/{r['id']}.jpg", **r}))
            yield pipe.take()
        z.writestr(zipfile.ZipInfo("frames.jsonl"), "".join(f"{line}\n" for line in lines))
        for name, text in (sheets or {}).items():
            z.writestr(zipfile.ZipInfo(name), text)
    yield pipe.take()
