# Crowdsourced ALPR backend (MVP)

Contributors report plate sightings (plate, time, GPS). A verified police agency looks up a plate and gets only
its single most recent sighting, never a history of where the car has been. Only verified police agencies can
search sightings; the public, private investigators and data brokers can't. The API and the rest of this document
call an agency's account a "buyer". Once lookups are paid (see "How money flows"), each one pays the platform a
fee, and the rest goes to the contributor who reported the sighting.

Stack: Python 3.11+, FastAPI, SQLAlchemy 2. SQLite by default; set `DATABASE_URL` for Postgres.

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
ADMIN_API_KEY=change-me .venv/bin/uvicorn app.main:app --reload
# interactive API docs: http://localhost:8000/docs
.venv/bin/python -m pytest -q          # 97 tests
.venv/bin/python -m app.cli purge            # retention purge (daily)
.venv/bin/python -m app.cli deliver-alerts   # retry pending police alerts (every minute)
.venv/bin/python -m app.cli expire-taskings  # mark expired taskings (hourly)
```

## Deploy (Linode or any Ubuntu VPS)

`deploy/` holds a Docker Compose stack: Postgres 16 (not exposed), the API, and Caddy for automatic HTTPS.

```bash
# on your computer
scp alpr-backend.zip root@<linode-ip>:
# on the Linode (Ubuntu 24.04)
apt-get update && apt-get install -y unzip && unzip alpr-backend.zip && cd alpr-backend
sudo bash deploy/setup.sh                 # or: sudo bash deploy/setup.sh api.yourdomain.com
```

`setup.sh` installs Docker, turns on the firewall (SSH, 80, 443), writes `deploy/.env` with a random Postgres
password and admin key, starts the stack, sets up a nightly `pg_dump` to `/var/backups/alpr` (7 days kept),
and prints the live URL. With no domain it uses the Linode's own name, `<ip-with-dashes>.ip.linodeusercontent.com`.
Read the admin key with `cat deploy/.env`. Update later with `cd deploy && docker compose up -d --build`. The API won't start until `deploy/business.env` exists (see "How money flows").

### Moving to your own domain

1. At your DNS host, point the domain at the Linode: an `A` record for `@` (and one for `www` if you want it)
   with the Linode's IPv4 address. Add `AAAA` records only if you also want IPv6. Check with `dig +short yourdomain.com`.
2. On the Linode, edit `deploy/.env` in the production folder: set `DOMAIN=yourdomain.com`, and list any old or extra
   names in `ALSO_SERVE` (space separated) so they keep serving the same site, for example
   `ALSO_SERVE="www.yourdomain.com 1-2-3-4.ip.linodeusercontent.com"`. Keep the old name there while cameras
   registered with it are in the field: they upload with POST, and their client won't follow a redirect.
3. In the staging folder's `deploy/.env`, change `PUBLIC_URL` to `https://yourdomain.com:8443`.
4. `bash deploy/redeploy.sh` in production, then in staging. Caddy gets a certificate for every name on its own.

Deploys never touch `deploy/.env`, so the domain stays set across later merges.

### Automatic deploys (GitHub Actions)

`.github/workflows/ci.yml` runs the tests (SQLite and Postgres 16) and a Docker build on every pull request and
push to `main` or `staging`. When they pass on `main`, it copies the code to the Linode with `rsync` and runs
`deploy/redeploy.sh`, which rebuilds the stack and waits for `/health`. The copy never touches `deploy/.env` or
`deploy/business.env`: those stay on the server and are never in the repository. Run `setup.sh` once first.

One-time setup:

1. Make a deploy key on your computer: `ssh-keygen -t ed25519 -N '' -C github-deploy -f alpr_deploy`.
2. Put `alpr_deploy.pub` on the Linode: append it to `/root/.ssh/authorized_keys`.
3. Get the Linode's host key from a machine you trust: `ssh-keyscan -t ed25519 <linode-ip>`.
4. In the repository, **Settings → Secrets and variables → Actions → New repository secret**, add:
   - `LINODE_HOST`: the Linode's IP or hostname
   - `LINODE_SSH_KEY`: the whole contents of the private key file `alpr_deploy`
   - `LINODE_KNOWN_HOSTS`: the line `ssh-keyscan` printed
   - optional `LINODE_USER` (default `root`); optional variable `DEPLOY_PATH` (default `/root/alpr-backend`)
