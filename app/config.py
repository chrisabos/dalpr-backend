"""Runtime configuration. Everything money- or policy-related is configurable."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


BUSINESS_ENV = ("PRICE_CENTS", "PLATFORM_MIN_FEE_CENTS", "PLATFORM_TAKE_RATE_BPS", "EARNINGS_HOLD_DAYS",
                "MIN_PAYOUT_CENTS", "MAX_SPEED_KMH", "MAX_REPORTS_PER_HOUR", "MAX_PURCHASES_PER_DAY",
                "TASKING_BONUS_CENTS")


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "sqlite:///./alpr.db")
    # Hosts (Render, Fly, Heroku-style) hand out postgres:// URLs; SQLAlchemy needs the driver named.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass
class Settings:
    # "production" turns on startup safety checks (real admin key, no SQLite, https-only webhooks).
    app_env: str = field(default_factory=lambda: os.environ.get("APP_ENV", "development"))
    database_url: str = field(default_factory=_database_url)
    admin_api_key: str = field(default_factory=lambda: os.environ.get("ADMIN_API_KEY", "dev-admin-key"))
    # Run the purge / alert-retry / tasking-expiry jobs inside the web process (single-instance hosting).
    run_jobs_in_process: bool = field(default_factory=lambda: os.environ.get("RUN_JOBS") == "1")

    # Business settings (BUSINESS_ENV below): the defaults here are neutral EXAMPLE values for development
    # and tests. Production values live in deploy/business.env on the server, never in this repository,
    # and a production server refuses to start unless each one is set explicitly.
    # Privacy and safety limits (retention, lookback, dedupe, geofence buffer, tasking limits) are not
    # business settings: their defaults are the real ones, published here so anyone can check them.

    # --- Pricing (all in cents) ---
    # Lookups are free while there is no pricing model. This overrides PRICE_CENTS, so nobody is charged and
    # drivers earn nothing from lookups. Set LOOKUPS_FREE=0 in deploy/business.env to start charging.
    lookups_free: bool = field(default_factory=lambda: os.environ.get("LOOKUPS_FREE", "1") != "0")
    # Flat price per lookup. A lookup delivers only the plate's single most recent sighting.
    price_cents: int = field(default_factory=lambda: _env_int("PRICE_CENTS", 500))
    # Platform keeps max(min fee, take rate * price). The remainder is the contributor pool.
    platform_min_fee_cents: int = field(default_factory=lambda: _env_int("PLATFORM_MIN_FEE_CENTS", 100))
    platform_take_rate_bps: int = field(default_factory=lambda: _env_int("PLATFORM_TAKE_RATE_BPS", 2000))  # 20% (example)
    # Contributor earnings are held this long before they can be paid out (fraud / chargeback window).
    earnings_hold_days: int = field(default_factory=lambda: _env_int("EARNINGS_HOLD_DAYS", 7))
    min_payout_cents: int = field(default_factory=lambda: _env_int("MIN_PAYOUT_CENTS", 500))

    # --- Sighting validation ---
    max_sighting_age_days: int = field(default_factory=lambda: _env_int("MAX_SIGHTING_AGE_DAYS", 3))
    # Reads the camera was less sure of than this (0-1) are marked for staff to check (app/checks.py).
    check_below_confidence: float = field(default_factory=lambda: float(os.environ.get("CHECK_BELOW_CONFIDENCE", 0.95)))
    dedupe_window_seconds: int = field(default_factory=lambda: _env_int("DEDUPE_WINDOW_SECONDS", 600))
    dedupe_radius_m: float = field(default_factory=lambda: float(os.environ.get("DEDUPE_RADIUS_M", 200)))
    max_plausible_speed_kmh: float = field(default_factory=lambda: float(os.environ.get("MAX_SPEED_KMH", 300)))
    # Refuse sightings within this distance of any state whose rules forbid collection
    # (covers GPS error and the approximate border data).
    blocked_border_buffer_km: float = field(default_factory=lambda: float(os.environ.get("BLOCKED_BORDER_BUFFER_KM", 2)))
    max_reports_per_contributor_per_hour: int = field(default_factory=lambda: _env_int("MAX_REPORTS_PER_HOUR", 1000))

    # --- Purchases / privacy ---
    # Only a sighting newer than this can be sold. Never longer than retention (see effective_lookback_days).
    purchase_lookback_days: int = field(default_factory=lambda: _env_int("PURCHASE_LOOKBACK_DAYS", 21))
    max_purchases_per_buyer_per_day: int = field(default_factory=lambda: _env_int("MAX_PURCHASES_PER_DAY", 20))
    default_retention_days: int = field(default_factory=lambda: _env_int("DEFAULT_RETENTION_DAYS", 21))

    # --- Plate photos (app/photos.py) ---
    photo_dir: str = field(default_factory=lambda: os.environ.get("PHOTO_DIR", "./photos"))
    photo_max_bytes: int = field(default_factory=lambda: _env_int("PHOTO_MAX_BYTES", 1_500_000))
    photo_max_pixels: int = field(default_factory=lambda: _env_int("PHOTO_MAX_PIXELS", 1280 * 1280))
    # For full photos. Plate photos are stored lossless.
    photo_jpeg_quality: int = field(default_factory=lambda: _env_int("PHOTO_JPEG_QUALITY", 80))

    # --- Full photos for police (app/scenes.py) ---
    scene_max_bytes: int = field(default_factory=lambda: _env_int("SCENE_MAX_BYTES", 1_000_000))
    scene_max_pixels: int = field(default_factory=lambda: _env_int("SCENE_MAX_PIXELS", 2560 * 1440))
    # Refuse new ones (cameras retry later) when the disk has less than this free.
    scene_min_free_mb: int = field(default_factory=lambda: _env_int("SCENE_MIN_FREE_MB", 3000))

    # --- Training images (app/training.py): plate photos kept past retention to train the plate reader ---
    keep_training_images: bool = field(default_factory=lambda: os.environ.get("KEEP_TRAINING_IMAGES", "1") == "1")
    training_dir: str = field(default_factory=lambda: os.environ.get("TRAINING_DIR", "./training"))
    # Stop collecting at this many images, so the store can't fill the disk (about 50 to 400 KB each).
    training_max_images: int = field(default_factory=lambda: _env_int("TRAINING_MAX_IMAGES", 20_000))

    # --- Training photos (app/frames.py): whole camera frames, from cameras whose owner turned them on ---
    keep_training_frames: bool = field(default_factory=lambda: os.environ.get("KEEP_TRAINING_FRAMES", "1") == "1")
    # Full camera resolution, roughly 1 to 4 MB each (dark, noisy pictures are the large ones).
    training_frames_max: int = field(default_factory=lambda: _env_int("TRAINING_FRAMES_MAX", 2_000))
    training_frame_max_bytes: int = field(default_factory=lambda: _env_int("TRAINING_FRAME_MAX_BYTES", 4_800_000))  # the web proxy stops at 5 MB
    training_frame_max_pixels: int = field(default_factory=lambda: _env_int("TRAINING_FRAME_MAX_PIXELS", 4608 * 2592))
    # Stop collecting these and training images while the disk has less than this left: the database is on the same one.
    training_frames_min_free_mb: int = field(default_factory=lambda: _env_int("TRAINING_FRAMES_MIN_FREE_MB", 5_000))
    training_frame_jpeg_quality: int = field(default_factory=lambda: _env_int("TRAINING_FRAME_JPEG_QUALITY", 85))

    # --- Police taskings (hotlist) ---
    law_enforcement_org_types: tuple = ("law_enforcement_agency", "police_department", "sheriff_office", "state_police")
    tasking_reasons: tuple = ("stolen_vehicle", "stolen_plate", "amber_alert", "silver_alert", "missing_person",
                              "felony_warrant", "wanted_suspect")
    tasking_sources: tuple = ("agency_entry", "ncic", "state_hotlist")
    tasking_min_days: int = field(default_factory=lambda: _env_int("TASKING_MIN_DAYS", 7))
    tasking_max_days: int = field(default_factory=lambda: _env_int("TASKING_MAX_DAYS", 30))
    tasking_default_days: int = field(default_factory=lambda: _env_int("TASKING_DEFAULT_DAYS", 14))
    max_active_taskings_per_agency: int = field(default_factory=lambda: _env_int("MAX_ACTIVE_TASKINGS", 500))
    # At most one alert per tasking per cooldown, so a tasking is a "found it" signal, not a live tracking feed.
    tasking_alert_cooldown_minutes: int = field(default_factory=lambda: _env_int("TASKING_ALERT_COOLDOWN_MIN", 15))
    # Optional bonus to the contributor whose sighting triggered an alert (0 = off). Paid by the platform.
    tasking_bonus_cents: int = field(default_factory=lambda: _env_int("TASKING_BONUS_CENTS", 0))
    alert_max_attempts: int = field(default_factory=lambda: _env_int("ALERT_MAX_ATTEMPTS", 5))
    allow_insecure_webhooks: bool = field(default_factory=lambda: os.environ.get("ALLOW_INSECURE_WEBHOOKS") == "1")

    # --- Select drivers (app/goals.py) ---
    # Hours of driving with the camera on that make up the monthly goal.
    select_goal_hours: int = field(default_factory=lambda: _env_int("SELECT_GOAL_HOURS", 40))
    # Sent to cameras with every metrics upload. Their days, and so the goal's months, end at midnight here.
    driver_timezone: str = field(default_factory=lambda: os.environ.get("DRIVER_TIMEZONE", "America/New_York"))
    # A stop up to this long (a red light) counts as driving time; a longer one counts as parked.
    max_stop_minutes: int = field(default_factory=lambda: _env_int("MAX_STOP_MINUTES", 5))

    # --- Web portals (app/accounts.py) ---
    # Where people reach the portals, for links in invite and reset emails, e.g. https://app.example.com
    public_base_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_BASE_URL", "").rstrip("/"))
    portal_session_hours: int = field(default_factory=lambda: _env_int("PORTAL_SESSION_HOURS", 12))
    # Signed out after this long with no activity (CJIS 5.5.5 asks for a session lock at 30 minutes).
    portal_idle_minutes: int = field(default_factory=lambda: _env_int("PORTAL_IDLE_MINUTES", 30))
    # Roles that must use an authenticator app. Drivers may turn it on but don't have to.
    portal_mfa_roles: tuple = ("staff", "agency_admin", "officer")
    portal_max_failed_logins: int = field(default_factory=lambda: _env_int("PORTAL_MAX_FAILED_LOGINS", 10))
    portal_lockout_minutes: int = field(default_factory=lambda: _env_int("PORTAL_LOCKOUT_MINUTES", 15))
    portal_min_password_length: int = 12
    invite_valid_days: int = field(default_factory=lambda: _env_int("INVITE_VALID_DAYS", 7))
    reset_valid_hours: int = field(default_factory=lambda: _env_int("RESET_VALID_HOURS", 2))
    pairing_code_minutes: int = field(default_factory=lambda: _env_int("PAIRING_CODE_MINUTES", 15))
    max_pair_failures_per_hour: int = field(default_factory=lambda: _env_int("MAX_PAIR_FAILURES_PER_HOUR", 10))
    # Phone-only camera setup (docs in accounts.py, "camera setup"): a camera on home Wi-Fi checks in, the
    # portal links the driver to it, and the camera redeems a code the portal issued.
    camera_checkin_minutes: int = field(default_factory=lambda: _env_int("CAMERA_CHECKIN_MINUTES", 30))
    setup_link_minutes: int = field(default_factory=lambda: _env_int("SETUP_LINK_MINUTES", 15))
    max_redeem_failures_per_hour: int = field(default_factory=lambda: _env_int("MAX_REDEEM_FAILURES_PER_HOUR", 20))
    # US states where drivers may sign up, comma-separated (e.g. "SC"). Empty: any state where collection
    # is allowed by the jurisdiction rules. Set it once the launch state is chosen.
    launch_states: tuple = field(default_factory=lambda: tuple(
        s.strip().upper() for s in os.environ.get("LAUNCH_STATES", "").split(",") if s.strip()))

    # Driver accounts come from approved applications (app/applications.py). Open sign-up through the API is for
    # development and tests; on a server it is off unless this is 1.
    driver_signup_open: bool = field(default_factory=lambda: os.environ.get(
        "DRIVER_SIGNUP_OPEN", "0" if os.environ.get("APP_ENV") == "production" else "1") == "1")
    max_applications_per_hour: int = field(default_factory=lambda: _env_int("MAX_APPLICATIONS_PER_HOUR", 10))  # per address

    # Per-jurisdiction overrides, JSON. See app/jurisdiction.py for the schema.
    jurisdiction_rules: dict = field(
        default_factory=lambda: json.loads(os.environ.get("JURISDICTION_RULES_JSON", "{}"))
        or json.load(open(os.environ.get("JURISDICTION_RULES_FILE", os.path.join(os.path.dirname(__file__), "..", "jurisdiction_rules.example.json"))))
    )

    def check_production(self) -> None:
        """Refuse to start a production server with unsafe settings."""
        if self.app_env != "production":
            return
        problems = []
        if self.admin_api_key in ("", "dev-admin-key", "change-me") or len(self.admin_api_key) < 32:
            problems.append("ADMIN_API_KEY must be set to a random value of at least 32 characters")
        if self.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL must point at Postgres")
        if self.allow_insecure_webhooks:
            problems.append("ALLOW_INSECURE_WEBHOOKS must be off")
        try:
            ZoneInfo(self.driver_timezone)
        except (OSError, ValueError, KeyError):
            problems.append("DRIVER_TIMEZONE must be a time zone name such as America/New_York")
        missing = [n for n in BUSINESS_ENV if n not in os.environ]
        if missing:
            problems.append("business settings must be set explicitly (deploy/business.env): " + ", ".join(missing))
        from . import faces
        if not faces.available():
            problems.append("the photo face detector can't load (opencv-python-headless and app/data/face_detection_yunet_2023mar.onnx)")
        if problems:
            raise RuntimeError("unsafe production config: " + "; ".join(problems))

    @property
    def cookie_secure(self) -> bool:
        # Production and staging are https-only; plain-http local development needs a non-Secure cookie.
        return self.app_env == "production"

    @property
    def effective_lookback_days(self) -> int:
        return min(self.purchase_lookback_days, self.default_retention_days)


settings = Settings()
