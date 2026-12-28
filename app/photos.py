"""Plate photos: one small picture per plate, so a buyer can check a read with their own eyes.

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
  the photo is re-encoded without metadata. The plate itself is kept sharp (``plate_area``). Only the
  result is stored. If the check can't run,
  the upload is refused (503) and the device retries later. Photos larger than
  ``PHOTO_MAX_PIXELS`` are refused before decoding.
* Stored lossless, as PNG, whatever format came in. People type plates from these photos and the plate reader is
  trained on them, and JPEG wipes out the faint characters of a dark plate. Photos from before that, and
  the much larger full photos, are JPEGs.
* Files are stored on local disk under ``PHOTO_DIR`` (a Docker volume in production), named by
  the sighting id only. The DB holds ``Sighting.image_ref`` = that file name. Clients never
  choose a path.
"""
from __future__ import annotations

import math
import os
import re
import time
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import Sighting

_REF = re.compile(r"^[0-9a-f]{32}\.(jpg|png)$")
PNG = b"\x89PNG\r\n\x1a\n"
MAX_PLATE_SHARE = 0.25  # of the photo's area; a plate is about 5%, more if the edge of the view cut the photo


class PhotoError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def photo_dir() -> Path:
    d = Path(settings.photo_dir)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path(ref: str) -> Path:
    if not _REF.match(ref):  # never let a stored value become a path outside the photo dir
        raise ValueError(f"bad photo ref {ref!r}")
    return photo_dir() / ref


def validate_jpeg(data: bytes, max_bytes: int | None = None) -> None:
    max_bytes = max_bytes or settings.photo_max_bytes
    if len(data) > max_bytes:
        raise PhotoError(413, "photo_too_large", f"photo larger than {max_bytes} bytes")
    if len(data) < 128 or not data.startswith(b"\xff\xd8\xff") or b"\xff\xd9" not in data[-64:]:
        raise PhotoError(422, "not_jpeg", "photo must be a JPEG")


def media_type(data: bytes) -> str:
    return "image/png" if data.startswith(PNG) else "image/jpeg"


def validate_photo(data: bytes) -> None:
    """A plate photo: a PNG, or a JPEG from cameras before 0.22.0."""
    if not data.startswith(PNG):
        return validate_jpeg(data)
    if len(data) > settings.photo_max_bytes:
        raise PhotoError(413, "photo_too_large", f"photo larger than {settings.photo_max_bytes} bytes")
    if _png_size(data) is None or b"IEND" not in data[-12:]:
        raise PhotoError(422, "not_an_image", "photo must be a whole PNG or JPEG")


def _png_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from the PNG's header, without decoding the image."""
    if len(data) < 33 or not data.startswith(PNG) or data[12:16] != b"IHDR":
        return None
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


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


def parse_plate_box(value: str | None) -> tuple[float, float, float, float] | None:
    """The camera's ``X-Plate-Box`` header: where the plate is, "x1,y1,x2,y2" as fractions of the photo.

    None if it is missing or isn't plausible for a plate photo (a plate is about a quarter of the
    photo's width), so a sender can't mark most of the picture as "plate".
    """
    try:
        x1, y1, x2, y2 = (float(v) for v in (value or "").split(","))
    except ValueError:
        return None
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1) or (x2 - x1) * (y2 - y1) > MAX_PLATE_SHARE:
        return None
    return x1, y1, x2, y2


def plate_area(w: int, h: int, box: tuple[float, float, float, float] | None = None) -> tuple[int, int, int, int] | None:
    """The plate's pixel box in a ``w`` x ``h`` plate photo, to keep it sharp when faces are blurred.

    ``box`` is what the camera said. Cameras before that header existed crop every photo the same way
    (``context_box`` in dalpr-device's ``device/photo.py``): 5:3, a quarter of it the plate's width,
    the plate in the middle and 70% of the way down. A photo of another shape was cut off by the edge
    of the camera's view, so the plate could be anywhere: None.
    """
    if box is None:
        if abs(w / h - 5 / 3) > 0.04:
            return None
        half_h = w / 16 / h  # plates are about 2:1
        box = (0.375, 0.7 - half_h, 0.625, 0.7 + half_h)
    x1, y1, x2, y2 = box
    return int(x1 * w), int(y1 * h), math.ceil(x2 * w), math.ceil(y2 * h)


def clean(data: bytes, *, keep_plate: bool = False, plate_box=None, plates=None, max_pixels: int | None = None,
          quality: int | None = None, lossless: bool = False) -> tuple[bytes, int]:
    """Decode, blur any face, re-encode without metadata. Returns (jpeg, or png if ``lossless``; faces blurred).

    ``keep_plate``: this is a camera's plate photo, so keep the plate in it sharp (``plate_area``).
    ``plates``: boxes to keep sharp in a whole picture, as fractions of it. ``max_pixels`` and ``quality``
    default to the limits for plate photos.
    """
    import cv2
    import numpy as np

    from . import faces

    max_pixels = max_pixels or settings.photo_max_pixels
    size = _png_size(data) or _jpeg_size(data)
    if size is None:
        raise PhotoError(422, "not_an_image", "photo must be a PNG or JPEG")
    w, h = size
    if w < 8 or h < 8 or w * h > max_pixels:
        raise PhotoError(422, "bad_photo_size", f"photo must be at most {max_pixels} pixels")
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise PhotoError(422, "not_jpeg", "photo could not be decoded")
    keep = plate_area(w, h, plate_box) if keep_plate else plates and [plate_area(w, h, p) for p in plates]
    try:
        img, n = faces.blur_faces(img, keep)
    except faces.FaceCheckUnavailable:
        raise PhotoError(503, "face_check_unavailable", "photos can't be checked for faces right now; retry later")
    if lossless:
        ok, buf = cv2.imencode(".png", img)
    else:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality or settings.photo_jpeg_quality,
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


def attach(db: Session, s: Sighting, data: bytes, plate_box=None) -> tuple[str, int]:
    """Store ``data`` as the photo of sighting ``s`` and enforce one photo per plate.

    Returns ("stored" or "already_stored", faces the server blurred). Raises PhotoError 409 if a newer sighting of the plate
    already has a photo.
    """
    validate_photo(data)
    if s.image_ref:
        return "already_stored", 0
    newer = db.execute(select(Sighting.id).where(
        Sighting.plate == s.plate, Sighting.id != s.id, Sighting.image_ref.is_not(None),
        Sighting.observed_at > s.observed_at).limit(1)).scalar_one_or_none()
    if newer:
        raise PhotoError(409, "newer_photo_exists", "a newer photo of this plate is already stored")
    data, faces_blurred = clean(data, keep_plate=True, plate_box=plate_box, lossless=True)  # only a face-checked, re-encoded photo is ever written
    # Write to a temp name then rename, so a half-written file is never served.
    final = _path(f"{s.id}.png")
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
        if ".scene." in p.name:
            continue  # a full photo: scenes.purge looks after those
        if p.suffix == ".tmp" and time.time() - p.stat().st_mtime < 3600:
            continue  # an upload in progress
        if p.name not in keep:
            p.unlink(missing_ok=True)
            n += 1
    return n