5. Optional: **Settings → Environments → production** to require your approval before each deploy.

Then delete the private key from your computer. Deploy by hand any time with **Actions → CI → Run workflow** on `main`,
or on the server with `bash deploy/redeploy.sh`.

### Staging (same Linode)

A second copy of the backend runs next to production on the same server, for testing before release:

| | Production | Staging |
|---|---|---|
| Branch | `main` | `staging` |
| URL | `https://<domain>` | `https://<domain>:8443` |
| Folder on the Linode | `/root/alpr-backend` | `/root/alpr-backend-staging` |
| Compose project | `deploy` (docker-compose.yml) | `alpr-staging` (docker-compose.staging.yml) |
| Database, photos, admin key | its own | its own (never shared) |

Flow: open pull requests against `staging`. Each push to `staging` runs the tests and deploys to staging. When
it looks good, open a pull request from `staging` to `main`; merging it deploys production as before.

Staging has no Caddy of its own: production's Caddy serves port 8443 with the same certificate and proxies it to
the staging API over the shared `alpr-edge` Docker network. Until staging runs, 8443 answers 502, and production
is unaffected. Staging runs with `APP_ENV=production`, so it applies the same startup safety checks, and it has
memory and CPU caps so a test can't starve production.

The first deploy sets staging up by itself (`deploy/staging.sh`): it writes its own `deploy/.env` with a fresh
admin key and Postgres password, and copies `business.env.example` to `business.env` as test prices. Read the
staging admin key on the server with `cat /root/alpr-backend-staging/deploy/.env`. Point a test device or the
drive simulator at staging with `python -m device register --backend https://<domain>:8443 ...`, and use test
agency and buyer accounts there. If the Linode has a Cloud Firewall, allow TCP 8443 in it too.

Redeploy staging by hand with `bash /root/alpr-backend-staging/deploy/staging.sh`, or **Actions → CI → Run
workflow** on `staging`. Remove it with `cd /root/alpr-backend-staging/deploy && docker compose down -v`.

In production (`APP_ENV=production`) the server refuses to start with a weak admin key or SQLite, applies
`sql/postgres_hardening.sql` on startup (audit log and ledger become append-only), rejects agency webhook URLs that
resolve to private addresses, and with `RUN_JOBS=1` runs the purge, alert-retry and tasking-expiry jobs itself.

Tests against Postgres: `TEST_POSTGRES_URL=postgresql+psycopg://user:pw@localhost/alpr_test pytest -q`.

Auth is an `X-API-Key` header. Signup returns a key once; only its hash is stored. The admin key comes from `ADMIN_API_KEY`.

## How money flows

**Lookups are free for now, and driver pay isn't open yet.** While `LOOKUPS_FREE` is on (the default), no
agency is charged and no driver earns from a lookup. The rest of this section describes what happens once
`LOOKUPS_FREE=0` is set on the server.

Flat price per lookup (`PRICE_CENTS`). Platform fee = `max(PLATFORM_MIN_FEE_CENTS, PLATFORM_TAKE_RATE_BPS
of price)`. The rest goes to the contributor who reported the sighting that was sold. Earnings are held
`EARNINGS_HOLD_DAYS` (chargeback/fraud window), then can be paid out once they reach `MIN_PAYOUT_CENTS`.

These business settings, and the anti-abuse limits (`MAX_SPEED_KMH`, `MAX_REPORTS_PER_HOUR`,
`MAX_PURCHASES_PER_DAY`), are deployment configuration: the defaults in `app/config.py` are neutral examples,
the real values live in `deploy/business.env` on the server (copy `deploy/business.env.example`), and a
production server refuses to start without them. Privacy limits are not configuration secrets: retention,
purchase lookback, dedupe and the geofence buffer have their real defaults in the code.

