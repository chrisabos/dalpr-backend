"""Plates a camera could have read in place of the one typed, or the other way round.

A misread plate is stored under the wrong text, so an exact search misses it. This finds plates that are
close to the typed one, for a person to compare with the photo. Nothing here treats a similar plate as a
match: hotlist alerts and lookups still use the exact text of one plate.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import utcnow
from .config import settings
from .models import Sighting, SightingStatus

MIN_LENGTH = 5   # one change to a shorter plate already covers too many unrelated cars
MAX_RESULTS = 20

# Characters plate readers mix up. Swaps of these rank as closer than other changes.
LOOKALIKES = {frozenset(p) for p in (
    "0O", "0D", "0Q", "OD", "OQ", "DQ", "1I", "1L", "1T", "1J", "IL", "IT", "17", "14", "2Z", "27", "4A", "5S", "6G",
    "68", "7T", "7Z", "8B", "38", "3B", "CG", "UV", "VY", "MN", "KX", "EF", "PR", "HM", "HN")}


def closeness(typed: str, other: str) -> int | None:
    """How far ``other`` is from ``typed``, smallest first, or None when they aren't close (or are equal).

    1: one look-alike swapped. 2: two look-alikes swapped. 3: one other character changed, missing or extra.
    4: two characters changed, one of them a look-alike. 5: any two characters changed."""
    if typed == other:
        return None
    if len(typed) == len(other):
        diff = [frozenset(p) for p in zip(typed, other) if p[0] != p[1]]
        if len(diff) > 2:
            return None
        unlike = sum(d not in LOOKALIKES for d in diff)
        return len(diff) if not unlike else 3 if len(diff) == 1 else 3 + unlike
    short, long = sorted((typed, other), key=len)
    if len(long) - len(short) == 1 and any(long[:i] + long[i + 1:] == short for i in range(len(long))):
        return 3
    return None


def candidates(db: Session, plate: str) -> list[str]:
    """Recently seen plates close to ``plate``, closest first. The caller still has to check each one
    against suppression, retention and state rules."""
    if len(plate) < MIN_LENGTH:
        return []
    since = utcnow() - timedelta(days=settings.effective_lookback_days)
    seen = db.execute(select(Sighting.plate).where(
        Sighting.status == SightingStatus.accepted, Sighting.observed_at >= since,
        func.length(Sighting.plate).between(len(plate) - 1, len(plate) + 1)).distinct()).scalars()
    ranked = [(c, p) for p in seen if (c := closeness(plate, p)) is not None]
    return [p for _, p in sorted(ranked)]
