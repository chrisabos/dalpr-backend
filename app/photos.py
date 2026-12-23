"""Plate photos: one small JPEG per plate, so a buyer can check a read with their own eyes.

Rules (the same ones the sighting data follows, plus "latest only"):

* A photo is attached to a sighting and never outlives it. When the retention purge deletes a
  sighting, its photo file is deleted with it; ``sweep_orphans`` removes any file whose sighting
  is gone (e.g. after a crash between the DB delete and the unlink).
* Only the newest photo of a plate is kept. Storing a photo deletes the photos of that plate's
  older sightings; a photo for an older sighting than one that already has a photo is refused.
* Only the contributor who reported a sighting can attach its photo, and only while the sighting
  is sellable-in-principle (accepted or flagged, inside its jurisdiction's retention). Sightings
  from blocked states (e.g. ME) are rejected at ingestion, so they never get a photo.
* Buyers see a photo only through a completed purchase of that exact sighting, with the purchase's
  approved purpose still approved; police agencies only through their tasking's alert. Every view
  is in the audit log.
* No faces: devices blur faces before a photo is saved, and the server checks again. Every
  upload is decoded, run through the face detector (``faces.py``), any face found is blurred, and
  the photo is re-encoded without metadata; only that result is stored. If the check can't run,
  the upload is refused (503) and the device retries later. Photos larger than
  ``PHOTO_MAX_PIXELS`` are refused before decoding.
* Files are stored on local disk under ``PHOTO_DIR`` (a Docker volume in production), named by
  the sighting id only. The DB holds ``Sighting.image_ref`` = that file name. Clients never
  choose a path.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Sighting

_ID = re.compile(r"^[0-9a-f]{32}$")


class PhotoError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def photo_dir() -> Path:
    d = Path(settings.photo_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(ref: str) -> Path:
    name = ref[:-4] if ref.endswith(".jpg") else ref
    if not _ID.match(name):  # never let a stored value become a path outside the photo dir
        raise ValueError(f"bad photo ref {ref!r}")
    return photo_dir() / f"{name}.jpg"


def validate_jpeg(data: bytes, max_bytes: int | None = None) -> None:
    max_bytes = max_bytes or settings.photo_max_bytes
    if len(data) > max_bytes:
        raise PhotoError(413, "photo_too_large", f"photo larger than {max_bytes} bytes")
    if len(data) < 128 or not data.startswith(b"\xff\xd8\xff") or b"\xff\xd9" not in data[-64:]:
        raise PhotoError(422, "not_jpeg", "photo must be a JPEG")


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the JPEG's frame header, without decoding the image."""
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # fill byte
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        if marker == 0xDA or seg < 2:  # image data before any frame header
            return None
        i += 2 + seg
    return None


def clean(data: bytes, max_pixels: int | None = None, quality: int | None = None) -> tuple[bytes, int]:
    """Decode, blur any face, re-encode without metadata. Returns (jpeg, faces blurred)."""
    import cv2
    import numpy as np

    from . import faces

    max_pixels, quality = max_pixels or settings.photo_max_pixels, quality or settings.photo_jpeg_quality
    size = _jpeg_size(data)
    if size is None:
        raise PhotoError(422, "not_jpeg", "photo must be a JPEG")
    w, h = size
    if w < 8 or h < 8 or w * h > max_pixels:
        raise PhotoError(422, "bad_photo_size", f"photo must be at most {max_pixels} pixels")
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise PhotoError(422, "not_jpeg", "photo could not be decoded")
    try:
        img, n = faces.blur_faces(img)
    except faces.FaceCheckUnavailable:
        raise PhotoError(503, "face_check_unavailable", "photos can't be checked for faces right now; retry later")
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality,
                                         cv2.IMWRITE_JPEG_OPTIMIZE, 1])
    if not ok:
        raise PhotoError(422, "not_jpeg", "photo could not be re-encoded")
    return buf.tobytes(), n


def read(ref: str) -> bytes | None:
    try:
        return _path(ref).read_bytes()
    except (FileNotFoundError, ValueError):
        return None


def delete_file(ref: str | None) -> None:
    if not ref:
        return
    try:
        _path(ref).unlink(missing_ok=True)
    except ValueError:
        pass


def attach(db: Session, s: Sighting, data: bytes) -> tuple[str, int]:
    """Store ``data`` as the photo of sighting ``s`` and enforce one photo per plate.

    Returns ("stored" or "already_stored", faces the server blurred). Raises PhotoError 409 if a newer sighting of the plate
    already has a photo.
    """
    validate_jpeg(data)
    if s.image_ref:
        return "already_stored", 0
    newer = db.execute(select(Sighting.id).where(
        Sighting.plate == s.plate, Sighting.id != s.id, Sighting.image_ref.is_not(None),
        Sighting.observed_at > s.observed_at).limit(1)).scalar_one_or_none()
    if newer:
        raise PhotoError(409, "newer_photo_exists", "a newer photo of this plate is already stored")
    data, faces_blurred = clean(data)  # only a face-checked, re-encoded photo is ever written
    # Write to a temp name then rename, so a half-written file is never served.
    final = _path(s.id)
    tmp = final.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    s.image_ref = final.name
    # One photo per plate: drop the older ones.
    older = db.execute(select(Sighting).where(
        Sighting.plate == s.plate, Sighting.id != s.id, Sighting.image_ref.is_not(None))).scalars().all()
    for o in older:
        delete_file(o.image_ref)
        o.image_ref = None
    db.flush()
    return "stored", faces_blurred


def sweep_orphans(db: Session) -> int:
    """Delete photo files whose sighting no longer exists or no longer points at them."""
    d = photo_dir()
    keep = {r for (r,) in db.execute(select(Sighting.image_ref).where(Sighting.image_ref.is_not(None)))}
    n = 0
    for p in d.iterdir():
        if p.suffix == ".tmp" and time.time() - p.stat().st_mtime < 3600:
            continue  # an upload in progress
        if p.name not in keep:
            p.unlink(missing_ok=True)
            n += 1
    return n