Example with an $8.00 price, $1.00 minimum fee and 25% take rate: platform $2.00, reporter $6.00. If the buyer looks the plate up again later and
nobody has reported anything newer, the request is refused (409 `no_new_sighting`) instead of charging twice
for the same sighting. (`pricing.split` still supports dividing a pool across several reporters, in case a
shared pool is adopted later; it isn't used today.)

Every sale is a double-entry ledger transaction that sums to zero (`buyer:…`, `platform:revenue`,
`contributor:…`). Refunds post reversing entries; nothing is edited. `GET /v1/admin/finance` checks balance.

Payments go through `app/payments.py` (`PaymentProvider`). A deterministic fake is wired in; production would
use Stripe PaymentIntents for buyers and Stripe Connect Express + Transfers for contributor payouts.

## API

| Who | Endpoint | What |
|---|---|---|
| anyone | `POST /v1/driver-applications` | apply to drive |
| anyone | `POST /v1/contributors` | sign up as contributor; off in production unless `DRIVER_SIGNUP_OPEN=1` |
| anyone | `POST /v1/buyers` | apply as buyer (org, licence, state, declared purposes) → `pending` |
| contributor | `POST /v1/sightings` | batch of up to 500 sightings; per-item `accepted/flagged/duplicate/rejected` |
| contributor | `GET /v1/me/balance`, `/v1/me/earnings` | pending vs available earnings (never shows who bought) |
| contributor | `PUT /v1/me/payout-account`, `POST /v1/me/payouts` | connect payout account, cash out |
| buyer | `GET /v1/plates/{plate}/availability?purpose=` | yes/no + price only, no location (audited) |
| police agency | the same with `&similar=true` | also up to 20 recently seen plates close to the typed one (up to two characters changed, or one missing or extra) (`app/similar.py`), as leads for a person to check |
| buyer | `POST /v1/purchases` | plate, purpose, case_reference, idempotency_key → charge and deliver |
| buyer | `GET /v1/purchases` | your own purchase history, no locations |
| buyer | `GET /v1/purchases/{id}` | the one delivered sighting (audited), with `photo_url` when a photo is kept |
| buyer | `GET /v1/purchases/{id}/photo` | the vehicle photo for that sighting, to check the read (audited) |
| contributor | `PUT /v1/sightings/{id}/photo` | raw `image/png` (or `image/jpeg`) body ≤ 1.5 MB for one of your own sightings; optional `X-Plate-Box: x1,y1,x2,y2` (fractions of the photo) keeps the plate sharp in the face check |
| contributor | `PUT /v1/sightings/{id}/scene` | the full photo of one of your sightings, ≤ 1 MB, other plates already blurred; same `X-Plate-Box` header |
| police agency | `GET /v1/purchases/{id}/scene`, `GET /v1/taskings/{id}/scene` | the full photo for a lookup or alert (audited); `scene_url` and `scene_plate_box` (where the plate is) come with the sighting |
| camera key | `POST /v1/device/metrics` | daily totals: miles driven (meters), seconds online / moving / reading, plates confirmed / saved. Larger value per day is kept; no positions. Answers with how to count: `timezone` for its days, and `max_stop_s`, the longest stop that is still driving |
| camera key | `POST /v1/device/tuning` | counts per settings bundle in (plates found, read, seconds), bundles to run out (`app/tuning.py`) |
| contributor | `GET /v1/me/metrics?days=30` | your cameras' miles and hours: last 7 days, all time, per day |
| admin | `GET /v1/admin/contributors/{id}/metrics?days=30` | one driver's daily miles and hours (hourly pay), per camera |
| contributor | `GET /v1/me/goal` | select drivers: this month's driving time against the goal, milestones, weeks, past months. Others get `{"selected": false}` |
| admin | `PUT`/`DELETE /v1/admin/contributors/{id}/select` | put a driver on the monthly goal, or take them off (audited) |
| agency | `GET /v1/agency/me` | agency name, state, alert settings (never the secret), tasking options |
| agency | `GET /v1/taskings/{id}/photo` | photo of the latest alerted sighting, to confirm before acting (audited) |
| admin | `/v1/admin/buyers…` | list, verify (approve a subset of declared purposes), reject, suspend |
| admin | `POST /v1/admin/suppressions` | never sell a plate (protective orders, opt-outs) |
| admin | `/v1/admin/sightings/flagged`, `…/review`, `…/{id}/photo`, `…/{id}/scene` | fraud review queue, with the photos |
| admin | `GET /v1/admin/training`, `/v1/admin/training/images?labeled=`, `…/images/{id}/image` | training images: counts, the labeling queue, one image (audited) |
| admin | `POST /v1/admin/training/images/{id}/label`, `DELETE …/images/{id}` | type an image's correct plate (this also confirms or rejects the camera's read), or delete the image |
| admin | `POST /v1/admin/training/images/{id}/not-a-plate` | the camera read something that isn't a plate: reject the read, delete the image |
| admin | `GET /v1/admin/sightings/to-check`, `POST /v1/admin/sightings/reject-misread` | how many reads wait for a check, and those with no image to label; reject reads labeled with another plate earlier |
| contributor | `POST /v1/training/frames` | raw `image/jpeg` whole frame ≤ 4.8 MB for training only, from a paired camera (`X-Upload-Key`, `X-Captured-In`, `X-Frame-Info`) |
| admin | `/v1/admin/training/frames`, `…/{id}/image`, `…/export`, `DELETE …/{id}` | whole training photos: list, view, download all, delete (audited) |
| admin | `GET /v1/admin/training/marks?after=&marked=`, `PUT /v1/admin/training/frames/{id}/plates` | marking plates in whole photos: progress, the camera's found/missed totals and the next photo; save its boxes (audited) |
| admin | `GET /v1/admin/training/marks/export` | zip of marked photos with `photos.csv` and `boxes.csv`, for dalpr-device `trainer.finder` |
| admin | `GET /v1/admin/training/export` | zip of labeled images with `train.csv` and `val.csv` (`image_path,plate_text,plate_region`) |
| admin | `GET /v1/admin/tuning`, `POST /v1/admin/tuning {"light", "enabled"}` | camera tuning: for day and for night: this round, past rounds, pause or resume |
| admin | `POST /v1/admin/tuning/start-over` | after a change to the camera itself (focus, lens): test everything again |
| admin | `POST /v1/admin/purchases/{id}/refund` | reversing ledger entries |
| admin | `POST /v1/admin/retention/purge` | delete sightings past retention |
| admin | `GET /v1/admin/audit`, `/v1/admin/audit/verify` | query log; verify hash chain |

