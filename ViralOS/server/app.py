"""
ViralOS Studio v3 — Multi-User Flask + Tailwind Pro + Email Verification + OTP-Gated Admin Panel
"""
import hashlib
import json
import logging
import os
import re
import secrets
import socket
socket.setdefaulttimeout(90)
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode
import requests
from typing import Any, Dict, List, Optional

from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template,
    request, send_from_directory, session, url_for,
)

from ViralOS.server.services.db import Database
from ViralOS.server.services.mailsetu import MailSetuClient
from ViralOS.server.services.uploaders import CloudUploaders
from ViralOS.server.fetcher import create_fetcher_blueprint, maybe_run_scheduled_fetch
from ViralOS.server.instagram import InstagramStore, InstagramAutomationWorker, create_instagram_blueprint
from ViralOS.server.instagram.funnel import FunnelEngine
from ViralOS.server.services.video_tools import extract_thumbnail, inspect_video
from ViralOS.gem import GemCoverProcessor, GemStore, StorageCleaner, create_gem_blueprint
from config import cfg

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

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = cfg.DATA_DIR
MEDIA_DIR = DATA_DIR / "media"
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
for d in (DATA_DIR, MEDIA_DIR, UPLOAD_DIR, THUMB_DIR):
    d.mkdir(parents=True, exist_ok=True)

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

# Recover any jobs left stuck in "running" after a server restart/redeploy
for _stuck in db.list_jobs(user_id=None, status_filter="running", limit=100):
    db.update_job(_stuck["job_id"], status="failed", error="Interrupted by server restart — tap Post Now to upload.")

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
app = Flask(__name__, template_folder=str(TEMPLATES_DIR))
def _load_or_create_secret() -> str:
    env_sec = cfg.FLASK_SECRET_KEY
    if env_sec:
        return env_sec
    sec_file = DATA_DIR / ".flask_secret"
    if sec_file.exists():
        return sec_file.read_text(encoding="utf-8").strip()
    val = secrets.token_hex(32)
    sec_file.write_text(val, encoding="utf-8")
    return val

app.secret_key = _load_or_create_secret()
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"


# --- Auth & Per-User Context ---
@app.before_request
def load_current_user():
    g.user = None
    uid = session.get("user_id")
    if uid:
        u = db.get_user_by_id(int(uid))
        if u and u["is_active"] and float(u.get("blocked_until") or 0) <= time.time():
            g.user = u
        else:
            session.clear()


