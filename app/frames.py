"""Training photos: whole camera frames, taken about once a minute, to train our own plate finder and reader.

These are not plate reads. A frame never becomes a sighting, is never matched to a hotlist, and no buyer,
agency or driver can see it: only staff, in the operator console. Cameras send them only when their owner
turns the setting on (``training_photo_every_s`` in dalpr-device).

A whole frame can show more than a plate photo, so the store keeps nothing about where it came from:

* no time, place, state, driver or camera, in the database, the audit log or the file. The camera names
  the state it was in so that state's rules can be applied; the name is then dropped. Each upload carries a
  random key so a retry isn't stored twice; the frame's id is a hash of it, so an id can't be matched to a
  web server log line;
* faces are blurred on the camera and checked again here (``photos.clean``). No check, no photo.

Only paired cameras can add frames. Frames are kept until staff delete them, and
``TRAINING_FRAMES_MAX`` stops them from filling the disk. Nobody has read the plates in them, so
suppressing a plate can't find it here: staff have to look and delete.
"""
from __future__ import annotations

import hashlib
import os
import re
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
    return None


def store(db: Session, device, key: str, state: str, data: bytes) -> dict:
    """Keep one frame. A refusal that a retry won't change is a normal answer, so the camera drops the photo."""
    if not _KEY.match(key):
        raise photos.PhotoError(422, "bad_upload_key", "X-Upload-Key must be a random UUID")
    reason = why_not(db, device, state)
    if reason:
        return {"result": "not_kept", "reason": reason}
    frame_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    if db.get(TrainingFrame, frame_id) is not None:
        return {"result": "already_stored"}
    photos.validate_jpeg(data, settings.training_frame_max_bytes)
    data, _ = photos.clean(data, settings.training_frame_max_pixels, settings.training_frame_jpeg_quality)
    final = _path(frame_id)
    tmp = final.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    try:
        with db.begin_nested():
            db.add(TrainingFrame(id=frame_id))
    except IntegrityError:  # the same upload, twice at once
        return {"result": "already_stored"}
    return {"result": "stored"}


def read(frame_id: str) -> bytes | None:
    try:
        return _path(frame_id).read_bytes()
    except (FileNotFoundError, ValueError):
        return None


def delete(db: Session, row: TrainingFrame) -> None:
    _path(row.id).unlink(missing_ok=True)
    db.delete(row)
    db.flush()


def listing(db: Session, limit: int, after: str | None = None) -> list[dict]:
    """By id, which is random: the order says nothing about when frames were taken."""
    ids = db.scalars(select(TrainingFrame.id).where(TrainingFrame.id > (after or "")).order_by(TrainingFrame.id)
                     .limit(min(max(limit, 1), 200)))
    return [{"id": i, "image_url": f"/v1/admin/training/frames/{i}/image"} for i in ids]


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


def export_zip(db: Session, out) -> int:
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for frame_id in db.scalars(select(TrainingFrame.id).order_by(TrainingFrame.id)):
            data = read(frame_id)
            if data is not None:
                z.writestr(zipfile.ZipInfo(f"frames/{frame_id}.jpg"), data)  # ZipInfo's default date is 1980
                n += 1
    return n
