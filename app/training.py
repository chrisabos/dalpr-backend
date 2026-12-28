"""Training images: copies of plate photos kept past retention, to train our own plate reader.

The operator chose to keep these images beyond the 21 days. Everything else about a sighting still
follows the retention rules, so this store is kept apart from the sightings and holds only:

* the image: a copy of the stored plate photo, so faces are already blurred and it has no metadata;
* the plate text (and issuing state) a staff member typed for it in the operator console.

While its sighting exists, an image is linked to it, which lets the console offer the camera's read as
a first guess. The purge that deletes the sighting also cuts that link and resets the file's date. After
that nothing here says where, when or by whom the image was taken. Image ids are random and are never
written to the audit log next to a sighting id.

Not kept: images of suppressed plates (removed when a plate is suppressed, or labeled as one), and
images from states whose rules set a retention shorter than the default, unless that state's rules say
``"training_images": true``. ``TRAINING_MAX_IMAGES`` and
``TRAINING_FRAMES_MIN_FREE_MB`` stop the store from filling the server's disk.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from . import checks, jurisdiction, photos
from .config import settings
from .models import Sighting, SuppressedPlate, TrainingImage, TuningBundle, new_id

_ID = re.compile(r"^[0-9a-f]{32}$")
_NO_DATE = 315_532_800  # 1980-01-01, the earliest date a zip can hold


def _path(image_id: str, new: bytes | None = None) -> Path:
    """The image's file. Those from before plate photos were kept lossless are .jpg. ``new``: where to put this one."""
    if not _ID.match(image_id):
        raise ValueError(f"bad training image id {image_id!r}")
    d = Path(settings.training_dir)
    d.mkdir(parents=True, exist_ok=True)
    png, jpg = d / f"{image_id}.png", d / f"{image_id}.jpg"
    if new is not None:
        return png if photos.media_type(new) == "image/png" else jpg
    return jpg if jpg.exists() else png


def allowed_in(code: str) -> bool:
    rules = jurisdiction.rules_for(code)
    if rules["training_images"] is not None:
        return bool(rules["training_images"])
    return int(rules["retention_days"]) >= int(jurisdiction.rules_for(None)["retention_days"])


def _count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(TrainingImage).where(~TrainingImage.deleted))


def collect(db: Session, s: Sighting) -> bool:
    """Copy the sighting's stored photo into the training store. Safe to repeat."""
    if not settings.keep_training_images or not s.image_ref or not allowed_in(s.jurisdiction):
        return False
    if db.get(SuppressedPlate, s.plate) is not None or _count(db) >= settings.training_max_images:
        return False
    if db.scalar(select(TrainingImage.id).where(TrainingImage.sighting_id == s.id)):
        return False
    data = photos.read(s.image_ref)
    if data is None:
        return False
    if shutil.disk_usage(photos.photo_dir()).free < settings.training_frames_min_free_mb * 1_000_000:
        return False  # collect_missing picks it up once there is room, if the photo is still there
    row = TrainingImage(id=new_id(), sighting_id=s.id)
    final = _path(row.id, data)
    tmp = final.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    db.add(row)
    db.flush()
    return True


def collect_missing(db: Session) -> int:
    """Pick up stored photos that have no training copy yet, such as those from before this feature."""
    if not settings.keep_training_images:
        return 0
    rows = db.execute(select(Sighting).where(
        Sighting.image_ref.is_not(None),
        Sighting.id.not_in(select(TrainingImage.sighting_id).where(TrainingImage.sighting_id.is_not(None)))
    )).scalars().all()
    return sum(collect(db, s) for s in rows)


def unlink_purged(db: Session) -> int:
    """Forget which sighting an image came from once that sighting is gone."""
    rows = db.execute(select(TrainingImage).where(
        TrainingImage.sighting_id.is_not(None),
        TrainingImage.sighting_id.not_in(select(Sighting.id)))).scalars().all()
    for row in rows:
        if row.deleted:
            db.delete(row)
            continue
        try:
            os.utime(_path(row.id), (_NO_DATE, _NO_DATE))
        except FileNotFoundError:
            pass
        row.sighting_id = None
    db.flush()
    return len(rows)


def sweep_orphans(db: Session) -> int:
    """Delete files that have no row, e.g. after a crash. Recent ones may be uploads in progress."""
    keep = {i for (i,) in db.execute(select(TrainingImage.id).where(~TrainingImage.deleted))}
    n = 0
    for p in Path(settings.training_dir).glob("*"):
        if p.is_file() and (p.stem not in keep or p.suffix == ".tmp") and time.time() - p.stat().st_mtime > 3600:
            p.unlink(missing_ok=True)
            n += 1
    return n