## Police taskings (hotlist)

A police department can ask to be alerted the next time a plate is sighted.

- **Who:** only verified buyers whose organisation type is a law-enforcement agency and who have the
  `law_enforcement` purpose approved.
- **Setup:** `PUT /v1/agency/alert-settings` with an https webhook URL and/or an alert email. The response
  returns a webhook signing secret once. Each webhook is signed: `X-ALPR-Signature: sha256=HMAC(secret, body)`,
  plus `X-ALPR-Alert-Id` for de-duplicating retries.
- **Create:** `POST /v1/taskings` with plate, reason (`stolen_vehicle`, `stolen_plate`, `amber_alert`,
  `silver_alert`, `missing_person`, `felony_warrant`, `wanted_suspect`), source (`agency_entry`, `ncic`,
  `state_hotlist`), case number and duration (7 to 30 days, default 14). Taskings expire on their own.
  `GET /v1/taskings`, `GET /v1/taskings/{id}`, `DELETE /v1/taskings/{id}` to list, view and cancel.
- **Matching** happens on the server as sightings arrive. The contributor's response is identical whether or not
  the plate was wanted. Sightings that are flagged for fraud, for suppressed plates, captured before the tasking
  was created, or captured in a state whose rules don't allow it are not sent.
- **Alerts** go out by webhook right away (retried by `deliver-alerts` up to 5 times) and by email (stub,
  sent once). Each alert carries only the sighting that triggered it, and a tasking sends at most one alert per
  15 minutes (`TASKING_ALERT_COOLDOWN_MIN`), so it works as a "found it" signal rather than a live tracking feed.
  `GET /v1/taskings/{id}` shows only the latest matched sighting. Alerts don't store locations: once a sighting
  is purged at 21 days, its location is gone from the tasking too.
- **Optional bonus** for the contributor whose sighting triggered an alert: `TASKING_BONUS_CENTS` (off by
  default), paid by the platform. It shows in the contributor's earnings as an ordinary "earning", so it
  doesn't reveal that a plate was wanted.
- **Per-state rules** in the rules file: `tasking_allowed`, `tasking_reasons`, `tasking_sources` and
  `tasking_max_days`, checked against the agency's state when a tasking is created and against the sighting's
  state when it matches. `@jurisdiction.register_tasking_check("TX")` adds custom code rules.
- **Audit:** created, denied, viewed, cancelled, expired, matched, match skipped (with why), delivered, failed,
  bonus paid.

