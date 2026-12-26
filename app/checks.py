"""Reads the camera wasn't sure enough of, marked for a person to check.

A read under ``check_below_confidence`` is marked until staff accept or reject it, or type the same plate for its
training image. The mark is worked out from the sighting, so it also covers reads from before it existed. It holds
nothing back: a marked read is searched, alerted on and paid like any other, until someone rejects it.
"""
from __future__ import annotations

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import utcnow
from .models import Sighting, SightingStatus, TrainingImage


def _typed_the_same():
    return select(TrainingImage.id).where(TrainingImage.sighting_id == Sighting.id,
                                          TrainingImage.plate == Sighting.plate).exists()


def needed():
    """SQL condition: this sighting waits for a check. Flagged ones have their own list."""
    return and_(Sighting.status == SightingStatus.accepted, Sighting.checked_at.is_(None),
                Sighting.confidence < settings.check_below_confidence, ~_typed_the_same())


def count(db: Session) -> int:
    return int(db.scalar(select(func.count()).select_from(Sighting).where(needed())) or 0)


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
