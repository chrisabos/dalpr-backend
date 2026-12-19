"""Scheduled jobs. Run from cron / a worker:
  python -m app.cli purge            # daily: delete sightings past retention
  python -m app.cli deliver-alerts   # every minute: retry pending tasking alerts
  python -m app.cli expire-taskings  # hourly: mark expired taskings (matching also checks expiry)
  python -m app.cli create-staff EMAIL [NAME]  # first operator console login: prints a set-password link
  python -m app.cli seed-demo EMAIL            # STAGING ONLY: fake agency/drivers/reads; EMAIL runs the agency
  python -m app.cli seed-demo-driver EMAIL     # STAGING ONLY, after seed-demo: adds a filled-in driver portal to EMAIL
"""
import sys

from .db import SessionLocal, init_db
from .services import purge_expired
from .taskings import deliver_pending, expire_due



def create_staff(db, email, name=None):
    from .accounts import create_account, issue_link
    from .models import PortalRole
    acct = create_account(db, email=email, role=PortalRole.staff, user_id=None, name=name, created_by="cli")
    url = issue_link(db, acct, "invite")
    if not url.startswith("http"):
        url = "https://<your-domain>" + url + "   (set PUBLIC_BASE_URL to print full links)"
    return f"Staff account {acct.email} created. Open this link once to set a password (valid 7 days):\n{url}"


JOBS = {"purge": purge_expired, "deliver-alerts": deliver_pending, "expire-taskings": expire_due}

if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "create-staff":
        init_db()
        with SessionLocal() as db:
            print(create_staff(db, sys.argv[2], " ".join(sys.argv[3:]) or None))
            db.commit()
        sys.exit(0)
    if len(sys.argv) >= 3 and sys.argv[1] in ("seed-demo", "seed-demo-driver"):
        from .demo import DemoError, seed, seed_driver
        init_db()
        with SessionLocal() as db:
            try:
                print((seed if sys.argv[1] == "seed-demo" else seed_driver)(db, sys.argv[2]))
            except DemoError as e:
                print(e)
                sys.exit(1)
            db.commit()
        sys.exit(0)
    job = JOBS.get(sys.argv[1] if len(sys.argv) > 1 else "")
    if job is None:
        print(__doc__)
        sys.exit(1)
    init_db()
    with SessionLocal() as db:
        print(job(db))
        db.commit()
