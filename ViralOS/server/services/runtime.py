"""Shared runtime singletons, per-user helpers, and auth guards for ViralOS Studio."""
from __future__ import annotations

import logging
import secrets
import socket
import sys
import threading
import time
from ViralOS.server.growth import GrowthService
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List

socket.setdefaulttimeout(90)

from flask import abort, g, jsonify, redirect, request, session, url_for

from config import cfg
from ViralOS.gem import GemCoverProcessor, GemStore, StorageCleaner
from ViralOS.server.analytics.service import AnalyticsService
from ViralOS.server.youtube_analytics.service import YouTubeAnalyticsService
from ViralOS.server.instagram import InstagramAutomationWorker, InstagramStore
from ViralOS.server.instagram.funnel import FunnelEngine
from ViralOS.server.campaigns import CampaignFallbackWorker, CampaignService, CampaignStore
from ViralOS.server.services.db import Database
from ViralOS.server.services.mailsetu import MailSetuClient
from ViralOS.server.services.uploaders import CloudUploaders

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("viralos")

PUBLIC_BASE_URL = cfg.PUBLIC_BASE_URL
DEFAULT_DRIVE_FOLDER_ID = cfg.DRIVE_FOLDER_ID
DEFAULT_AUTO_POLL = cfg.AUTO_POLL_DRIVE
DEFAULT_POLL_SEC = cfg.POLL_INTERVAL_SECONDS

DEFAULT_ADMIN_EMAIL = cfg.DEFAULT_ADMIN_EMAIL
DEFAULT_ADMIN_PASSWORD = cfg.DEFAULT_ADMIN_PASSWORD
ADMIN_OTP_TTL_SEC = 300       # 5 minutes to enter OTP
ADMIN_SESSION_TTL_SEC = 1800  # 30 minutes unlocked admin session

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
DATA_DIR = cfg.DATA_DIR
MEDIA_DIR = DATA_DIR / "media"
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
for _d in (DATA_DIR, MEDIA_DIR, UPLOAD_DIR, THUMB_DIR):
    _d.mkdir(parents=True, exist_ok=True)

db = Database(DATA_DIR / "viralos.db")
gem_store = GemStore(DATA_DIR / "viralos.db", db, DATA_DIR)
gem_processor = GemCoverProcessor(db, gem_store, DATA_DIR)
storage_cleaner = StorageCleaner(DATA_DIR, DATA_DIR / "viralos.db")
storage_cleaner.run_maintenance()

_active_jobs_lock = threading.Lock()
_active_jobs = set()
mailsetu = MailSetuClient()
uploaders = CloudUploaders()

# Ensure Default Admin Account exists on startup
default_admin = db.ensure_default_admin(DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_PASSWORD, name="Spidey")

# Recover any jobs left stuck in "running" or "queued" after a server restart/redeploy
# Re-schedule them automatically (~15s after boot) so the background scheduler resumes them
# without requiring a manual "Post Now" click, while respecting max_retries to avoid crash loops.
for _stuck_status in ("running", "queued"):
    for _stuck in db.list_jobs(user_id=None, status_filter=_stuck_status, limit=100):
        _retries = int(_stuck.get("retry_count") or 0)
        _max_r = int(_stuck.get("max_retries") or 3)
        if _retries < _max_r:
            db.update_job(
                _stuck["job_id"],
                status="scheduled",
                scheduled_for=time.time() + 15,
                retry_count=_retries + 1,
                error="Resuming upload automatically after server restart...",
            )
        else:
            db.update_job(
                _stuck["job_id"],
                status="failed",
                error="Interrupted by server restart (max retries reached) — tap Post Now to upload.",
            )

# Instagram Automation singletons initialized below helpers

# Analytics singleton (auto-migrates existing jobs safely on startup)
analytics_service = AnalyticsService(DATA_DIR / "viralos.db")
analytics_service.migrate_existing_jobs()
analytics_service.cleanup_stale_channel_handles()
analytics_service.prune_youtube_only_jobs()
youtube_analytics_service = YouTubeAnalyticsService(DATA_DIR / "viralos.db")
youtube_analytics_service.migrate_existing_jobs()
youtube_analytics_service.cleanup_stale_channel_handles()


