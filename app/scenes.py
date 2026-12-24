"""Full photos: the whole camera picture a plate was read in, so police see the scene around the vehicle.

* The camera makes one copy per sighting. Only that sighting's plate is readable: the camera blurs every
  other plate it finds, and every face, before sending. So whichever plate an agency looked up, no other
  car's plate comes with it. The server checks for faces again (``photos.clean``); it has no plate
  detector, so blurring other plates relies on the camera.
* Only police agencies see them, for a sighting they looked up or were alerted to, and staff. Every
  view is in the audit log.
* They follow the plate photo's rules: only the newest one of a plate is kept, and it is deleted with its
  sighting. They are never copied to the training images.
* Files sit next to the plate photos (``PHOTO_DIR``) as ``<sighting id>.scene.jpg``.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import photos
from .config import settings
from .models import ScenePhoto, Sighting

_ID = re.compile(r"^[0-9a-f]{32}$")
SUFFIX = ".scene.jpg"
TMP_SUFFIX = ".scene.tmp"


def _path(sighting_id: str) -> Path:
    if not _ID.match(sighting_id):
        raise ValueError(f"bad sighting id {sighting_id!r}")
    return photos.photo_dir() / f"{sighting_id}{SUFFIX}"


def check_space() -> None:
    """These are the largest files the server keeps. Never let them fill the disk the database is on."""
    if shutil.disk_usage(photos.photo_dir()).free < settings.scene_min_free_mb * 1024 * 1024:
        raise photos.PhotoError(507, "disk_low", "no room for full photos right now; retry later")


def attach(db: Session, s: Sighting, data: bytes, plate_box=None) -> tuple[str, int]:
    """Store the full photo of ``s``. Returns ("stored" or "already_stored", faces the server blurred)."""
    photos.validate_jpeg(data, settings.scene_max_bytes)
    if db.get(ScenePhoto, s.id) is not None:
        return "already_stored", 0
    same_plate = select(ScenePhoto.sighting_id).join(Sighting, Sighting.id == ScenePhoto.sighting_id).where(
        Sighting.plate == s.plate)
    if db.scalar(same_plate.where(Sighting.observed_at > s.observed_at).limit(1)):
        raise photos.PhotoError(409, "newer_photo_exists", "a newer full photo of this plate is already stored")
    data, faces_blurred = photos.clean(data, plates=[plate_box] if plate_box else None,
                                       max_pixels=settings.scene_max_pixels)
    older = db.scalars(same_plate).all()
    final = _path(s.id)
    tmp = final.with_name(f"{s.id}{TMP_SUFFIX}")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    db.add(ScenePhoto(sighting_id=s.id, plate_box=",".join(f"{v:.4f}" for v in plate_box) if plate_box else None))
    for sighting_id in older:
        _path(sighting_id).unlink(missing_ok=True)
    db.execute(delete(ScenePhoto).where(ScenePhoto.sighting_id.in_(older)))
    db.flush()
    return "stored", faces_blurred


def read(sighting_id: str) -> bytes | None:
    try:
        return _path(sighting_id).read_bytes()
    except (FileNotFoundError, ValueError):
        return None


def link(db: Session, s: Sighting | None, url: str) -> dict:
    """The fields a sighting's view gets: where to fetch the full photo and where the plate is in it
    ([x1, y1, x2, y2] as fractions), or None for both."""
    row = db.get(ScenePhoto, s.id) if s is not None else None
    box = photos.parse_plate_box(row.plate_box) if row is not None else None
    return {"scene_url": url if row is not None else None, "scene_plate_box": list(box) if box else None}


def purge(db: Session) -> int:
    """Delete full photos whose sighting is gone, and files without a row (e.g. after a crash)."""
    db.execute(delete(ScenePhoto).where(ScenePhoto.sighting_id.not_in(select(Sighting.id))))
    db.flush()
    keep = {f"{i}{SUFFIX}" for i in db.scalars(select(ScenePhoto.sighting_id))}
    n = 0
    for p in photos.photo_dir().glob("*.scene.*"):
        if p.name in keep or (p.name.endswith(TMP_SUFFIX) and time.time() - p.stat().st_mtime < 3600):
            continue  # kept, or an upload in progress
        p.unlink(missing_ok=True)
        n += 1
    return n