## Web portals

Three browser portals are served by the API itself (no separate deploy), as plain HTML/CSS/JS in `app/portal/`
with no build step. They call the same `/v1` endpoints as the API, so every check and audit record is the same.

| Portal | Address | Who |
|---|---|---|
| Agency portal | `/portal/` | Police agency administrators and officers |
| Driver portal | `/portal/driver/` | Contributors (drivers) |
| Operator console | `/portal/admin/` | Your own staff |

The public home page is at `/`, the driver application form at `/drive/` and the shared sign-in page at `/signin/` (all in `app/site/`). The home page
describes the product for agencies and drivers. `/signin/` opens the only portal an account is linked to, or
lets the person choose when it's linked to more than one.

### Demo for sales meetings

`/demo/` is the agency portal's real screens with made-up plates, places and people: no sign-in, and no way to reach
live data (`app/demo/demo.js` answers every request in the browser tab; reloading starts over). It isn't linked from
the site. For a meeting with no internet, make a one-file copy that opens in any browser:
`python -m app.demo_page dalpr-demo.html`. Both are built from the current portal pages (`app/demo_page.py`).

### One account, several portals

An account can open any mix of the agency portal, the driver portal and the operator console with one email,
password and authenticator. Its first portal is `portal_accounts.role`/`user_id`; each extra one is a row in
`account_portals`. A cookie session acts in the portal of the endpoint it calls: agency endpoints see the
account's agency, driver endpoints its driver record, and admin endpoints its staff role. Signed-in pages show
"Switch to" links for the account's other portals.

- An agency administrator who adds an email that already has an account (for example a driver) links it to the
  agency instead of sending an invite. Removing that person takes away only the agency; their other portals
  keep working. Agencies can't reset the password of a shared sign-in.
- In the operator console's Accounts tab, staff can add the driver portal or the console to any account, or
  remove one portal from an account that has several (`POST`/`DELETE /v1/admin/accounts/{id}/portals`).
- If any linked portal needs an authenticator app, the whole account does.

### Signing in

One sign-in system serves all three (`app/accounts.py`, `app/portal_api.py`):

- Email and password (scrypt, 12+ characters), then a 6-digit code from an authenticator app (TOTP). The code
  is **required** for staff, agency administrators and officers, and optional for drivers.
- The browser gets an HttpOnly, SameSite=Strict session cookie (Secure in production). Only a hash of it is
  stored. Changing requests must also send the session's CSRF token. Sessions end after 30 minutes idle
  (`PORTAL_IDLE_MINUTES`) or 12 hours (`PORTAL_SESSION_HOURS`). 10 wrong passwords or codes lock an account for
  15 minutes.
- New people get a one-time invite link (7 days) to set their password; "Forgot password" emails a 2-hour reset
  link. An administrator's "Reset sign-in" also clears the authenticator, for a lost phone. Links carry their token
  after `#`, so it never reaches a server log. Set `PUBLIC_BASE_URL` (the compose files do) so emailed links are
  complete. **Email sending is still a stub** (`app/notify.py`): until it's wired up, the person who creates an
  invite or reset sees the link and can pass it on.
- API keys still work for devices and agency integrations, exactly as before.

**First staff login:** on the server, run
`docker compose exec api python -m app.cli create-staff you@example.com "Your Name"` and open the printed link.

### Agency portal

- **Request access:** an agency signs up (name, type, ORI, state, its first administrator). Nothing works until
  staff verify it in the operator console.
- **Hotlist, plate lookup, lookups history:** as before; every lookup needs a purpose and a case number.
- **Usage and billing:** lookups, refunds and hotlist alerts by month. Invoices appear once billing is connected.
- **People** (administrators): invite officers or administrators, turn people off (signs them out at once), reset
  sign-in, and issue an API key for the agency's own systems.
- **Alert settings** (administrators): webhook URL, alert email, new webhook secret (shown once).
- **Audit export** (administrators): CSV of everything the agency did, with who did it, the purpose and case.
- Every audit entry made from a portal session names the person (`by_email`), not just the agency.

### Driver portal

- **Accounts come from applications** (see *Driver applications*). An approved driver gets a link to set a password.
- **Cameras:** pair a camera by typing the 8-character code it shows, name it, remove it. Each camera gets its own
  API key, so removing one doesn't affect the others. Shows each camera's status, last upload, plates today, last
  state and software version.