def require_login(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not g.user:
            return redirect(url_for("login_page"))
        if not g.user["is_verified"]:
            return redirect(url_for("verify_email_page"))
        return fn(*args, **kwargs)
    return wrapper


def require_api_user(fn):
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


def require_admin_role(fn):
    """Strict admin-only gate: public & regular users receive 403 Forbidden."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not g.user or not g.user["is_verified"] or g.user["role"] != "admin":
            abort(403)
        return fn(*args, **kwargs)
    return wrapper


def require_admin_otp(fn):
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
        "mailsetu_base_url", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "notify_email_to",
    )
    return {k: db.get_setting(uid, k, "") for k in keys}


def get_user_uploaders(uid: int) -> CloudUploaders:
    is_super = (uid == default_admin["id"])
    return CloudUploaders(creds=get_user_creds(uid), allow_env_fallback=is_super)


def get_global_mailsetu() -> MailSetuClient:
    """MailSetu is strictly Admin-managed (stored under default_admin settings, fallback to server .env)."""
    aid = default_admin["id"]
    overrides = {}
    for k in ("mailsetu_base_url", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "notify_email_to"):
        v = db.get_setting(aid, k, "").strip()
        if v:
            overrides[k] = v
    return MailSetuClient(overrides=overrides) if overrides else mailsetu


def get_global_base_url() -> str:
    custom = db.get_setting(default_admin["id"], "public_base_url", "").strip().rstrip("/")
    return custom or PUBLIC_BASE_URL or "https://viralos.apps.bot-hosting.cloud"


def get_user_mailsetu(uid: int) -> MailSetuClient:
    return get_global_mailsetu()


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


# --- Automatic Google Drive Post-Upload Cleanup ---
def _auto_delete_drive_after_publish(uid: int, user_up: CloudUploaders, job_id: str, src_ref: str, yt_title: str) -> None:
    if not src_ref or not user_auto_delete_drive(uid):
        return
    folder_id = user_drive_folder(uid)
    if not folder_id or not user_up.drive_ready:
        return
    try:
        res = user_up.delete_drive_clip_pair(src_ref, allowed_folder_id=folder_id)
        removed = res.get("deleted") or []
        errs = res.get("errors") or []
        if removed:
            names = ", ".join(f"{it['name']} ({it['action']})" for it in removed)
            db.log_event("drive.auto_deleted", f"Auto-deleted after upload ({yt_title}): {names}", user_id=uid)
        if errs:
            err_txt = "; ".join(f"{it.get('name')}: {it.get('error')}" for it in errs)
            db.log_event("drive.auto_delete_warn", f"Partial Drive cleanup for {yt_title}: {err_txt}", level="WARNING", user_id=uid)
    except Exception as exc:
        log.warning("Auto-delete Drive clip failed (job=%s, ref=%s): %s", job_id, src_ref, exc)
        db.log_event("drive.auto_delete_warn", f"Could not auto-delete Drive clip for {yt_title}: {exc}", level="WARNING", user_id=uid)


# --- Core Background Upload Worker ---
def execute_job(job_id: str):
    with _active_jobs_lock:
        if job_id in _active_jobs:
            return
        _active_jobs.add(job_id)
    try:
        _execute_job_inner(job_id)
    finally:
        with _active_jobs_lock:
            _active_jobs.discard(job_id)


def _execute_job_inner(job_id: str):
    job = db.get_job(job_id)
    if not job:
        return
    uid = int(job["user_id"])
    owner = db.get_user_by_id(uid)
    owner_email = owner["email"] if owner else None
    token = secrets.token_urlsafe(16)
    media_path = MEDIA_DIR / f"{token}.mp4"
    cover_path = None
    platforms = json.loads(job.get("platforms_json") or '["youtube","instagram"]')
    tags = json.loads(job.get("tags_json") or '["gta6","shorts","gaming"]')
    yt_title = job["title"]
    yt_desc = job.get("yt_description") or yt_title
    ig_cap = job.get("ig_caption") or yt_title
    privacy = job.get("privacy") or "public"

    db.update_job(job_id, status="running", error="")
    db.log_event("job.started", f"Started job {job_id}: {yt_title}", user_id=uid)

    user_up = get_user_uploaders(uid)
    yt_url, ig_id = job.get("youtube_url") or "", job.get("instagram_id") or ""
    try:
        src_type = job.get("source_type")
        src_ref = job.get("source_ref") or ""
        if src_type == "file":
            src_path = Path(src_ref)
            if not src_path.exists():
                raise FileNotFoundError("Uploaded video file no longer exists on disk.")
            media_path.write_bytes(src_path.read_bytes())
        elif src_type == "drive":
            db.update_job(job_id, error="Step 1/2: Downloading clip from Google Drive...")
            user_up.download_from_drive(src_ref, media_path)
        elif src_type == "url":
            user_up.download_from_url(src_ref, media_path)
        else:
            raise ValueError(f"Unknown source_type: {src_type}")

        info = inspect_video(media_path)
        thumb_name = f"{job_id}.jpg"
        has_thumb = extract_thumbnail(media_path, THUMB_DIR / thumb_name)
        db.update_job(job_id, duration_sec=info["duration_sec"], thumbnail=f"/thumbs/{thumb_name}" if has_thumb else "")

        if "youtube" in platforms and not yt_url:
            db.update_job(job_id, error="Step 2/2: Uploading to YouTube Shorts...")
            yt_url = user_up.upload_youtube_shorts(media_path, yt_title, yt_desc, tags, privacy)
            db.log_event("youtube.uploaded", f"{yt_title} -> {yt_url}", user_id=uid)

        if "instagram" in platforms and not ig_id:
            db.update_job(job_id, error="Uploading to Instagram Reels...")
            base_url = user_public_base_url(uid)
            cover_url = ""
            cover_ref = (job.get("cover_ref") or "").strip()
            if cover_ref and src_type == "drive" and user_attach_drive_cover(uid):
                try:
                    raw_cover = MEDIA_DIR / f"{token}_cover.tmp"
                    user_up.download_from_drive(cover_ref, raw_cover)
                    head = raw_cover.read_bytes()[:8]
                    ext = ".png" if head.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
                    cover_path = MEDIA_DIR / f"{token}_cover{ext}"
                    raw_cover.replace(cover_path)
                    cover_url = f"{base_url}/media/{cover_path.name}"
                except Exception as cexc:
                    log.warning("Drive cover download skipped for job %s: %s", job_id, cexc)
                    raw_cover.unlink(missing_ok=True)
                    cover_url = ""
            ig_id = user_up.upload_instagram_reels(f"{base_url}/media/{token}.mp4", ig_cap, cover_url=cover_url)
            cover_note = " (with Drive cover)" if cover_url else ""
            db.log_event("instagram.uploaded", f"{yt_title} -> Reel ID {ig_id}{cover_note}", user_id=uid)
            try:
                attached = ig_store.attach_next_reel_campaigns(uid, ig_id, caption=ig_cap)
                if attached:
                    db.log_event("instagram.next_reel_attached", f"Auto-attached {attached} next_reel campaign(s) to Reel {ig_id}", user_id=uid)
            except Exception as aexc:
                log.warning("next_reel attach error: %s", aexc)

        db.update_job(job_id, status="done", youtube_url=yt_url, instagram_id=ig_id, error="")
        if src_type == "drive" and src_ref:
            _auto_delete_drive_after_publish(uid, user_up, job_id, src_ref, yt_title)
        get_user_mailsetu(uid).notify_upload_success(job_id, yt_title, yt_url, ig_id, recipient=db.get_setting(uid, "notify_email_to", "") or owner_email)
    except Exception as exc:
        err_msg = str(exc)
        retries = int(job.get("retry_count") or 0) + 1
        max_r = int(job.get("max_retries") or user_max_retries(uid))
        db.log_event("job.error", f"{yt_title} (attempt {retries}/{max_r}): {err_msg}", level="ERROR", user_id=uid)
        if retries <= max_r:
            delay = min(900, 60 * (2 ** (retries - 1)))
            db.update_job(
                job_id, status="scheduled", retry_count=retries,
                scheduled_for=time.time() + delay, youtube_url=yt_url, instagram_id=ig_id,
                error=f"Retry {retries}/{max_r} in {delay}s: {err_msg}",
            )
        else:
            db.update_job(job_id, status="failed", retry_count=retries, youtube_url=yt_url, instagram_id=ig_id, error=err_msg)
            get_user_mailsetu(uid).notify_upload_failure(job_id, yt_title, err_msg, retries, max_r, recipient=db.get_setting(uid, "notify_email_to", "") or owner_email)
    finally:
        media_path.unlink(missing_ok=True)
        if cover_path is not None:
            cover_path.unlink(missing_ok=True)


def spawn_job(job_id: str):
    threading.Thread(target=execute_job, args=(job_id,), daemon=True).start()


def scan_drive_folder_for_user(uid: int) -> List[str]:
    user_up = get_user_uploaders(uid)
    folder_id = user_drive_folder(uid)
    if not folder_id or not user_up.drive_ready:
        return []
    files = user_up.list_drive_files(folder_id)
    by_stem = {}
    for f in files:
        by_stem.setdefault(Path(f["name"]).stem, {})[Path(f["name"]).suffix.lower()] = f

    auto_delete_on = user_auto_delete_drive(uid)
    done_refs = set()
    if auto_delete_on:
        done_refs = {
            j.get("source_ref")
            for j in db.list_jobs(user_id=uid, limit=500)
            if j.get("status") == "done" and j.get("source_type") == "drive" and j.get("source_ref")
        }

    queued = []
    swept = []
    for stem, group in by_stem.items():
        mp4 = group.get(".mp4")
        if not mp4:
            continue
        source_key = f"drive:{mp4['id']}"
        if db.is_source_processed(uid, source_key):
            if auto_delete_on and mp4["id"] in done_refs:
                for ext in (".mp4", ".json", ".jpg", ".jpeg", ".png", ".webp"):
                    fobj = group.get(ext)
                    if fobj:
                        try:
                            act = user_up.delete_drive_file(fobj["id"], allowed_folder_id=folder_id)
                            if act != "already_deleted":
                                swept.append(fobj["name"])
                        except Exception as exc:
                            log.warning("Drive sweep delete warning (%s): %s", fobj.get("name"), exc)
            continue
        meta = {}
        if ".json" in group:
            tmp_json = DATA_DIR / f"{mp4['id']}.json"
            try:
                user_up.download_from_drive(group[".json"]["id"], tmp_json)
                meta = json.loads(tmp_json.read_text(encoding="utf-8"))
            except Exception:
                pass
            finally:
                tmp_json.unlink(missing_ok=True)
        job_id = secrets.token_hex(8)
        yt_title = meta.get("yt_title") or stem.replace("_", " ").title()
        sched = float(meta.get("scheduled_for") or 0)
        if sched <= time.time() and user_auto_schedule(uid):
            gap_sec = user_schedule_gap_mins(uid) * 60
            sched = time.time() + (len(queued) * gap_sec) + 60
        needs_app = user_require_approval(uid)
        status = "pending_approval" if needs_app else ("scheduled" if sched > time.time() else "queued")
        enabled_plats = user_auto_platforms(uid, user_up)
        raw_plats = meta.get("platforms") or enabled_plats
        final_plats = [pl for pl in raw_plats if pl in enabled_plats] or enabled_plats
        cover_file = group.get(".jpg") or group.get(".jpeg") or group.get(".png") or group.get(".webp")
        if cover_file:
            gem_processor.process_drive_cover_if_needed(uid, user_up, cover_file, folder_id)
        db.create_job({
            "job_id": job_id, "user_id": uid, "source_key": source_key, "title": yt_title,
            "yt_description": meta.get("yt_description") or f"{yt_title} #shorts #gta6 #gaming",
            "ig_caption": meta.get("ig_caption") or f"{yt_title} #reels #gta6 #gaming",
            "tags": meta.get("tags") or ["gta6", "shorts", "gaming"],
            "platforms": final_plats,
            "privacy": meta.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
            "source_type": "drive", "source_ref": mp4["id"],
            "cover_ref": (cover_file or {}).get("id", ""),
            "status": status,
            "scheduled_for": sched, "max_retries": user_max_retries(uid),
        })
        if status == "queued":
            spawn_job(job_id)
        elif status == "pending_approval":
            owner = db.get_user_by_id(uid)
            if owner:
                get_global_mailsetu().send_approval_request(
                    owner["email"], owner["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
                )
        queued.append(job_id)
    if swept:
        db.log_event("drive.auto_deleted", f"Auto-cleaned {len(swept)} already-uploaded Drive file(s): {', '.join(swept[:6])}", user_id=uid)
    if queued:
        db.log_event("drive.synced", f"Queued {len(queued)} clip(s) from Drive folder {folder_id}", user_id=uid)
    return queued


_last_poll_by_user: Dict[int, float] = {}
_last_storage_cleanup_ts: float = 0.0


def _background_scheduler():
    while True:
        try:
            for j in db.due_scheduled_jobs():
                db.update_job(j["job_id"], status="queued")
                spawn_job(j["job_id"])
            now = time.time()
            global _last_storage_cleanup_ts
            if now - _last_storage_cleanup_ts >= 1800:
                _last_storage_cleanup_ts = now
                storage_cleaner.run_maintenance()
            for u in db.list_users_admin():
                if not (u["is_active"] and u["is_verified"]):
                    continue
                uid = int(u["id"])
                try:
                    maybe_run_scheduled_fetch(uid, db, get_user_uploaders, DATA_DIR)
                except Exception as fexc:
                    log.warning("Auto-fetch scheduler error (uid=%s): %s", uid, fexc)
                if not user_auto_poll(uid):
                    continue
                interval = user_poll_sec(uid)
                if now - _last_poll_by_user.get(uid, 0.0) >= interval:
                    _last_poll_by_user[uid] = now
                    try:
                        scan_drive_folder_for_user(uid)
                    except Exception as exc:
                        log.warning("Auto-poll Drive error (uid=%s): %s", uid, exc)
        except Exception as exc:
            log.warning("Scheduler tick error: %s", exc)
        time.sleep(20)


# ======================== AUTH ROUTES ========================
@app.route("/api/check-username", methods=["GET"])
def api_check_username():
    raw = (request.args.get("u") or "").strip().lower().lstrip("@")
    if not re.match(r"^[a-z0-9_]{3,24}$", raw):
        return jsonify({"available": False, "message": "Username must be 3–24 chars (letters, numbers, underscore)."})
    avail = db.is_username_available(raw)
    return jsonify({
        "available": avail,
        "username": raw,
        "message": f"@{raw} is available!" if avail else f"@{raw} is already taken. Try another.",
    })


@app.route("/api/check-email", methods=["GET"])
def api_check_email():
    raw = (request.args.get("email") or "").strip().lower()
    if "@" not in raw or "." not in raw.split("@")[-1]:
        return jsonify({"available": False, "message": "Enter a valid email address."})
    avail = db.get_user_by_email(raw) is None
    return jsonify({
        "available": avail,
        "message": "Email is available!" if avail else "This email is already registered. Please sign in.",
    })


@app.route("/register", methods=["GET", "POST"])
def register_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login_page"))


@app.route("/verify-email", methods=["GET", "POST"])
def verify_email_page():
    if not g.user:
        return redirect(url_for("login_page"))
    if g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        code = (request.form.get("code") or "").strip()
        if db.verify_otp(g.user["id"], "email_verify", code):
            db.mark_user_verified(g.user["id"])
            db.log_event("auth.verified", f"Email verified for {g.user['email']}", user_id=g.user["id"])
            flash("Email verified! Welcome to your ViralOS Studio workspace.", "success")
            return redirect(url_for("dashboard"))
        error = "Invalid or expired 6-digit verification code."
    return render_template("auth/verify_email.html", user=g.user, error=error)


@app.route("/resend-verification", methods=["POST"])
def resend_verification():
    if not g.user:
        return redirect(url_for("login_page"))
    code = db.create_otp(g.user["id"], "email_verify", g.user["email"], ttl_seconds=900)
    get_global_mailsetu().send_email_verification(g.user["email"], g.user["name"], code)
    log.info("[EMAIL_VERIFY_RESEND] user=%s code=%s", g.user["email"], code)
    flash("A fresh 6-digit verification code has been sent to your email.", "success")
    return redirect(url_for("verify_email_page"))


def _safe_callback_url(url: Optional[str]) -> str:
    if not url:
        return url_for("dashboard")
    url = str(url).strip()
    if url.startswith("/") and not url.startswith("//"):
        return url
    return url_for("dashboard")


@app.route("/login", methods=["GET"])
def login_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    cb = _safe_callback_url(request.args.get("next") or request.args.get("callbackUrl"))
    return render_template("auth/login.html", error=None, callback_url=cb)


@app.route("/verify-request", methods=["GET"])
def verify_request_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    return render_template(
        "auth/verify_request.html",
        pending_email=session.get("magic_pending_email") or "",
        callback_url=_safe_callback_url(session.get("magic_callback_url")),
    )


@app.route("/auth/verify", methods=["GET"])
@app.route("/auth/magic/verify", methods=["GET"])
def auth_magic_verify():
    token = (request.args.get("token") or "").strip()
    return render_template("auth/verify.html", token=token)


_MAGIC_CHALLENGES: Dict[str, Dict[str, Any]] = {}
_MAGIC_TOKEN_INDEX: Dict[str, str] = {}
_MAGIC_DEVICE_COOKIE = "viralos_login_device"
_MAGIC_TTL_SECONDS = 600  # 10 minutes (GramSetu-aligned)
_MAGIC_MAX_OTP_ATTEMPTS = 5


def _prune_magic_challenges():
    now = time.time()
    expired = [cid for cid, ch in list(_MAGIC_CHALLENGES.items()) if ch["expires_at"] < now]
    for cid in expired:
        ch = _MAGIC_CHALLENGES.pop(cid, None)
        if ch:
            _MAGIC_TOKEN_INDEX.pop(ch.get("token_hash", ""), None)


def _complete_magic_login(email: str):
    """Sign in or auto-create/verify a user account on magic-link or OTP completion (GramSetu-aligned)."""
    u = db.get_user_by_email(email)
    if not u:
        base_name = email.split("@")[0]
        clean_uname = "".join(ch for ch in base_name.lower() if ch.isalnum() or ch == "_")[:18] or "creator"
        uname = clean_uname
        suffix = 1
        while db.get_user_by_username(uname):
            uname = f"{clean_uname[:16]}_{suffix}"
            suffix += 1
        uid = db.create_user(
            name=base_name.replace(".", " ").replace("_", " ").title()[:40] or "Creator",
            email=email,
            password=secrets.token_urlsafe(24),
            is_verified=True,
            username=uname,
        )
        u = db.get_user_by_id(uid)
    if not u["is_active"]:
        return None, "This account has been suspended by an administrator."
    if float(u.get("blocked_until") or 0) > time.time():
        return None, "This account is temporarily blocked."
    if not u["is_verified"]:
        db.mark_user_verified(u["id"])
    session["user_id"] = u["id"]
    session.pop("admin_otp_verified_at", None)
    session.pop("magic_pending_email", None)
    session.pop("magic_callback_url", None)
    db.log_event("auth.magic_login", f"User signed in via Magic Link/OTP ({u['email']})", user_id=u["id"])
    return u, None


@app.route("/api/auth/magic/start", methods=["POST"])
def api_auth_magic_start():
    _prune_magic_challenges()
    d = request.get_json(silent=True) or {}
    email = (d.get("email") or "").strip().lower()
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        return jsonify({"success": False, "error": "Please enter a valid email address."}), 400
    u = db.get_user_by_email(email)
    if u and not u["is_active"]:
        return jsonify({"success": False, "error": "This account has been suspended."}), 403
    if u and float(u.get("blocked_until") or 0) > time.time():
        return jsonify({"success": False, "error": "This account is temporarily blocked."}), 403

    callback_url = _safe_callback_url(d.get("callbackUrl") or d.get("next"))
    raw_token = secrets.token_hex(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    device_nonce = secrets.token_hex(32)
    device_hash = hashlib.sha256(device_nonce.encode("utf-8")).hexdigest()
    otp_code = f"{secrets.randbelow(900000) + 100000}"
    challenge_id = secrets.token_urlsafe(16)
    now = time.time()

    _MAGIC_CHALLENGES[challenge_id] = {
        "email": email,
        "token_hash": token_hash,
        "device_hash": device_hash,
        "otp_code": otp_code,
        "callback_url": callback_url,
        "attempts": 0,
        "created_at": now,
        "expires_at": now + _MAGIC_TTL_SECONDS,
    }
    _MAGIC_TOKEN_INDEX[token_hash] = challenge_id

    base_url = request.url_root.rstrip("/")
    magic_url = f"{base_url}{url_for('auth_magic_verify')}?token={raw_token}"
    display_name = u["name"] if u else email.split("@")[0].replace(".", " ").title()
    res = get_global_mailsetu().send_magic_login_link(email, display_name, magic_url)
    log.info("[MAGIC_LOGIN] email=%s url=%s", email, magic_url)
    if isinstance(res, dict) and res.get("error"):
        _MAGIC_CHALLENGES.pop(challenge_id, None)
        _MAGIC_TOKEN_INDEX.pop(token_hash, None)
        return jsonify({"success": False, "error": f"Could not send sign-in email: {res['error']}"}), 502

    session["magic_pending_email"] = email
    session["magic_callback_url"] = callback_url

    resp = jsonify({
        "success": True,
        "redirect": url_for("verify_request_page"),
    })
    resp.set_cookie(
        _MAGIC_DEVICE_COOKIE,
        device_nonce,
        max_age=_MAGIC_TTL_SECONDS,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
        path="/",
    )
    return resp


@app.route("/api/auth/magic/consume", methods=["POST"])
def api_auth_magic_consume():
    import hmac as _hmac
    _prune_magic_challenges()
    d = request.get_json(silent=True) or {}
    raw_token = (d.get("token") or "").strip()
    if len(raw_token) < 16:
        return jsonify({"success": False, "error": "Invalid or missing link token."}), 400

    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    cid = _MAGIC_TOKEN_INDEX.get(token_hash)
    ch = _MAGIC_CHALLENGES.get(cid) if cid else None
    if not ch or ch["expires_at"] <= time.time():
        return jsonify({"success": False, "error": "This sign-in link has expired or was already used."}), 400

    device_cookie = (request.cookies.get(_MAGIC_DEVICE_COOKIE) or "").strip()
    cookie_hash = hashlib.sha256(device_cookie.encode("utf-8")).hexdigest() if device_cookie else ""
    same_browser = bool(cookie_hash) and _hmac.compare_digest(cookie_hash, ch["device_hash"])

    if same_browser:
        claimed = _MAGIC_CHALLENGES.pop(cid, None)
        _MAGIC_TOKEN_INDEX.pop(token_hash, None)
        if not claimed:
            return jsonify({"success": False, "error": "This sign-in link was already used."}), 400
        u, err = _complete_magic_login(claimed["email"])
        if err:
            return jsonify({"success": False, "error": err}), 403
        redirect_to = _safe_callback_url(claimed.get("callback_url"))
        resp = jsonify({
            "success": True,
            "mode": "signed_in",
            "redirectTo": redirect_to,
            "redirect": redirect_to,
        })
        resp.delete_cookie(_MAGIC_DEVICE_COOKIE, path="/")
        return resp

    # Different browser or device: do NOT sign in here; return the 6-digit OTP
    # so the user can enter it on the original browser's /verify-request page.
    return jsonify({
        "success": True,
        "mode": "otp",
        "otpCode": ch["otp_code"],
        "email": ch["email"],
    })


@app.route("/api/auth/magic/verify-otp", methods=["POST"])
def api_auth_magic_verify_otp():
    import hmac as _hmac
    _prune_magic_challenges()
    d = request.get_json(silent=True) or {}
    raw_code = str(d.get("code") or "").strip()
    digits = "".join(ch for ch in raw_code if ch.isdigit())
    if len(digits) != 6:
        return jsonify({"success": False, "error": "Enter the 6-digit verification code."}), 400

    device_cookie = (request.cookies.get(_MAGIC_DEVICE_COOKIE) or "").strip()
    if not device_cookie:
        return jsonify({"success": False, "error": "Your sign-in session expired. Please request a new link."}), 400

    cookie_hash = hashlib.sha256(device_cookie.encode("utf-8")).hexdigest()
    now = time.time()
    matching = [
        (cid, ch)
        for cid, ch in _MAGIC_CHALLENGES.items()
        if ch["expires_at"] > now and _hmac.compare_digest(cookie_hash, ch["device_hash"])
    ]
    if not matching:
        return jsonify({"success": False, "error": "Your sign-in link has expired. Please request a new one."}), 400

    matching.sort(key=lambda pair: pair[1].get("created_at", 0), reverse=True)
    cid, ch = matching[0]

    if ch["attempts"] >= _MAGIC_MAX_OTP_ATTEMPTS:
        _MAGIC_CHALLENGES.pop(cid, None)
        _MAGIC_TOKEN_INDEX.pop(ch.get("token_hash", ""), None)
        return jsonify({"success": False, "error": "Too many incorrect attempts. Please request a new sign-in link."}), 429

    if not _hmac.compare_digest(digits, ch["otp_code"]):
        ch["attempts"] += 1
        return jsonify({"success": False, "error": "Invalid verification code. Please try again."}), 400

    claimed = _MAGIC_CHALLENGES.pop(cid, None)
    _MAGIC_TOKEN_INDEX.pop(ch.get("token_hash", ""), None)
    if not claimed:
        return jsonify({"success": False, "error": "This sign-in code was already used."}), 400

    u, err = _complete_magic_login(claimed["email"])
    if err:
        return jsonify({"success": False, "error": err}), 403

    redirect_to = _safe_callback_url(claimed.get("callback_url"))
    resp = jsonify({
        "success": True,
        "redirectTo": redirect_to,
        "redirect": redirect_to,
    })
    resp.delete_cookie(_MAGIC_DEVICE_COOKIE, path="/")
    return resp


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


# ======================== PUBLIC HOME PAGE ========================
@app.route("/")
def home_page():
    return render_template("home.html", user=g.user)


# ======================== USER DASHBOARD ========================
@app.route("/dashboard")
@require_login
def dashboard():
    uid = g.user["id"]
    user_up = get_user_uploaders(uid)
    status = {
        "youtube": user_up.youtube_ready,
        "instagram": user_up.instagram_ready,
        "drive": bool(user_drive_folder(uid) and user_up.drive_ready),
        "mailsetu": get_user_mailsetu(uid).configured,
        "auto_poll": user_auto_poll(uid),
        "auto_delete_drive": user_auto_delete_drive(uid),
        "attach_drive_cover": user_attach_drive_cover(uid),
        "poll_mins": max(1, user_poll_sec(uid) // 60),
        "drive_folder_id": user_drive_folder(uid),
        "max_retries": user_max_retries(uid),
        "daily_goal": user_daily_goal(uid),
        "default_privacy": db.get_setting(uid, "default_privacy", "public"),
        "public_base_url": user_public_base_url(uid),
    }
    return render_template("studio/dashboard.html", user=g.user, status=status)


# ======================== DEDICATED INTEGRATIONS & DUAL GOOGLE OAUTH (YT + DRIVE) ========================
@app.route("/connections")
@require_login
def connections_page():
    uid = g.user["id"]
    user_up = get_user_uploaders(uid)
    user_ms = get_user_mailsetu(uid)
    base_url = user_public_base_url(uid)
    status = {
        "youtube": user_up.youtube_ready,
        "drive": user_up.drive_ready,
        "instagram": user_up.instagram_ready,
        "mailsetu": user_ms.configured,
        "yt_email": db.get_setting(uid, "yt_connected_email", ""),
        "drive_email": db.get_setting(uid, "drive_connected_email", ""),
        "yt_redirect_uri": f"{base_url}/oauth/google/callback/youtube",
        "drive_redirect_uri": f"{base_url}/oauth/google/callback/drive",
        "ig_redirect_uri": f"{base_url}/api/instagram/callback",
        "ig_webhook_url": f"{base_url}/api/webhook",
    }
    return render_template("studio/connections.html", user=g.user, status=status)


@app.route("/settings")
@require_login
def settings_page():
    return render_template("studio/settings.html", user=g.user)


@app.route("/oauth/google/start/<service>")
@require_login
def google_oauth_start(service: str):
    if service not in ("youtube", "drive"):
        abort(404)
    uid = g.user["id"]
    up = get_user_uploaders(uid)
    client_id = up.yt_client_id if service == "youtube" else up.drive_client_id
    client_secret = up.yt_client_secret if service == "youtube" else up.drive_client_secret
    if not (client_id and client_secret):
        flash(f"Enter and save your Google OAuth Client ID & Secret for {service.title()} first.", "error")
        return redirect(url_for("connections_page"))
    state = secrets.token_urlsafe(24)
    session[f"google_oauth_state_{service}"] = state
    redirect_uri = f"{user_public_base_url(uid)}/oauth/google/callback/{service}"
    scope = (
        "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/userinfo.email"
        if service == "youtube"
        else "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/userinfo.email"
    )
    params = urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "select_account consent",
        "include_granted_scopes": "true",
        "state": state,
    })
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@app.route("/oauth/google/callback/<service>")
@require_login
def google_oauth_callback(service: str):
    if service not in ("youtube", "drive"):
        abort(404)
    uid = g.user["id"]
    if request.args.get("error"):
        flash(f"Google {service.title()} sign-in cancelled or failed: {request.args.get('error')}", "error")
        return redirect(url_for("connections_page"))
    expected = session.pop(f"google_oauth_state_{service}", None)
    if not expected or request.args.get("state") != expected:
        flash(f"Invalid OAuth state for {service.title()}. Please try connecting again.", "error")
        return redirect(url_for("connections_page"))
    code = (request.args.get("code") or "").strip()
    up = get_user_uploaders(uid)
    client_id = up.yt_client_id if service == "youtube" else up.drive_client_id
    client_secret = up.yt_client_secret if service == "youtube" else up.drive_client_secret
    redirect_uri = f"{user_public_base_url(uid)}/oauth/google/callback/{service}"
    try:
        tok_r = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=25,
        )
        tok_data = tok_r.json()
        if not tok_r.ok or tok_data.get("error"):
            err = tok_data.get("error_description") or tok_data.get("error") or tok_r.text[:180]
            flash(f"Google {service.title()} token exchange failed: {err}", "error")
            return redirect(url_for("connections_page"))
        refresh_token = tok_data.get("refresh_token") or ""
        if refresh_token:
            db.set_setting(uid, "yt_refresh_token" if service == "youtube" else "drive_refresh_token", refresh_token)
        access_token = tok_data.get("access_token") or ""
        connected_email = ""
        if access_token:
            ui_r = requests.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=15,
            )
            if ui_r.ok:
                connected_email = ui_r.json().get("email", "")
                if connected_email:
                    db.set_setting(uid, "yt_connected_email" if service == "youtube" else "drive_connected_email", connected_email)
        db.log_event(f"oauth.{service}_connected", f"Connected {service.title()} Google account {connected_email or 'OK'}", user_id=uid)
        flash(f"{service.title()} account connected via {connected_email or 'Google OAuth'}!", "success")
    except Exception as exc:
        flash(f"Google {service.title()} OAuth error: {exc}", "error")
    return redirect(url_for("connections_page"))


# ======================== ADMIN OTP + ADMIN PANEL (NON-PUBLIC!) ========================
def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if len(local) <= 3:
        return f"{local[0]}***@{domain}"
    return f"{local[:3]}***{local[-1]}@{domain}"


@app.route("/admin/otp", methods=["GET", "POST"])
@require_admin_role
def admin_otp_page():
    error = None
    if request.method == "GET":
        # Automatically dispatch fresh Admin OTP to DEFAULT_ADMIN_EMAIL on arrival!
        code = db.create_otp(g.user["id"], "admin_otp", DEFAULT_ADMIN_EMAIL, ttl_seconds=ADMIN_OTP_TTL_SEC)
        get_global_mailsetu().send_admin_otp(DEFAULT_ADMIN_EMAIL, g.user["name"], code)
        log.info("[ADMIN_OTP] target=%s code=%s", DEFAULT_ADMIN_EMAIL, code)
        db.log_event("admin.otp_sent", f"Admin OTP sent to default admin email ({_mask_email(DEFAULT_ADMIN_EMAIL)})", user_id=g.user["id"])
    else:
        code = (request.form.get("otp") or "").strip()
        if db.verify_otp(g.user["id"], "admin_otp", code):
            session["admin_otp_verified_at"] = time.time()
            db.log_event("admin.unlocked", f"Admin panel unlocked by {g.user['email']}", user_id=g.user["id"])
            return redirect(url_for("admin_dashboard"))
        error = "Invalid or expired Admin OTP. Please check your default admin email."
    return render_template("admin/otp.html", user=g.user, masked_admin_email=_mask_email(DEFAULT_ADMIN_EMAIL), error=error)


@app.route("/admin")
@require_admin_otp
def admin_dashboard():
    global_stats = db.stats(user_id=None)
    now_ts = time.time()
    users = db.list_users_admin()
    for _u in users:
        bu = float(_u.get("blocked_until") or 0)
        _u["blocked_until_str"] = datetime.fromtimestamp(bu).strftime("%d %b, %I:%M %p") if bu > now_ts else ""
    global_jobs = db.list_jobs(user_id=None, limit=25)
    global_logs = db.recent_logs(user_id=None, limit=40)
    ms = get_global_mailsetu()
    ms_cfg = {
        "configured": ms.configured,
        "base_url": ms.base_url,
        "smtp_id": ms.smtp_id,
        "sender": ms.sender,
        "default_to": ms.default_to,
        "has_key": bool(ms.api_key),
        "public_base_url": get_global_base_url(),
    }
    return render_template(
        "admin/dashboard.html",
        user=g.user,
        stats=global_stats,
        users=users,
        jobs=global_jobs,
        logs=global_logs,
        default_admin_email=DEFAULT_ADMIN_EMAIL,
        ms_cfg=ms_cfg,
        now_ts=now_ts,
    )


@app.route("/admin/api/mailsetu", methods=["POST"])
@require_admin_otp
def admin_save_mailsetu():
    aid = default_admin["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("mailsetu_base_url", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "notify_email_to", "public_base_url"):
            db.set_setting(aid, k, "")
        db.log_event("admin.mailsetu_reset", "Reset global MailSetu settings to .env", user_id=g.user["id"])
        return jsonify({"status": "cleared"})
    for k in ("mailsetu_base_url", "mailsetu_smtp_id", "mailsetu_from", "notify_email_to", "public_base_url"):
        if k in d:
            db.set_setting(aid, k, (d.get(k) or "").strip())
    if (d.get("mailsetu_api_key") or "").strip():
        db.set_setting(aid, "mailsetu_api_key", d["mailsetu_api_key"].strip())
    db.log_event("admin.mailsetu_updated", f"Updated global MailSetu settings by {g.user['email']}", user_id=g.user["id"])
    return jsonify({"status": "saved", "configured": get_global_mailsetu().configured})


@app.route("/admin/api/mailsetu/test", methods=["POST"])
@require_admin_otp
def admin_test_mailsetu():
    ms = get_global_mailsetu()
    target = ms.default_to or g.user["email"]
    res = ms.send_template_email(
        template_type="welcome",
        recipients=[target],
        recipient_name=g.user["name"],
        brand_name="ViralOS Studio",
        subject="MailSetu Admin Test — ViralOS Studio",
        message=f"Hi {g.user['name']}, your global ViralOS Studio MailSetu configuration is working and ready to deliver full-page Welcome and Link emails.",
    )
    if res is None:
        return jsonify({"error": "Enter MailSetu API Key and Sender Email (From) first."}), 400
    if isinstance(res, dict) and res.get("error"):
        db.log_event("admin.mailsetu_error", res["error"], level="ERROR", user_id=g.user["id"])
        return jsonify({"error": res["error"]}), 502
    db.log_event("admin.mailsetu_test", f"Admin test email sent to {target}", user_id=g.user["id"])
    return jsonify({"status": "sent", "mailsetu_response": res})


@app.route("/admin/api/email/preview", methods=["POST"])
@require_admin_otp
def admin_preview_email_template():
    from ViralOS.server.services.mailsetu import render_template_email
    d = request.get_json(silent=True) or {}
    tpl = (d.get("template_type") or "welcome").strip().lower()
    subject, text_body, html_body = render_template_email(
        template_type=tpl,
        recipient_name=(d.get("recipient_name") or "Creator").strip(),
        brand_name=(d.get("brand_name") or "ViralOS Studio").strip(),
        subject=(d.get("subject") or "").strip(),
        message=(d.get("message") or "").strip(),
        material_url=(d.get("material_url") or "").strip(),
        material_label=(d.get("material_label") or "").strip(),
        cta_label=(d.get("cta_label") or "Collect Material").strip(),
    )
    return jsonify({"ok": True, "template_type": tpl, "subject": subject, "text": text_body, "html": html_body})


@app.route("/admin/api/email/send", methods=["POST"])
@require_admin_otp
def admin_send_template_email():
    d = request.get_json(silent=True) or {}
    tpl = (d.get("template_type") or "welcome").strip().lower()
    if tpl not in ("welcome", "link_mail"):
        return jsonify({"error": "Template must be 'welcome' or 'link_mail'."}), 400

    material_url = (d.get("material_url") or "").strip()
    if material_url and not material_url.startswith(("http://", "https://")):
        return jsonify({"error": "Material link must start with https:// or http://"}), 400
    if tpl == "link_mail" and not material_url:
        return jsonify({"error": "Add a Material / Resource link URL for the Link Mail template."}), 400

    audience = (d.get("audience") or "custom").strip().lower()
    raw_to = (d.get("recipients") or "").strip()
    targets = []
    seen = set()

    if audience == "all_users":
        for u in db.list_all_users():
            em = (u.get("email") or "").strip().lower()
            if em and "@" in em and em not in seen and u.get("is_active", 1):
                seen.add(em)
                targets.append((em, u.get("name") or "Creator"))
    elif audience == "all_leads":
        for l in ig_store.list_leads(user_id=g.user["id"], limit=5000):
            em = (l.get("email") or "").strip().lower()
            if em and "@" in em and em not in seen:
                seen.add(em)
                targets.append((em, l.get("recipient_username") or "there"))
    else:
        default_name = (d.get("recipient_name") or "").strip() or "there"
        for part in raw_to.replace(";", ",").replace("\n", ",").split(","):
            em = part.strip().lower()
            if em and "@" in em and em not in seen:
                seen.add(em)
                targets.append((em, default_name))

    if not targets:
        return jsonify({"error": "No valid recipient email addresses found."}), 400

    ms = get_global_mailsetu()
    if not ms.configured:
        return jsonify({"error": "Configure MailSetu API Key and Sender Email (From) first."}), 400

    brand_name = (d.get("brand_name") or "ViralOS Studio").strip()
    subject = (d.get("subject") or "").strip()
    message = (d.get("message") or "").strip()
    material_label = (d.get("material_label") or "").strip()
    cta_label = (d.get("cta_label") or "Collect Material").strip()

    sent_count = 0
    errors = []
    for em, rname in targets:
        res = ms.send_template_email(
            template_type=tpl,
            recipients=[em],
            recipient_name=rname,
            brand_name=brand_name,
            subject=subject,
            message=message,
            material_url=material_url,
            material_label=material_label,
            cta_label=cta_label,
        )
        if res is None:
            errors.append(f"{em}: MailSetu not configured")
        elif isinstance(res, dict) and res.get("error"):
            errors.append(f"{em}: {res['error']}")
        else:
            sent_count += 1

    db.log_event(
        "admin.email_sent",
        f"Sent '{tpl}' email to {sent_count}/{len(targets)} recipient(s) (link={'yes' if material_url else 'no'})",
        user_id=g.user["id"],
    )
    return jsonify({
        "ok": sent_count > 0,
        "template_type": tpl,
        "sent_count": sent_count,
        "failed_count": len(errors),
        "errors": errors[:10],
    })


@app.route("/admin/api/users/<int:target_id>/block", methods=["POST"])
@require_admin_otp
def admin_block_user(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target:
        return jsonify({"error": "User not found"}), 404
    if target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot block default super admin."}), 400
    d = request.get_json(silent=True) or {}
    if d.get("unblock"):
        db.set_user_block(target_id, blocked_until=0.0, reason="", permanent=False)
        db.log_event("admin.user_unblocked", f"Unblocked {target['email']}", user_id=g.user["id"])
        return jsonify({"status": "unblocked"})
    reason = (d.get("reason") or "").strip()
    if d.get("permanent"):
        db.set_user_block(target_id, blocked_until=0.0, reason=reason, permanent=True)
        db.log_event("admin.user_suspended", f"Permanently suspended {target['email']} ({reason})", user_id=g.user["id"])
        return jsonify({"status": "suspended"})
    until_iso = (d.get("until_iso") or "").strip()
    mins = int(d.get("duration_minutes") or 0)
    if until_iso:
        until_ts = datetime.fromisoformat(until_iso.replace("Z", "+00:00")).timestamp()
    elif mins > 0:
        until_ts = time.time() + (mins * 60)
    else:
        return jsonify({"error": "Provide duration_minutes, until_iso, or permanent=true."}), 400
    db.set_user_block(target_id, blocked_until=until_ts, reason=reason, permanent=False)
    db.log_event("admin.user_time_blocked", f"Blocked {target['email']} until {datetime.fromtimestamp(until_ts).isoformat()} ({reason})", user_id=g.user["id"])
    return jsonify({"status": "blocked", "blocked_until": until_ts})


@app.route("/admin/api/users/<int:target_id>/reset-password", methods=["POST"])
@require_admin_otp
def admin_reset_user_pw(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target or target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot reset default super admin password here."}), 400
    d = request.get_json(silent=True) or {}
    pw = (d.get("password") or "").strip()
    if len(pw) < 6:
        return jsonify({"error": "Password must be at least 6 characters."}), 400
    db.reset_user_password(target_id, pw)
    db.log_event("admin.password_reset", f"Reset password for {target['email']}", user_id=g.user["id"])
    return jsonify({"status": "updated"})


@app.route("/admin/api/users/<int:target_id>/toggle-role", methods=["POST"])
@require_admin_otp
def admin_toggle_role(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target:
        return jsonify({"error": "User not found"}), 404
    if target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot demote default super admin."}), 400
    new_role = "user" if target["role"] == "admin" else "admin"
    db.update_user_admin(target_id, role=new_role)
    db.log_event("admin.role_change", f"{target['email']} -> {new_role}", user_id=g.user["id"])
    return jsonify({"status": "ok", "role": new_role})


@app.route("/admin/api/users/<int:target_id>/toggle-active", methods=["POST"])
@require_admin_otp
def admin_toggle_active(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target:
        return jsonify({"error": "User not found"}), 404
    if target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot suspend default super admin."}), 400
    new_state = 0 if target["is_active"] else 1
    db.update_user_admin(target_id, is_active=new_state)
    db.log_event("admin.status_change", f"{target['email']} active={new_state}", user_id=g.user["id"])
    return jsonify({"status": "ok", "is_active": new_state})


@app.route("/admin/api/users/<int:target_id>/verify", methods=["POST"])
@require_admin_otp
def admin_verify_user(target_id: int):
    db.update_user_admin(target_id, is_verified=1)
    db.log_event("admin.manual_verify", f"Manually verified user #{target_id}", user_id=g.user["id"])
    return jsonify({"status": "ok"})


@app.route("/admin/api/users/<int:target_id>", methods=["DELETE"])
@require_admin_otp
def admin_delete_user(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target or target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot delete default admin."}), 400
    db.delete_user_admin(target_id)
    db.log_event("admin.user_deleted", f"Deleted user {target['email']}", user_id=g.user["id"])
    return jsonify({"status": "deleted"})


# ======================== PUBLIC HEALTH & MEDIA ========================
@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "ViralOS Studio v3 (Multi-User + Admin OTP)",
        "youtube_configured": uploaders.youtube_ready,
        "instagram_configured": uploaders.instagram_ready,
        "mailsetu_configured": mailsetu.configured,
    })


@app.route("/media/<path:filename>")
def serve_temp_media(filename: str):
    safe = Path(filename).name
    if not (MEDIA_DIR / safe).exists():
        return jsonify({"error": "Media expired or not found."}), 404
    ext = Path(safe).suffix.lower()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/png" if ext == ".png" else "video/mp4")
    return send_from_directory(MEDIA_DIR, safe, mimetype=mime)


@app.route("/s/<job_id>")
def public_share_clip(job_id: str):
    job = db.get_job(job_id)
    if not job or job.get("status") != "done":
        abort(404)
    owner = db.get_user_by_id(int(job["user_id"]))
    creator_name = owner["name"] if owner else "ViralOS Creator"
    share_url = f"{get_global_base_url()}/s/{job_id}"
    return render_template("studio/share_clip.html", job=job, creator_name=creator_name, share_url=share_url)


@app.route("/thumbs/<path:filename>")
def serve_thumb(filename: str):
    safe = Path(filename).name
    if not (THUMB_DIR / safe).exists():
        return jsonify({"error": "Thumbnail not found."}), 404
    return send_from_directory(THUMB_DIR, safe, mimetype="image/jpeg")


# ======================== PER-USER ISOLATED API ROUTES ========================
@app.route("/api/stats", methods=["GET"])
@require_api_user
def api_stats():
    uid = g.api_user["id"]
    st = db.stats(user_id=uid)
    st["daily_goal"] = user_daily_goal(uid)
    return jsonify(st)


@app.route("/api/jobs", methods=["GET"])
@require_api_user
def api_jobs():
    st = request.args.get("status", "all")
    return jsonify({"jobs": db.list_jobs(user_id=g.api_user["id"], status_filter=st, limit=50)})


@app.route("/api/jobs/<job_id>/retry", methods=["POST"])
@require_api_user
def api_retry_job(job_id: str):
    job = db.get_job(job_id, user_id=g.api_user["id"])
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", retry_count=0, error="", scheduled_for=0)
    db.log_event("job.manual_retry", f"Retrying job {job_id}", user_id=g.api_user["id"])
    spawn_job(job_id)
    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/api/jobs/<job_id>/run-now", methods=["POST"])
@require_api_user
def api_run_job_now(job_id: str):
    job = db.get_job(job_id, user_id=g.api_user["id"])
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", scheduled_for=0, error="")
    db.log_event("job.run_now", f"Manually triggered scheduled job {job_id}", user_id=g.api_user["id"])
    spawn_job(job_id)
    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/api/jobs/<job_id>/post-now", methods=["POST"])
@require_api_user
def api_post_job_now(job_id: str):
    """Immediately execute a job synchronously and return the live result or exact error."""
    uid = g.api_user["id"]
    job = db.get_job(job_id, user_id=uid)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", scheduled_for=0, retry_count=0, error="Starting immediate upload...")
    execute_job(job_id)
    updated = db.get_job(job_id, user_id=uid)
    if updated and updated["status"] == "done":
        return jsonify({
            "status": "done",
            "job_id": job_id,
            "youtube_url": updated.get("youtube_url") or "",
            "instagram_id": updated.get("instagram_id") or "",
        })
    return jsonify({
        "error": (updated or {}).get("error") or "Upload failed. Check your YouTube/Drive connection.",
        "status": (updated or {}).get("status") or "failed",
    }), 502


@app.route("/api/jobs/<job_id>/crosspost-ig", methods=["POST"])
@require_api_user
def api_crosspost_ig(job_id: str):
    """Cross-post an existing YouTube clip directly to Instagram Reels."""
    uid = g.api_user["id"]
    job = db.get_job(job_id, user_id=uid)
    if not job:
        return jsonify({"error": "Clip not found."}), 404
    up = get_user_uploaders(uid)
    if not up.instagram_ready:
        return jsonify({"error": "Connect your Instagram account in Integrations first."}), 400
    if job.get("instagram_id"):
        return jsonify({"status": "done", "instagram_id": job["instagram_id"], "note": "Already posted to Instagram."})
    plats = json.loads(job.get("platforms_json") or '["youtube"]')
    if "instagram" not in plats:
        plats.append("instagram")
    db.update_job(job_id, platforms_json=json.dumps(plats), status="queued", error="Cross-posting to Instagram Reels...")
    execute_job(job_id)
    updated = db.get_job(job_id, user_id=uid)
    if updated and updated.get("instagram_id"):
        return jsonify({"status": "done", "instagram_id": updated["instagram_id"]})
    return jsonify({"error": (updated or {}).get("error") or "Instagram cross-post failed."}), 502


@app.route("/api/jobs/<job_id>/approve", methods=["POST"])
@require_api_user
def api_approve_job(job_id: str):
    """Approve a pending clip with user-selected YouTube/Instagram checkboxes and post it."""
    uid = g.api_user["id"]
    job = db.get_job(job_id, user_id=uid)
    if not job:
        return jsonify({"error": "Clip not found."}), 404
    d = request.get_json(silent=True) or {}
    plats = [pl for pl in (d.get("platforms") or []) if pl in ("youtube", "instagram")]
    if not plats:
        return jsonify({"error": "Select at least YouTube or Instagram to approve."}), 400
    db.update_job(job_id, platforms_json=json.dumps(plats), status="queued", scheduled_for=0, retry_count=0, error="Approved! Starting upload...")
    db.log_event("job.approved", f"Approved {job_id} for {','.join(plats)}", user_id=uid)
    execute_job(job_id)
    updated = db.get_job(job_id, user_id=uid)
    if updated and updated["status"] == "done":
        return jsonify({"status": "done", "youtube_url": updated.get("youtube_url") or "", "instagram_id": updated.get("instagram_id") or ""})
    return jsonify({"error": (updated or {}).get("error") or "Upload failed after approval.", "status": (updated or {}).get("status") or "failed"}), 502


@app.route("/api/jobs/<job_id>/reschedule", methods=["POST"])
@require_api_user
def api_reschedule_job(job_id: str):
    uid = g.api_user["id"]
    job = db.get_job(job_id, user_id=uid)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    d = request.get_json(silent=True) or {}
    sched_iso = (d.get("scheduled_for_iso") or "").strip()
    if not sched_iso:
        return jsonify({"error": "Provide a valid schedule date & time."}), 400
    sched_ts = datetime.fromisoformat(sched_iso.replace("Z", "+00:00")).timestamp()
    if sched_ts <= time.time():
        db.update_job(job_id, status="queued", scheduled_for=0, error="")
        spawn_job(job_id)
        return jsonify({"status": "queued", "job_id": job_id})
    db.update_job(job_id, status="scheduled", scheduled_for=sched_ts, error="")
    db.log_event("job.rescheduled", f"Rescheduled {job_id} to {sched_iso}", user_id=uid)
    return jsonify({"status": "scheduled", "job_id": job_id, "scheduled_for": sched_ts})


@app.route("/api/jobs/retry-failed", methods=["POST"])
@require_api_user
def api_retry_all_failed():
    uid = g.api_user["id"]
    failed = db.list_jobs(user_id=uid, status_filter="failed", limit=50)
    count = 0
    for j in failed:
        db.update_job(j["job_id"], status="queued", retry_count=0, error="", scheduled_for=0)
        spawn_job(j["job_id"])
        count += 1
    if count:
        db.log_event("job.retry_all", f"Requeued {count} failed job(s)", user_id=uid)
    return jsonify({"status": "ok", "requeued": count})


@app.route("/api/drive/files", methods=["GET"])
@require_api_user
def api_list_drive_files():
    uid = g.api_user["id"]
    folder_id = user_drive_folder(uid)
    user_up = get_user_uploaders(uid)
    if not folder_id:
        return jsonify({"error": "Set your Google Drive Folder ID in Integrations first."}), 400
    if not user_up.drive_ready:
        return jsonify({"error": "Connect your Google Drive account in Integrations first."}), 400
    try:
        raw = user_up.list_drive_files(folder_id)
        by_stem = {}
        for f in raw:
            by_stem.setdefault(Path(f["name"]).stem, {})[Path(f["name"]).suffix.lower()] = f
        items = []
        for stem, grp in by_stem.items():
            mp4 = grp.get(".mp4")
            if not mp4:
                continue
            items.append({
                "id": mp4["id"],
                "name": mp4["name"],
                "title_guess": stem.replace("_", " ").title(),
                "json_id": grp[".json"]["id"] if ".json" in grp else "",
                "already_uploaded": db.is_source_processed(uid, f"drive:{mp4['id']}"),
            })
        items.sort(key=lambda x: (x["already_uploaded"], x["name"]))
        return jsonify({"files": items})
    except Exception as exc:
        return jsonify({"error": f"Could not list Drive files: {exc}"}), 502


@app.route("/api/drive/files/<file_id>", methods=["DELETE"])
@require_api_user
def api_delete_drive_file(file_id: str):
    uid = g.api_user["id"]
    folder_id = user_drive_folder(uid)
    user_up = get_user_uploaders(uid)
    if not folder_id or not user_up.drive_ready:
        return jsonify({"error": "Configure your Google Drive folder and account in Integrations first."}), 400
    try:
        user_up.delete_drive_file(file_id, allowed_folder_id=folder_id)
        db.log_event("drive.deleted", f"Permanently deleted Drive file {file_id} from folder {folder_id} via API", user_id=uid)
        return jsonify({"ok": True, "deleted_id": file_id, "folder_id": folder_id})
    except PermissionError as pexc:
        return jsonify({"error": str(pexc)}), 403
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/drive/cleanup-done", methods=["POST"])
@require_api_user
def api_cleanup_done_drive_files():
    uid = g.api_user["id"]
    folder_id = user_drive_folder(uid)
    user_up = get_user_uploaders(uid)
    if not folder_id or not user_up.drive_ready:
        return jsonify({"error": "Google Drive folder or credentials not configured."}), 400
    try:
        done_refs = {
            j.get("source_ref")
            for j in db.list_jobs(user_id=uid, limit=500)
            if j.get("status") == "done" and j.get("source_type") == "drive" and j.get("source_ref")
        }
        raw = user_up.list_drive_files(folder_id)
        by_stem = {}
        for f in raw:
            by_stem.setdefault(Path(f["name"]).stem, []).append(f)
        deleted, errors = [], []
        for stem, grp in by_stem.items():
            mp4 = next((f for f in grp if f["name"].lower().endswith(".mp4")), None)
            if not mp4 or mp4["id"] not in done_refs:
                continue
            for f in grp:
                if f["name"].lower().endswith((".mp4", ".json")):
                    try:
                        user_up.delete_drive_file(f["id"], allowed_folder_id=folder_id)
                        deleted.append({"id": f["id"], "name": f["name"]})
                    except Exception as e:
                        errors.append({"id": f["id"], "name": f["name"], "error": str(e)})
        if deleted:
            db.log_event("drive.cleanup", f"Permanently deleted {len(deleted)} uploaded Drive file(s)", user_id=uid)
        return jsonify({"ok": True, "deleted_count": len(deleted), "deleted": deleted, "errors": errors})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/drive/meta/<file_id>", methods=["GET"])
@require_api_user
def api_read_drive_meta(file_id: str):
    uid = g.api_user["id"]
    user_up = get_user_uploaders(uid)
    if not user_up.drive_ready:
        return jsonify({"error": "Google Drive not connected."}), 400
    tmp = DATA_DIR / f"meta_{secrets.token_hex(6)}.json"
    try:
        user_up.download_from_drive(file_id, tmp)
        return jsonify(json.loads(tmp.read_text(encoding="utf-8")))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        tmp.unlink(missing_ok=True)


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
@require_api_user
def api_delete_job(job_id: str):
    db.delete_job(job_id, user_id=g.api_user["id"])
    db.log_event("job.deleted", f"Deleted job {job_id}", user_id=g.api_user["id"])
    return jsonify({"status": "deleted"})


@app.route("/api/trigger", methods=["POST"])
@require_api_user
def api_trigger():
    uid = g.api_user["id"]
    data = request.get_json(silent=True) or {}
    drive_id = (data.get("drive_file_id") or "").strip()
    video_url = (data.get("video_url") or "").strip()
    yt_title = (data.get("yt_title") or "").strip()
    if not yt_title or (not drive_id and not video_url):
        return jsonify({"error": "Provide yt_title and either drive_file_id or video_url."}), 400
    sched_iso = (data.get("scheduled_for_iso") or "").strip()
    sched_ts = float(data.get("scheduled_for") or 0)
    if sched_iso:
        sched_ts = datetime.fromisoformat(sched_iso.replace("Z", "+00:00")).timestamp()
    plats = data.get("platforms") or ["youtube", "instagram"]
    plat_sig = ",".join(sorted(plats))
    source_key = f"drive:{drive_id}:{plat_sig}" if drive_id else f"url:{video_url}:{plat_sig}"
    if not data.get("force") and (db.is_source_processed(uid, source_key) or (drive_id and db.is_source_processed(uid, f"drive:{drive_id}"))):
        return jsonify({"error": "Duplicate prevented: this clip was already queued or uploaded!"}), 409
    job_id = secrets.token_hex(8)
    needs_app = user_require_approval(uid) and not data.get("skip_approval")
    status = "pending_approval" if needs_app else ("scheduled" if sched_ts > time.time() else "queued")
    db.create_job({
        "job_id": job_id, "user_id": uid, "source_key": source_key, "title": yt_title,
        "yt_description": data.get("yt_description") or yt_title,
        "ig_caption": data.get("ig_caption") or yt_title,
        "tags": data.get("tags") or ["gta6", "shorts", "gaming"],
        "platforms": plats,
        "privacy": data.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
        "source_type": "drive" if drive_id else "url", "source_ref": drive_id or video_url,
        "status": status, "scheduled_for": sched_ts, "max_retries": user_max_retries(uid),
    })
    db.log_event("api.trigger", f"Queued {job_id} ({status}): {yt_title}", user_id=uid)
    if status == "queued":
        spawn_job(job_id)
    elif status == "pending_approval":
        get_global_mailsetu().send_approval_request(
            g.api_user["email"], g.api_user["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
        )
    return jsonify({"status": status, "job_id": job_id})


@app.route("/api/upload-file", methods=["POST"])
@require_api_user
def api_upload_file():
    uid = g.api_user["id"]
    if "file" not in request.files:
        return jsonify({"error": "Missing video file."}), 400
    f = request.files["file"]
    yt_title = (request.form.get("yt_title") or Path(f.filename or "clip").stem).strip()
    job_id = secrets.token_hex(8)
    saved_path = UPLOAD_DIR / f"{job_id}.mp4"
    f.save(saved_path)
    h = hashlib.sha256()
    with open(saved_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    plats = [p.strip().lower() for p in (request.form.get("platforms") or "youtube,instagram").split(",") if p.strip()]
    source_key = f"sha256:{h.hexdigest()[:24]}:{','.join(sorted(plats))}"
    if not request.form.get("force") and db.is_source_processed(uid, source_key):
        saved_path.unlink(missing_ok=True)
        return jsonify({"error": "Duplicate prevented: this exact video was already uploaded to these platform(s)!"}), 409
    sched_iso = (request.form.get("scheduled_for_iso") or "").strip()
    sched_ts = datetime.fromisoformat(sched_iso.replace("Z", "+00:00")).timestamp() if sched_iso else 0.0
    needs_app = user_require_approval(uid) and not request.form.get("skip_approval")
    status = "pending_approval" if needs_app else ("scheduled" if sched_ts > time.time() else "queued")
    db.create_job({
        "job_id": job_id, "user_id": uid, "source_key": source_key, "title": yt_title,
        "yt_description": request.form.get("yt_description") or yt_title,
        "ig_caption": request.form.get("ig_caption") or yt_title,
        "tags": ["gta6", "shorts", "gaming"], "platforms": plats,
        "privacy": request.form.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
        "source_type": "file", "source_ref": str(saved_path),
        "status": status, "scheduled_for": sched_ts, "max_retries": user_max_retries(uid),
    })
    db.log_event("api.upload_file", f"Uploaded {job_id} ({status}): {yt_title}", user_id=uid)
    if status == "queued":
        spawn_job(job_id)
    elif status == "pending_approval":
        get_global_mailsetu().send_approval_request(
            g.api_user["email"], g.api_user["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
        )
    return jsonify({"status": status, "job_id": job_id})


@app.route("/api/sync-drive", methods=["POST"])
@require_api_user
def api_sync_drive():
    uid = g.api_user["id"]
    folder_id = user_drive_folder(uid)
    if not folder_id:
        return jsonify({"error": "Google Drive Folder ID is not set. Add it in Settings & Drive tab first."}), 400
    user_up = get_user_uploaders(uid)
    if not user_up.drive_ready:
        return jsonify({"error": "Connect your Google Drive account in the Integrations page first."}), 400
    try:
        queued = scan_drive_folder_for_user(uid)
        return jsonify({"status": "ok", "queued_jobs": queued})
    except Exception as exc:
        db.log_event("drive.sync_error", str(exc), level="ERROR", user_id=uid)
        return jsonify({"error": f"Google Drive sync failed: {exc}"}), 502


@app.route("/api/test-email", methods=["POST"])
@require_api_user
def api_test_email():
    uid = g.api_user["id"]
    ms = get_user_mailsetu(uid)
    target = db.get_setting(uid, "notify_email_to", "").strip() or g.api_user["email"]
    res = ms.send(
        subject="MailSetu Connected — ViralOS Studio",
        text_body=f"Hi {g.api_user['name']}, your ViralOS Studio workspace is connected to MailSetu!",
        html_body=f"<p>Hi <b>{g.api_user['name']}</b>, your <b>ViralOS Studio</b> workspace is connected to <b>MailSetu</b>!</p>",
        recipients=[target],
    )
    if res is None:
        return jsonify({"error": "Configure MAILSETU_API_KEY and MAILSETU_FROM in server environment."}), 400
    if isinstance(res, dict) and res.get("error"):
        db.log_event("mailsetu.error", res["error"], level="ERROR", user_id=g.api_user["id"])
        return jsonify({"error": res["error"]}), 502
    db.log_event("mailsetu.test", f"Sent test email to {g.api_user['email']}", user_id=g.api_user["id"])
    return jsonify({"status": "sent", "mailsetu_response": res})


@app.route("/api/digest", methods=["POST"])
@require_api_user
def api_digest():
    uid = g.api_user["id"]
    ms = get_user_mailsetu(uid)
    target = db.get_setting(uid, "notify_email_to", "").strip() or g.api_user["email"]
    st = db.stats(uid)
    st["daily_goal"] = user_daily_goal(uid)
    res = ms.send_daily_digest(st, db.list_jobs(uid, limit=10), recipient=target)
    if res is None:
        return jsonify({"error": "MailSetu is not configured."}), 400
    if isinstance(res, dict) and res.get("error"):
        db.log_event("mailsetu.error", res["error"], level="ERROR", user_id=uid)
        return jsonify({"error": res["error"]}), 502
    db.log_event("mailsetu.digest", "Sent daily digest email", user_id=uid)
    return jsonify({"status": "sent", "mailsetu_response": res})


@app.route("/api/templates", methods=["GET", "POST"])
@require_api_user
def api_templates():
    uid = g.api_user["id"]
    if request.method == "GET":
        return jsonify({"templates": db.list_templates(uid)})
    d = request.get_json(silent=True) or {}
    if not d.get("name"):
        return jsonify({"error": "Template name is required."}), 400
    tid = db.add_template(
        uid, d["name"], d.get("creator", "General"), d.get("yt_title_prefix", ""),
        d.get("yt_description", ""), d.get("ig_caption", ""), d.get("hashtags", "#gta6 #shorts #reels"),
    )
    return jsonify({"status": "created", "id": tid})


@app.route("/api/templates/<int:tpl_id>", methods=["DELETE"])
@require_api_user
def api_delete_template(tpl_id: int):
    db.delete_template(g.api_user["id"], tpl_id)
    return jsonify({"status": "deleted"})


@app.route("/api/settings", methods=["GET", "POST"])
@require_api_user
def api_settings():
    uid = g.api_user["id"]
    if request.method == "GET":
        return jsonify({
            "drive_folder_id": user_drive_folder(uid),
            "auto_poll_drive": user_auto_poll(uid),
            "auto_delete_drive_after_upload": user_auto_delete_drive(uid),
            "attach_drive_cover": user_attach_drive_cover(uid),
            "poll_interval_seconds": user_poll_sec(uid),
            "max_retries": user_max_retries(uid),
            "default_privacy": db.get_setting(uid, "default_privacy", "public"),
        })
    d = request.get_json(silent=True) or {}
    for k in ("drive_folder_id", "auto_poll_drive", "auto_delete_drive_after_upload", "attach_drive_cover", "auto_schedule_enabled", "schedule_gap_minutes", "auto_youtube", "auto_instagram", "require_approval_before_post", "poll_interval_seconds", "max_retries", "default_privacy", "daily_goal"):
        if k in d:
            db.set_setting(uid, k, str(d[k]).lower() if isinstance(d[k], bool) else str(d[k]))
    db.log_event("settings.updated", f"Updated keys: {', '.join(d.keys())}", user_id=uid)
    return jsonify({"status": "saved"})


@app.route("/api/credentials", methods=["GET"])
@require_api_user
def api_get_credentials():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    ms = get_user_mailsetu(uid)
    base_url = user_public_base_url(uid)
    return jsonify({
        "yt_client_id": up.yt_client_id,
        "has_yt_secret": bool(up.yt_client_secret),
        "has_yt_refresh": bool(up.yt_refresh_token),
        "yt_connected_email": db.get_setting(uid, "yt_connected_email", ""),
        "yt_redirect_uri": f"{base_url}/oauth/google/callback/youtube",
        "drive_client_id": db.get_setting(uid, "drive_client_id", ""),
        "has_drive_secret": bool(db.get_setting(uid, "drive_client_secret", "")),
        "has_drive_refresh": bool(up.drive_refresh_token),
        "drive_connected_email": db.get_setting(uid, "drive_connected_email", ""),
        "drive_redirect_uri": f"{base_url}/oauth/google/callback/drive",
        "drive_folder_id": user_drive_folder(uid),
        "ig_user_id": up.ig_user_id,
        "meta_graph_version": up.meta_version,
        "has_meta_token": bool(up.meta_token),
        "youtube_ready": up.youtube_ready,
        "drive_ready": up.drive_ready,
        "instagram_ready": up.instagram_ready,
        "poll_interval_seconds": user_poll_sec(uid),
        "max_retries": user_max_retries(uid),
        "daily_goal": user_daily_goal(uid),
        "default_privacy": db.get_setting(uid, "default_privacy", "public"),
        "auto_poll_drive": user_auto_poll(uid),
        "auto_delete_drive_after_upload": user_auto_delete_drive(uid),
        "attach_drive_cover": user_attach_drive_cover(uid),
        "auto_schedule_enabled": user_auto_schedule(uid),
        "schedule_gap_minutes": user_schedule_gap_mins(uid),
        "auto_youtube": db.get_setting(uid, "auto_youtube", "true").lower() == "true",
        "auto_instagram": db.get_setting(uid, "auto_instagram", "false").lower() == "true",
        "require_approval_before_post": user_require_approval(uid),
    })


@app.route("/api/credentials/youtube", methods=["POST"])
@require_api_user
def api_save_youtube_creds():
    uid = g.api_user["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("yt_client_id", "yt_client_secret", "yt_refresh_token", "yt_connected_email", "google_client_id", "google_client_secret", "google_refresh_token"):
            db.set_setting(uid, k, "")
        db.log_event("creds.youtube_cleared", "Disconnected YouTube account", user_id=uid)
        return jsonify({"status": "cleared"})
    if "yt_client_id" in d:
        db.set_setting(uid, "yt_client_id", (d.get("yt_client_id") or "").strip())
    if (d.get("yt_client_secret") or "").strip():
        db.set_setting(uid, "yt_client_secret", d["yt_client_secret"].strip())
    if (d.get("yt_refresh_token") or "").strip():
        db.set_setting(uid, "yt_refresh_token", d["yt_refresh_token"].strip())
    db.log_event("creds.youtube_saved", "Updated personal YouTube credentials", user_id=uid)
    return jsonify({"status": "saved", "youtube_ready": get_user_uploaders(uid).youtube_ready})


@app.route("/api/credentials/drive", methods=["POST"])
@require_api_user
def api_save_drive_creds():
    uid = g.api_user["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("drive_client_id", "drive_client_secret", "drive_refresh_token", "drive_connected_email"):
            db.set_setting(uid, k, "")
        db.log_event("creds.drive_cleared", "Disconnected Google Drive account", user_id=uid)
        return jsonify({"status": "cleared"})
    if "drive_folder_id" in d:
        db.set_setting(uid, "drive_folder_id", (d.get("drive_folder_id") or "").strip())
    if "drive_client_id" in d:
        db.set_setting(uid, "drive_client_id", (d.get("drive_client_id") or "").strip())
    if (d.get("drive_client_secret") or "").strip():
        db.set_setting(uid, "drive_client_secret", d["drive_client_secret"].strip())
    if (d.get("drive_refresh_token") or "").strip():
        db.set_setting(uid, "drive_refresh_token", d["drive_refresh_token"].strip())
    db.log_event("creds.drive_saved", "Updated personal Google Drive credentials", user_id=uid)
    return jsonify({"status": "saved", "drive_ready": get_user_uploaders(uid).drive_ready})


@app.route("/api/credentials/instagram", methods=["POST"])
@require_api_user
def api_save_instagram_creds():
    uid = g.api_user["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("ig_user_id", "meta_access_token", "meta_graph_version"):
            db.set_setting(uid, k, "")
        db.log_event("creds.instagram_cleared", "Disconnected Instagram credentials", user_id=uid)
        return jsonify({"status": "cleared"})
    if "ig_user_id" in d:
        db.set_setting(uid, "ig_user_id", (d.get("ig_user_id") or "").strip())
    if (d.get("meta_access_token") or "").strip():
        db.set_setting(uid, "meta_access_token", d["meta_access_token"].strip())
    if "meta_graph_version" in d:
        db.set_setting(uid, "meta_graph_version", (d.get("meta_graph_version") or "v21.0").strip())
    db.log_event("creds.instagram_saved", "Updated personal Instagram credentials", user_id=uid)
    return jsonify({"status": "saved", "instagram_ready": get_user_uploaders(uid).instagram_ready})


@app.route("/api/credentials/test-youtube", methods=["POST"])
@require_api_user
def api_test_youtube():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        return jsonify(up.verify_youtube())
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/credentials/test-drive", methods=["POST"])
@require_api_user
def api_test_drive():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        return jsonify(up.verify_drive(folder_id=user_drive_folder(uid)))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/credentials/test-instagram", methods=["POST"])
@require_api_user
def api_test_instagram():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        res = up.verify_instagram()
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/logs", methods=["GET"])
@require_api_user
def api_logs():
    return jsonify({"logs": db.recent_logs(user_id=g.api_user["id"], limit=60)})


ig_store = InstagramStore(DATA_DIR / "viralos.db")
ig_funnel = FunnelEngine(
    store=ig_store,
    get_public_base_url=user_public_base_url,
    get_mailsetu_client=get_user_mailsetu,
)
ig_worker = InstagramAutomationWorker(store=ig_store, funnel=ig_funnel)

app.register_blueprint(create_fetcher_blueprint(db, require_login, require_api_user, get_user_uploaders, DATA_DIR))
app.register_blueprint(create_gem_blueprint(db, gem_store, require_api_user))
app.register_blueprint(
    create_instagram_blueprint(
        store=ig_store,
        db=db,
        require_login=require_login,
        require_api_user=require_api_user,
        get_public_base_url=user_public_base_url,
        get_state_secret=lambda: app.secret_key,
        worker=ig_worker,
    )
)


# ======================== FULL-PAGE ERROR HANDLERS ========================
_ERROR_PAGE_META = {
    400: (
        "Bad Request",
        "Request Error",
        "The request could not be processed. Please check the URL or input and try again.",
        "#F59E0B",
        "rgba(245, 158, 11, 0.15)",
        "rgba(217, 119, 6, 0.10)",
    ),
    403: (
        "Access Restricted",
        "Forbidden",
        "You don't have permission to view this resource. Sign in with an authorized account or return to your dashboard.",
        "#F59E0B",
        "rgba(245, 158, 11, 0.15)",
        "rgba(217, 119, 6, 0.10)",
    ),
    404: (
        "Page Not Found",
        "Route Missing",
        "The page or endpoint you're looking for doesn't exist or has moved inside ViralOS Studio.",
        "#3B82F6",
        "rgba(59, 130, 246, 0.16)",
        "rgba(37, 99, 235, 0.10)",
    ),
    405: (
        "Method Not Allowed",
        "Invalid Method",
        "This endpoint doesn't accept that HTTP request method.",
        "#F59E0B",
        "rgba(245, 158, 11, 0.15)",
        "rgba(217, 119, 6, 0.10)",
    ),
    429: (
        "Too Many Requests",
        "Rate Limited",
        "You've sent too many requests in a short window. Pause a moment and try again.",
        "#F59E0B",
        "rgba(245, 158, 11, 0.15)",
        "rgba(217, 119, 6, 0.10)",
    ),
    500: (
        "Something Went Wrong",
        "Server Error",
        "An unexpected server error occurred while handling your request. Please try again in a moment.",
        "#EF4444",
        "rgba(239, 68, 68, 0.16)",
        "rgba(220, 38, 38, 0.10)",
    ),
    502: (
        "Upstream Service Unavailable",
        "Bad Gateway",
        "A connected external service didn't respond properly. Try refreshing in a few seconds.",
        "#EF4444",
        "rgba(239, 68, 68, 0.16)",
        "rgba(220, 38, 38, 0.10)",
    ),
    503: (
        "Service Temporarily Unavailable",
        "Maintenance",
        "ViralOS Studio is temporarily busy or restarting. Please try again shortly.",
        "#EF4444",
        "rgba(239, 68, 68, 0.16)",
        "rgba(220, 38, 38, 0.10)",
    ),
}


def _wants_json_error() -> bool:
    if request.path.startswith("/api/"):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def _render_error_response(code: int, fallback_message: str = ""):
    title, badge, default_msg, accent_hex, accent_glow, accent_glow_light = _ERROR_PAGE_META.get(
        code,
        (
            "Unexpected Error",
            "System Notice",
            fallback_message or "An error occurred while processing your request.",
            "#EF4444" if code >= 500 else "#3B82F6",
            "rgba(239, 68, 68, 0.16)" if code >= 500 else "rgba(59, 130, 246, 0.16)",
            "rgba(220, 38, 38, 0.10)" if code >= 500 else "rgba(37, 99, 235, 0.10)",
        ),
    )
    msg = default_msg
    if _wants_json_error():
        return jsonify({"error": title, "message": msg, "status": code}), code
    return (
        render_template(
            "error.html",
            status_code=code,
            title=title,
            badge=badge,
            message=msg,
            accent_hex=accent_hex,
            accent_glow=accent_glow,
            accent_glow_light=accent_glow_light,
            request_path=request.path,
        ),
        code,
    )


for _err_code in (400, 403, 404, 405, 429, 500, 502, 503):
    @app.errorhandler(_err_code)
    def _handle_http_code(exc, _code=_err_code):
        if _code >= 500:
            log.exception("Unhandled HTTP %s on %s", _code, request.path)
        return _render_error_response(_code)


if not cfg.DISABLE_POLLER:
    threading.Thread(target=_background_scheduler, daemon=True).start()
    ig_worker.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=cfg.PORT, debug=False)
