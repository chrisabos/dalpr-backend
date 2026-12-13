"""In-process scheduler for single-instance hosting (RUN_JOBS=1).

Runs the same jobs as app/cli.py on a timer in a daemon thread, so a small deployment
doesn't need a separate cron service. With more than one web instance, turn this off
and run app.cli from a cron job instead (the jobs are safe to run concurrently, but
there's no need to).
"""
from __future__ import annotations

import logging
import threading
import time

from .db import SessionLocal
from .services import purge_expired
from .taskings import deliver_pending, expire_due

log = logging.getLogger("alpr.jobs")

SCHEDULE = [  # (name, job, every_seconds)
    ("deliver-alerts", deliver_pending, 60),
    ("expire-taskings", expire_due, 3600),
    ("purge", purge_expired, 6 * 3600),  # retention purge; more often than daily is harmless
]


def _run(name, job):
    with SessionLocal() as db:
        try:
            result = job(db)
            db.commit()
            log.info("job %s: %s", name, result)
        except Exception:
            db.rollback()
            log.exception("job %s failed", name)


def _loop(stop: threading.Event):
    last = {name: 0.0 for name, _, _ in SCHEDULE}
    while not stop.wait(5):
        now = time.monotonic()
        for name, job, every in SCHEDULE:
            if now - last[name] >= every:
                last[name] = now
                _run(name, job)


def start() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=_loop, args=(stop,), name="alpr-jobs", daemon=True).start()
    return stop