- **Earnings** (amounts and dates only) and **Payouts** (cash out once over the minimum; bank setup through
  Stripe goes here once payouts are live).

- **Monthly goal** (`app/goals.py`), only for select drivers: those staff mark in the operator console's Drivers tab.
  Progress toward `SELECT_GOAL_HOURS` (40) hours of driving with the camera on, with milestones, a weekly pace and
  past months. It counts driving time, including red lights and other stops of up to `MAX_STOP_MINUTES` (5), and never
  speed, distance or plates. Days and months end at midnight in `DRIVER_TIMEZONE` (America/New_York). Cameras older
  than 0.16.0 leave out every stop and use UTC days; the page says so until they update.

Pairing, for device software: the camera calls `POST /v1/pairing {"hardware_id", "software_version"}` and gets a
`code` to show its owner and a `poll_token`. It then calls `POST /v1/pairing/poll {"poll_token"}` every few
seconds; once the driver has entered the code, the answer is `{"status": "paired", "api_key": ...}` (handed out
once). Codes last 15 minutes. Cameras should send `X-Device-Version` with their uploads.

### Operator console

Overview counts; agency verification queue (verify with a note on how you checked, reject, suspend, invite the
agency's first administrator); flagged sightings with photos (accept or reject); *Check plates*, where typing the plate in an
image both labels it for training and settles the camera's read (the same plate confirms it, another rejects it; reads under
`CHECK_BELOW_CONFIDENCE`, 0.95, are marked until then; *Not a license plate* rejects the read and deletes the image); labeled images to download; suppressed plates; lookups search
and refunds; drivers with cameras, balances and last-seen; finance totals and ledger check; the audit log with a
chain check; and portal accounts (add staff, turn off, reset sign-in).

### Driver applications

People apply at `/drive/` with their main city, how many hours a week they drive and what for (`app/applications.py`).
In the console's *Driver applications* tab, staff filter by city and hours, then approve, decline or put someone on the
waiting list.

- **Places:** staff set how many drivers may have a camera. An approved driver, or one with a camera paired, takes a
  place. When all are taken, nobody can be approved or pair a first camera. No number means no limit.
- **Approving** makes the driver account and shows a sign-up link to send (it works once, for 7 days). Someone who
  already has an account gets the driver portal added to it.
- **Taking a place back** revokes the driver's cameras, and they can't pair another until approved again.
- **Open sign-up is off** in production (`POST /v1/signup/driver` and `POST /v1/contributors`), because anyone could
  use it to get around the limit. `DRIVER_SIGNUP_OPEN=1` turns it back on.
- Only states where drivers may sign up (`LAUNCH_STATES`) are offered. One address can send
  `MAX_APPLICATIONS_PER_HOUR` (10). Declined applications can be deleted; the audit log holds no names or emails from them.

### Camera tuning

Cameras try different settings while they drive, and the server keeps what works (`app/tuning.py`). The score is
**plates read right, as confirmed by staff, out of all plates the camera's first scan found**.

- Day and night are separate tests, each with its own rounds, best settings and pause button. The camera tells them apart
  by the height of the sun and counts nothing around sunrise and sunset. Cameras before 0.17.0 can't, so they get no bundles.
- A round has the best settings so far and up to three others, each one step away in one setting. Cameras fetch
  them when they start with internet, switch between them every 3 minutes, and report counts only.
- Staff check reads in the *Check plates* tab. Reads from the current round come first. Typing the same plate the
  camera read counts as right. Typing another plate, or deleting an image nobody can read, counts as not right.
- A bundle is judged once it and the best each have 150 plates found and 30 reads checked. It wins when it is at least 95%
  likely to be better, and is dropped when it is at most 10% likely, still unclear at 800 found and 150 checked, or finding
  under 75% as many plates per hour as the best.
- Each step is counted, so a loss can be traced: found, some text read, confident enough, saved, reached the server, right.
  The camera also sorts plates by how they looked (clear, small, dark, washed out, blurred). Cameras from 0.21.0 send this.
- When no single step helps any more, cameras run the best settings. The *Camera tuning* tab shows all of this and has a
  pause button.
- To add a setting, add it to `SPACE` here (or to night alone, in `SPACES`) and to `TUNABLE` in dalpr-device `device/tuning.py`.

