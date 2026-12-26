"""Reads the camera wasn't sure enough of, marked for a person to check.

A read under ``check_below_confidence`` is marked until someone looks at it. The usual way is the Check plates screen,
where staff type the plate they see in its training image: that labels the image and settles the read in one go
(``settle``). Reads without a training image are accepted or rejected by hand. The mark is worked out from the
sighting, so it also covers reads from before it existed. It holds nothing back: a marked read is searched, alerted on
and paid like any other, until it is rejected.
"""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .config import settings
from .db import utcnow
from .models import Sighting, SightingStatus, TrainingImage


NOT_A_PLATE = ""    # in place of the typed plate: the camera took something else for one


def _image(*conditions):
    return select(TrainingImage.id).where(TrainingImage.sighting_id == Sighting.id, *conditions).correlate(Sighting).exists()


def needed():
    """SQL condition: this sighting waits for a check. Flagged ones have their own list."""
    looked_at = _image(or_(TrainingImage.plate.is_not(None), TrainingImage.deleted))
    return and_(Sighting.status == SightingStatus.accepted, Sighting.checked_at.is_(None),
                Sighting.confidence < settings.check_below_confidence, ~looked_at)


def without_image():
    """Reads nobody has checked that have no training image to label: unsure ones, and any with a photo, because the
    operator wants every photo looked at."""
    return and_(Sighting.status == SightingStatus.accepted, Sighting.checked_at.is_(None), ~_image(),
                or_(needed(), Sighting.image_ref.is_not(None)))


def misread():
    """SQL condition: staff typed another plate for this sighting before that rejected a read by itself."""
    return and_(Sighting.status == SightingStatus.accepted, Sighting.checked_at.is_(None),
                _image(TrainingImage.plate != Sighting.plate))


def count(db: Session, condition) -> int:
    return int(db.scalar(select(func.count()).select_from(Sighting).where(condition)) or 0)


def waiting(db: Session, sightings: list[Sighting]) -> set[str]:
    """Which of these wait for a check, by id."""
    return set(db.scalars(select(Sighting.id).where(Sighting.id.in_([s.id for s in sightings]), needed())))


def typed(db: Session, sightings: list[Sighting]) -> dict[str, str]:
    """What staff typed for these sightings' training images, by sighting id."""
    return dict(db.execute(select(TrainingImage.sighting_id, TrainingImage.plate).where(
        TrainingImage.sighting_id.in_([s.id for s in sightings]), TrainingImage.plate.is_not(None))).all())


def record(s: Sighting, accept: bool) -> None:
    s.status = SightingStatus.accepted if accept else SightingStatus.rejected
    s.checked_at = utcnow()


def settle(db: Session, image: TrainingImage, plate: str | None) -> str | None:
    """Staff typed ``plate`` for this image, or None if they couldn't read it. Call before the image changes.

    The same plate confirms the camera's read, another one (or ``NOT_A_PLATE``) rejects it. A corrected typing mistake takes back the
    rejection it caused, but never one made elsewhere, and never clears a flag. A read nobody can make out stays as it
    is, only no longer marked. Returns "confirmed", "rejected", or None if there is no read to settle."""
    s = db.get(Sighting, image.sighting_id) if image.sighting_id else None
    if s is None:
        return None
    if plate is None:
        s.checked_at = s.checked_at or utcnow()
        return None
    if plate != s.plate:
        record(s, False)
        return "rejected"
    if s.status == SightingStatus.rejected:
        if image.plate is None or image.plate == s.plate:
            return None     # rejected by hand, for a reason of its own
        s.status = SightingStatus.flagged if s.flag_reason else SightingStatus.accepted
    s.checked_at = utcnow()
    return "confirmed"


def reject_misread(db: Session) -> int:
    rows = db.scalars(select(Sighting).where(misread())).all()
    for s in rows:
        record(s, False)
    return len(rows)