def read(image_id: str) -> bytes | None:
    try:
        return _path(image_id).read_bytes()
    except (FileNotFoundError, ValueError):
        return None


def delete(db: Session, row: TrainingImage) -> None:
    _path(row.id).unlink(missing_ok=True)
    if row.sighting_id is None:
        db.delete(row)
    else:
        row.deleted, row.plate, row.plate_region = True, None, None
    db.flush()


def forget_plate(db: Session, plate: str) -> int:
    """Delete every image labeled as ``plate`` or still linked to a sighting of it."""
    rows = db.execute(select(TrainingImage).where(~TrainingImage.deleted, (TrainingImage.plate == plate)
        | TrainingImage.sighting_id.in_(select(Sighting.id).where(Sighting.plate == plate)))).scalars().all()
    for row in rows:
        delete(db, row)
    return len(rows)


def summary(db: Session) -> dict:
    total = _count(db)
    labeled = db.scalar(select(func.count()).select_from(TrainingImage).where(TrainingImage.plate.is_not(None)))
    regions = db.execute(select(TrainingImage.plate_region, func.count()).where(TrainingImage.plate.is_not(None))
                         .group_by(TrainingImage.plate_region).order_by(func.count().desc())).all()
    return {"collecting": settings.keep_training_images, "total": total, "labeled": labeled,
            "unlabeled": total - labeled, "max_images": settings.training_max_images,
            "labeled_by_state": [{"plate_region": r, "count": n} for r, n in regions]}


def listing(db: Session, labeled: bool, limit: int, after: str | None = None) -> list[dict]:
    """Images to label (first those read with settings being compared now, see app/tuning.py, then reads
    marked for a check, then those that still have the camera's guess), or ones already labeled (by id; ``after`` is the last id of the page before)."""
    marked = case((checks.needed(), 1), else_=0)
    q = (select(TrainingImage, Sighting.plate, Sighting.plate_region, Sighting.confidence, marked)
         .join(Sighting, Sighting.id == TrainingImage.sighting_id, isouter=True)
         .where(~TrainingImage.deleted).limit(min(max(limit, 1), 200)))
    if labeled:
        q = q.where(TrainingImage.plate.is_not(None), TrainingImage.id > (after or "")).order_by(TrainingImage.id)
    else:
        # Ids are random, so within the first group no bundle is favored. Unsure reads don't come first there either:
        # that would make every bundle look worse than it is until the rest are checked too.
        compared = Sighting.bundle_id.in_(select(TuningBundle.id).where(TuningBundle.status == "running"))
        q = q.where(TrainingImage.plate.is_(None)).order_by(
            case((compared, 0), else_=1), case((compared, 0), else_=-marked), TrainingImage.sighting_id.is_(None), TrainingImage.id)
    return [{"id": t.id, "plate": t.plate, "plate_region": t.plate_region, "guess": guess,
             "guess_region": region, "guess_confidence": conf, "needs_check": bool(needs),
             "image_url": f"/v1/admin/training/images/{t.id}/image"} for t, guess, region, conf, needs in db.execute(q)]


def split_for(plate: str) -> str:
    """"val" for about 15% of plates. Decided by the plate, so no plate is ever in both groups."""
    return "val" if hashlib.sha256(plate.encode()).digest()[0] < 38 else "train"


def export_zip(db: Session, out) -> int:
    """Write the labeled images to ``out`` as a zip: images/, plus train.csv and val.csv listing
    image_path, plate_text and plate_region. Returns how many images it holds."""
    rows = db.execute(select(TrainingImage).where(TrainingImage.plate.is_not(None))
                      .order_by(TrainingImage.id)).scalars()
    sheets = {"train": io.StringIO(), "val": io.StringIO()}
    writers = {k: csv.writer(f, lineterminator="\n") for k, f in sheets.items()}
    for w in writers.values():
        w.writerow(["image_path", "plate_text", "plate_region"])
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:  # the images don't compress further
        for row in rows:
            data = read(row.id)
            if data is None:
                continue
            name = f"images/{_path(row.id).name}"
            z.writestr(zipfile.ZipInfo(name), data)  # ZipInfo's default date is 1980: no capture date
            writers[split_for(row.plate)].writerow([name, row.plate, row.plate_region or ""])
            n += 1
        for k, f in sheets.items():
            z.writestr(zipfile.ZipInfo(f"{k}.csv"), f.getvalue())
    return n