### Marking plates

In *Check plates*, *Mark plates*, staff draw a box around every plate in a whole training photo and flag those too
small or blurred to read (`app/marks.py`). A photo with no plates is saved as such. The boxes the camera's own finder made
are shown only after a photo is saved, so they can't steer the person marking. Comparing the two gives the plates the first scan
missed, which the camera tuning score can't see. The download trains the plate finder (dalpr-device `trainer/README.md`): about a
fifth of drives are kept for checking, and photos of one drive are never on both sides.

### Page security

Pages are sent with a strict Content-Security-Policy (own scripts only, no inline code, no framing, no third-party
requests). Server text is always placed with `textContent`. Photos are fetched and shown from memory, never cached.

## Ingestion checks
Plate normalised (`abc-123` → `ABC123`); time must be within the last 3 days and not in the future; valid
coordinates; the state is worked out on the server from GPS (the device's own claim is ignored) using
US Census state boundaries in `app/data/`; points outside US states are refused; collection is refused in states
that forbid it (currently ME, NH, AR) and within 2 km of their borders (`BLOCKED_BORDER_BUFFER_KM`); per-contributor hourly rate limit; idempotent on
`client_report_id`; same contributor + same plate within 10 min / 200 m is a duplicate (so you can't farm
payouts by re-reporting); and sightings implying travel faster than `MAX_SPEED_KMH` between a contributor's reports are flagged,
held out of sales, and queued for review (catches GPS spoofing).

A camera with no GPS lock still uploads its reads, at its last known coordinate, with `gps_locked: false`
and `gps_fix_age_s` (how old that coordinate was when the plate was seen). Both are stored and handed on
with the sighting (purchase report, hotlist alert webhook and email, agency portal, operator console).
Older cameras don't send them and count as locked. `db.ADDED_COLUMNS` adds the columns to existing databases at start-up.

## Safeguards built in
- **Verified buyers only.** Buyers apply with organisation, licence and declared purposes. An admin approves
  specific purposes. Every lookup needs an approved purpose and a case reference. Suspension is instant.
- **Immutable audit log.** Every signup, availability check, purchase, denial, report view, refund, suppression,
  verification and purge is logged with a SHA-256 hash chain. `audit/verify` detects edits or deletions.
  `sql/postgres_hardening.sql` adds DB triggers that block UPDATE/DELETE on audit and ledger tables.
- **No location trails.** A lookup returns only the plate's single most recent sighting, never past locations.
  That sighting must be within the last 21 days and within its jurisdiction's retention period (checked at sale
  time, not just by the purge job). The lookback can never exceed retention. Buyers have a daily purchase cap.
- **Plate photos follow the data's rules.** One small picture per sighting, stored lossless (PNG) so faint characters stay readable, uploaded by the device after the
  sighting is accepted (`app/photos.py`). **Only the newest photo of each plate is kept**: storing one deletes the
  plate's older photos, and an older one can't replace a newer one. A buyer sees a photo only for a completed,
  unrefunded purchase of that exact sighting, with the purpose still approved and the account still verified;
  agencies only through their tasking. Every view is audited. Photos are deleted with their sighting by the
  retention purge (plus a sweep for any orphaned file), are never in the DB backups, are served `no-store`,
  and blocked-state sightings (e.g. ME) never get one because the sighting is refused. Clients can't choose
  the stored file name. Files live in the `photos` Docker volume (`PHOTO_DIR`).
- **Full photos are for police only.** For each sighting the camera also sends the whole picture it read the plate
  in (`app/scenes.py`), so an agency sees the scene. The camera makes one copy per plate and blurs every other plate it
  finds, read or not, and every face, so a search never shows another car's plate. The server repeats the face check
  but has no plate detector, so it relies on the camera for the other plates. Same rules as plate photos: newest per
  plate, deleted with the sighting, every view audited, not in backups. They are never training images. New ones
  are refused (cameras retry) when the disk has less than `SCENE_MIN_FREE_MB` (3000) free.