def resolve_app_attr(name: str, default: Any) -> Any:
    """Allow unit tests patching `ViralOS.server.app.<name>` to intercept worker/route calls cleanly."""
    app_mod = sys.modules.get("ViralOS.server.app")
    if app_mod is not None and hasattr(app_mod, name):
        return getattr(app_mod, name)
    return default


def load_or_create_secret() -> str:
    env_sec = cfg.FLASK_SECRET_KEY
    if env_sec:
        return env_sec
    sec_file = DATA_DIR / ".flask_secret"
    if sec_file.exists():
        return sec_file.read_text(encoding="utf-8").strip()
    val = secrets.token_hex(32)
    sec_file.write_text(val, encoding="utf-8")
    return val


# --- Auth & Per-User Context Decorators ---
def require_login(fn: Callable) -> Callable:
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not g.user:
            return redirect(url_for("login_page"))
        if not g.user["is_verified"]:
            return redirect(url_for("verify_email_page"))
        return fn(*args, **kwargs)
    return wrapper


def require_api_user(fn: Callable) -> Callable:
    """Accept either logged-in verified browser session OR per-user X-API-Secret header."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if g.user and g.user["is_verified"]:
            g.api_user = g.user
            return fn(*args, **kwargs)
        secret = request.headers.get("X-API-Secret", "").strip()
        u = db.get_user_by_api_secret(secret)
        if not u or not u["is_verified"]:
            return jsonify({"error": "Unauthorized. Log in or provide your valid X-API-Secret."}), 401
        g.api_user = u
        return fn(*args, **kwargs)
    return wrapper


def require_admin_role(fn: Callable) -> Callable:
    """Strict admin-only gate: public & regular users receive 403 Forbidden."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not g.user or not g.user["is_verified"] or g.user["role"] != "admin":
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def require_admin_otp(fn: Callable) -> Callable:
    """Requires admin role PLUS recent OTP verified via DEFAULT_ADMIN_EMAIL."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not g.user or not g.user["is_verified"] or g.user["role"] != "admin":
            abort(403)
        verified_at = float(session.get("admin_otp_verified_at") or 0)
        if time.time() - verified_at > ADMIN_SESSION_TTL_SEC:
            if request.path.startswith("/admin/api/"):
                return jsonify({"error": "Admin OTP verification required."}), 403
            return redirect(url_for("admin_otp_page"))
        return fn(*args, **kwargs)
    return wrapper


# --- Per-User Settings Helpers ---
def user_drive_folder(uid: int) -> str:
    fallback = DEFAULT_DRIVE_FOLDER_ID if uid == default_admin["id"] else ""
    return db.get_setting(uid, "drive_folder_id", fallback)


def user_auto_poll(uid: int) -> bool:
    return db.get_setting(uid, "auto_poll_drive", "true" if DEFAULT_AUTO_POLL else "false").lower() == "true"


def user_auto_delete_drive(uid: int) -> bool:
    return db.get_setting(uid, "auto_delete_drive_after_upload", "true").lower() == "true"


def user_attach_drive_cover(uid: int) -> bool:
    return db.get_setting(uid, "attach_drive_cover", "true").lower() == "true"


def user_poll_sec(uid: int) -> int:
    return max(60, int(db.get_setting(uid, "poll_interval_seconds", str(DEFAULT_POLL_SEC)) or DEFAULT_POLL_SEC))


def user_max_retries(uid: int) -> int:
    return max(0, min(5, int(db.get_setting(uid, "max_retries", "2") or 2)))


def get_user_creds(uid: int) -> Dict[str, str]:
    keys = (
        "yt_client_id", "yt_client_secret", "yt_refresh_token", "yt_connected_email",
        "drive_client_id", "drive_client_secret", "drive_refresh_token", "drive_connected_email",
        "google_client_id", "google_client_secret", "google_refresh_token",
        "ig_user_id", "meta_access_token", "meta_graph_version",
        "mailsetu_base_url", "mailsetu_send_mode", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "mailsetu_reply_to", "notify_email_to",
    )
    return {k: db.get_setting(uid, k, "") for k in keys}


def get_user_uploaders(uid: int) -> CloudUploaders:
    is_super = (uid == default_admin["id"])
    return CloudUploaders(creds=get_user_creds(uid), allow_env_fallback=is_super)


def get_global_mailsetu() -> MailSetuClient:
    """MailSetu is strictly Admin-managed (stored under default_admin settings, fallback to server .env)."""
    aid = default_admin["id"]
    overrides = {}
    for k in ("mailsetu_base_url", "mailsetu_send_mode", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "mailsetu_reply_to", "notify_email_to"):
        v = db.get_setting(aid, k, "").strip()
        if v:
            overrides[k] = v
    return MailSetuClient(overrides=overrides) if overrides else mailsetu


def get_global_base_url() -> str:
    custom = db.get_setting(default_admin["id"], "public_base_url", "").strip().rstrip("/")
    return custom or PUBLIC_BASE_URL or "https://viralos.apps.bot-hosting.cloud"


def get_user_mailsetu(uid: int) -> MailSetuClient:
    return resolve_app_attr("get_global_mailsetu", get_global_mailsetu)()


def user_public_base_url(uid: int) -> str:
    return get_global_base_url()


def user_daily_goal(uid: int) -> int:
    try:
        return max(1, min(50, int(db.get_setting(uid, "daily_goal", "6") or 6)))
    except ValueError:
        return 6


def user_require_approval(uid: int) -> bool:
    return db.get_setting(uid, "require_approval_before_post", "false").lower() == "true"


def user_auto_schedule(uid: int) -> bool:
    return db.get_setting(uid, "auto_schedule_enabled", "false").lower() == "true"


def user_schedule_gap_mins(uid: int) -> int:
    try:
        return max(5, min(1440, int(db.get_setting(uid, "schedule_gap_minutes", "120") or 120)))
    except ValueError:
        return 120


def user_auto_platforms(uid: int, up: CloudUploaders) -> List[str]:
    yt_on = db.get_setting(uid, "auto_youtube", "true").lower() == "true"
    ig_on = db.get_setting(uid, "auto_instagram", "false").lower() == "true"
    plats = []
    if yt_on and up.youtube_ready:
        plats.append("youtube")
    if ig_on and up.instagram_ready:
        plats.append("instagram")
    if not plats:
        if up.youtube_ready:
            plats.append("youtube")
        if up.instagram_ready:
            plats.append("instagram")
    return plats or ["youtube"]


# Instagram Automation singletons (initialized after helper definitions)
ig_store = InstagramStore(DATA_DIR / "viralos.db")
ig_funnel = FunnelEngine(
    store=ig_store,
    get_public_base_url=user_public_base_url,
    get_mailsetu_client=get_user_mailsetu,
)
ig_worker = InstagramAutomationWorker(store=ig_store, funnel=ig_funnel)
analytics_service.ig_store = ig_store

# Zero-Touch Comment-to-DM Auto-Campaigns singletons
campaign_store = CampaignStore(DATA_DIR / "viralos.db")
campaign_service = CampaignService(store=campaign_store, ig_store=ig_store, get_public_base_url=user_public_base_url)
campaign_worker = CampaignFallbackWorker(service=campaign_service, poll_interval_sec=30.0)

# Growth & Health Hub singleton (Disk Guard, Smart Peak Slots, Winners, Hook A/B, Daily Digest)
growth_service = GrowthService(
    db=db,
    ig_store=ig_store,
    storage_cleaner=storage_cleaner,
    data_dir=DATA_DIR,
    get_user_uploaders=get_user_uploaders,
    get_user_mailsetu=get_user_mailsetu,
)
