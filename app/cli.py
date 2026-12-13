"""Scheduled jobs. Run from cron / a worker:
  python -m app.cli purge            # daily: delete sightings past retention
  python -m app.cli deliver-alerts   # every minute: retry pending tasking alerts
  python -m app.cli expire-taskings  # hourly: mark expired taskings (matching also checks expiry)
"""
import sys

from .db import SessionLocal, init_db
from .services import purge_expired
from .taskings import deliver_pending, expire_due

JOBS = {"purge": purge_expired, "deliver-alerts": deliver_pending, "expire-taskings": expire_due}

if __name__ == "__main__":
    job = JOBS.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if job is None:
        print(__doc__)
        sys.exit(1)
    init_db()
    with SessionLocal() as db:
        print(job(db))
        db.commit()