- **Training images are the one exception to retention.** A copy of each stored photo is kept past the 21 days to
  train the plate reader (`app/training.py`). The copy holds the image and the plate staff type for it, with no time, place or
  driver. It stays linked to its sighting only until the purge deletes that sighting. Images of suppressed
  plates are deleted, and states with a retention shorter than the default are left out (override per state with
  `"training_images"` in the rules file). Settings: `KEEP_TRAINING_IMAGES=0` stops collecting,
  `TRAINING_MAX_IMAGES` (20,000) caps the store, and nothing is added while the disk has under `TRAINING_FRAMES_MIN_FREE_MB` (5,000) left. Files live in the `training` Docker volume (`TRAINING_DIR`), which the
  nightly database backup doesn't include, so download the labeled set now and then.
- **Training photos show the whole view, so nothing says where they came from.** A camera whose owner turns it on
  sends one whole frame about once a minute while driving (`app/frames.py`). It is never a sighting, never matched to a
  hotlist, and only staff can see it. The time, place, state, driver and camera aren't stored: only day or night, the
  picture's gain, shutter and focus, where the camera's plate finder saw plates, and a random number shared by the photos of
  one drive. Faces are blurred on the camera and again here. Only paired cameras can send them, and states where collection is off or retention is shorter are
  refused. They are kept until staff delete them. Nobody has read the plates in them, so suppressing a plate doesn't
  remove it from these photos. Settings: `KEEP_TRAINING_FRAMES=0` stops collecting, `TRAINING_FRAMES_MAX` (2,000,
  1 to 4 MB each) caps the store, and nothing is kept while the disk has under `TRAINING_FRAMES_MIN_FREE_MB` (5,000) left. Files live in the `training` volume, under `frames/`.
- **No faces in photos.** Devices blur faces before a photo is saved. The server checks again: every upload
  is decoded, run through the same YuNet face detector (`app/faces.py`), any face found is pixelated and
  blurred, and the photo is re-encoded without metadata before it is stored. The plate is kept sharp even if the
  detector mistakes it for a face, unless it is sure (score 0.8 or more) of a face there about as tall as the plate or taller. Photos over `PHOTO_MAX_PIXELS`
  (1280×1280) are refused before decoding. A face the server had to blur is audited
  (`sighting.photo_faces_blurred`) so devices that skip the blur stand out. If the detector can't run the
  upload gets 503 and the device retries; a production server refuses to start without it.
- **Suppression list.** Suppressed plates return the same "no data" as unknown plates, so the buyer
  can't tell; the audit log records the real reason.
- **Retention.** Sightings are deleted after 21 days by default (`DEFAULT_RETENTION_DAYS`), or a stricter
  per-jurisdiction period. Ledger and audit survive.
- **Per-jurisdiction rules.** `jurisdiction_rules.example.json` controls collection, sale, retention, and allowed
  purposes per state, and `@jurisdiction.register_check("TX")` adds custom code rules (e.g. require a warrant
  number for law-enforcement requests). It blocks collection and sale in ME, NH and AR by default. **Not legal advice: counsel must confirm every entry.**
- **Contributor privacy from buyers and vice versa.** Buyers never see contributor IDs; contributors never see
  buyers or purposes.

## Not done yet (next steps)
1. Real Stripe integration and buyer KYB (e.g. Stripe Identity / Middesk) instead of manual approval only.
2. Real email sending for alerts, and
   per-agency billing for taskings if you want to charge for them.
3. Photos are on local disk (one volume on the Linode). At scale, move them to object storage with
   short-lived signed URLs, and add face/other-plate blurring if counsel wants it.
4. Alembic migrations (today tables are created on startup, so a schema change needs a manual migration), a
   separate Postgres role for the app so even the app can't drop the append-only triggers, and an advisory lock for audit appends under load.
5. The contributor mobile app. Single sign-on (SAML/OIDC) for agencies that want it, and passkeys.
6. Counsel review of the rules file, terms of service, and the buyer agreement.

## License

Copyright (C) 2026 the dalpr-backend contributors.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero
General Public License as published by the Free Software Foundation, version 3 or (at your option) any later
version. If you run a modified version as a network service, you must offer its source to its users.
It is distributed WITHOUT ANY WARRANTY. See [LICENSE](LICENSE) for details.

The face detector `app/data/face_detection_yunet_2023mar.onnx` is YuNet from the OpenCV Model Zoo, MIT license
(see `app/data/YUNET_LICENSE.txt`).

Production business settings (prices, fees, payout rules, anti-abuse limits) are deployment configuration
and are not part of this repository; see "How money flows".
