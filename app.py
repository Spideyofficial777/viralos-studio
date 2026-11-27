"""
ViralOS Studio v3 — Multi-User Flask + Tailwind Pro + Email Verification + OTP-Gated Admin Panel
"""
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Dict, List, Optional

from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template,
    request, send_from_directory, session, url_for,
)

from services.db import Database
from services.mailsetu import MailSetuClient
from services.uploaders import CloudUploaders
from services.video_tools import extract_thumbnail, inspect_video

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("viralos")

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://viralos.apps.bot-hosting.cloud").rstrip("/")
DEFAULT_DRIVE_FOLDER_ID = os.getenv("DRIVE_FOLDER_ID", "1uj6Gpt7Eisa6W7SAoTNlt4Qv10MyAtWo")
DEFAULT_AUTO_POLL = os.getenv("AUTO_POLL_DRIVE", "true").lower() == "true"
DEFAULT_POLL_SEC = int(os.getenv("POLL_INTERVAL_SECONDS", "600"))

DEFAULT_ADMIN_EMAIL = os.getenv("DEFAULT_ADMIN_EMAIL", "vigneshmudhale777@gmail.com").strip().lower()
DEFAULT_ADMIN_PASSWORD = os.getenv("DEFAULT_ADMIN_PASSWORD", "Admin@ViralOS2026")
ADMIN_OTP_TTL_SEC = 300       # 5 minutes to enter OTP
ADMIN_SESSION_TTL_SEC = 1800  # 30 minutes unlocked admin session

DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/viralos_v3"))
MEDIA_DIR = DATA_DIR / "media"
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
for d in (MEDIA_DIR, UPLOAD_DIR, THUMB_DIR):
    d.mkdir(parents=True, exist_ok=True)

db = Database(DATA_DIR / "viralos.db")
mailsetu = MailSetuClient()
uploaders = CloudUploaders()

# Ensure Default Admin Account exists on startup
default_admin = db.ensure_default_admin(DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_PASSWORD, name="Vignesh Admin")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", secrets.token_hex(32))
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
        if u and u["is_active"]:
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


def user_poll_sec(uid: int) -> int:
    return max(60, int(db.get_setting(uid, "poll_interval_seconds", str(DEFAULT_POLL_SEC)) or DEFAULT_POLL_SEC))


def user_max_retries(uid: int) -> int:
    return max(0, min(5, int(db.get_setting(uid, "max_retries", "2") or 2)))


def get_user_creds(uid: int) -> Dict[str, str]:
    keys = (
        "google_client_id", "google_client_secret", "google_refresh_token",
        "ig_user_id", "meta_access_token",
    )
    return {k: db.get_setting(uid, k, "") for k in keys}


def get_user_uploaders(uid: int) -> CloudUploaders:
    is_super = (uid == default_admin["id"])
    return CloudUploaders(creds=get_user_creds(uid), allow_env_fallback=is_super)


# --- Core Background Upload Worker ---
def execute_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        return
    uid = int(job["user_id"])
    owner = db.get_user_by_id(uid)
    owner_email = owner["email"] if owner else None
    token = secrets.token_urlsafe(16)
    media_path = MEDIA_DIR / f"{token}.mp4"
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
            yt_url = user_up.upload_youtube_shorts(media_path, yt_title, yt_desc, tags, privacy)
            db.log_event("youtube.uploaded", f"{yt_title} -> {yt_url}", user_id=uid)

        if "instagram" in platforms and not ig_id:
            if not PUBLIC_BASE_URL:
                raise RuntimeError("PUBLIC_BASE_URL must be set for Instagram Reels upload.")
            ig_id = user_up.upload_instagram_reels(f"{PUBLIC_BASE_URL}/media/{token}.mp4", ig_cap)
            db.log_event("instagram.uploaded", f"{yt_title} -> Reel ID {ig_id}", user_id=uid)

        db.update_job(job_id, status="done", youtube_url=yt_url, instagram_id=ig_id, error="")
        mailsetu.notify_upload_success(job_id, yt_title, yt_url, ig_id, recipient=owner_email)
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
            mailsetu.notify_upload_failure(job_id, yt_title, err_msg, retries, max_r, recipient=owner_email)
    finally:
        media_path.unlink(missing_ok=True)


def spawn_job(job_id: str):
    threading.Thread(target=execute_job, args=(job_id,), daemon=True).start()


def scan_drive_folder_for_user(uid: int) -> List[str]:
    user_up = get_user_uploaders(uid)
    folder_id = user_drive_folder(uid)
    if not folder_id or not user_up.youtube_ready:
        return []
    files = user_up.list_drive_files(folder_id)
    by_stem = {}
    for f in files:
        by_stem.setdefault(Path(f["name"]).stem, {})[Path(f["name"]).suffix.lower()] = f

    queued = []
    for stem, group in by_stem.items():
        mp4 = group.get(".mp4")
        if not mp4:
            continue
        source_key = f"drive:{mp4['id']}"
        if db.is_source_processed(uid, source_key):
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
        status = "scheduled" if sched > time.time() else "queued"
        db.create_job({
            "job_id": job_id, "user_id": uid, "source_key": source_key, "title": yt_title,
            "yt_description": meta.get("yt_description") or f"{yt_title} #shorts #gta6 #gaming",
            "ig_caption": meta.get("ig_caption") or f"{yt_title} #reels #gta6 #gaming",
            "tags": meta.get("tags") or ["gta6", "shorts", "gaming"],
            "platforms": meta.get("platforms") or ["youtube", "instagram"],
            "privacy": meta.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
            "source_type": "drive", "source_ref": mp4["id"], "status": status,
            "scheduled_for": sched, "max_retries": user_max_retries(uid),
        })
        if status == "queued":
            spawn_job(job_id)
        queued.append(job_id)
    if queued:
        db.log_event("drive.synced", f"Queued {len(queued)} clip(s) from Drive folder {folder_id}", user_id=uid)
    return queued


def _background_scheduler():
    while True:
        try:
            for j in db.due_scheduled_jobs():
                db.update_job(j["job_id"], status="queued")
                spawn_job(j["job_id"])
        except Exception as exc:
            log.warning("Scheduler tick error: %s", exc)
        time.sleep(20)


# ======================== AUTH ROUTES ========================
@app.route("/register", methods=["GET", "POST"])
def register_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        if not name or not email or len(password) < 6:
            error = "Enter your name, valid email, and a password of at least 6 characters."
        elif db.get_user_by_email(email):
            error = "An account with this email already exists. Please log in."
        else:
            uid = db.create_user(name=name, email=email, password=password, role="user", is_verified=False)
            code = db.create_otp(uid, "email_verify", email, ttl_seconds=900)
            mailsetu.send_email_verification(email, name, code)
            log.info("[EMAIL_VERIFY] user=%s code=%s", email, code)
            db.log_event("auth.register", f"Registered new account {email} (awaiting verification)", user_id=uid)
            session["user_id"] = uid
            session.pop("admin_otp_verified_at", None)
            flash("We sent a 6-digit verification code to your email via MailSetu.", "success")
            return redirect(url_for("verify_email_page"))
    return render_template("register.html", error=error)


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
    return render_template("verify_email.html", user=g.user, error=error)


@app.route("/resend-verification", methods=["POST"])
def resend_verification():
    if not g.user:
        return redirect(url_for("login_page"))
    code = db.create_otp(g.user["id"], "email_verify", g.user["email"], ttl_seconds=900)
    mailsetu.send_email_verification(g.user["email"], g.user["name"], code)
    log.info("[EMAIL_VERIFY_RESEND] user=%s code=%s", g.user["email"], code)
    flash("A fresh 6-digit verification code has been sent to your email.", "success")
    return redirect(url_for("verify_email_page"))


@app.route("/login", methods=["GET", "POST"])
def login_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        u = db.get_user_by_email(email)
        if not u or not db.verify_password(u, password):
            error = "Invalid email or password."
        elif not u["is_active"]:
            error = "This account has been suspended by an administrator."
        else:
            session["user_id"] = u["id"]
            session.pop("admin_otp_verified_at", None)
            db.log_event("auth.login", f"User logged in ({u['role']})", user_id=u["id"])
            if not u["is_verified"]:
                return redirect(url_for("verify_email_page"))
            return redirect(url_for("dashboard"))
    return render_template("login.html", error=error)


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
        "drive": bool(user_drive_folder(uid) and user_up.youtube_ready),
        "mailsetu": mailsetu.configured,
        "auto_poll": user_auto_poll(uid),
        "poll_mins": max(1, user_poll_sec(uid) // 60),
        "drive_folder_id": user_drive_folder(uid),
        "max_retries": user_max_retries(uid),
        "default_privacy": db.get_setting(uid, "default_privacy", "public"),
        "public_base_url": PUBLIC_BASE_URL or request.host_url.rstrip("/"),
    }
    return render_template("index.html", user=g.user, status=status)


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
        mailsetu.send_admin_otp(DEFAULT_ADMIN_EMAIL, g.user["name"], code)
        log.info("[ADMIN_OTP] target=%s code=%s", DEFAULT_ADMIN_EMAIL, code)
        db.log_event("admin.otp_sent", f"Admin OTP sent to default admin email ({_mask_email(DEFAULT_ADMIN_EMAIL)})", user_id=g.user["id"])
    else:
        code = (request.form.get("otp") or "").strip()
        if db.verify_otp(g.user["id"], "admin_otp", code):
            session["admin_otp_verified_at"] = time.time()
            db.log_event("admin.unlocked", f"Admin panel unlocked by {g.user['email']}", user_id=g.user["id"])
            return redirect(url_for("admin_dashboard"))
        error = "Invalid or expired Admin OTP. Please check your default admin email."
    return render_template("admin_otp.html", user=g.user, masked_admin_email=_mask_email(DEFAULT_ADMIN_EMAIL), error=error)


@app.route("/admin")
@require_admin_otp
def admin_dashboard():
    global_stats = db.stats(user_id=None)
    users = db.list_users_admin()
    global_jobs = db.list_jobs(user_id=None, limit=25)
    global_logs = db.recent_logs(user_id=None, limit=40)
    return render_template(
        "admin_dashboard.html",
        user=g.user,
        stats=global_stats,
        users=users,
        jobs=global_jobs,
        logs=global_logs,
        default_admin_email=DEFAULT_ADMIN_EMAIL,
    )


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
    return send_from_directory(MEDIA_DIR, safe, mimetype="video/mp4")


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
    return jsonify(db.stats(user_id=g.api_user["id"]))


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
    job_id = secrets.token_hex(8)
    status = "scheduled" if sched_ts > time.time() else "queued"
    db.create_job({
        "job_id": job_id, "user_id": uid, "source_key": f"api:{job_id}", "title": yt_title,
        "yt_description": data.get("yt_description") or yt_title,
        "ig_caption": data.get("ig_caption") or yt_title,
        "tags": data.get("tags") or ["gta6", "shorts", "gaming"],
        "platforms": data.get("platforms") or ["youtube", "instagram"],
        "privacy": data.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
        "source_type": "drive" if drive_id else "url", "source_ref": drive_id or video_url,
        "status": status, "scheduled_for": sched_ts, "max_retries": user_max_retries(uid),
    })
    db.log_event("api.trigger", f"Queued {job_id} ({status}): {yt_title}", user_id=uid)
    if status == "queued":
        spawn_job(job_id)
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
    sched_iso = (request.form.get("scheduled_for_iso") or "").strip()
    sched_ts = datetime.fromisoformat(sched_iso.replace("Z", "+00:00")).timestamp() if sched_iso else 0.0
    plats = [p.strip().lower() for p in (request.form.get("platforms") or "youtube,instagram").split(",") if p.strip()]
    status = "scheduled" if sched_ts > time.time() else "queued"
    db.create_job({
        "job_id": job_id, "user_id": uid, "source_key": f"file:{job_id}", "title": yt_title,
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
    return jsonify({"status": status, "job_id": job_id})


@app.route("/api/sync-drive", methods=["POST"])
@require_api_user
def api_sync_drive():
    uid = g.api_user["id"]
    folder_id = user_drive_folder(uid)
    if not folder_id:
        return jsonify({"error": "Google Drive Folder ID is not set. Add it in Settings & Drive tab first."}), 400
    user_up = get_user_uploaders(uid)
    if not user_up.youtube_ready:
        return jsonify({"error": "Connect your YouTube & Google Drive credentials in the Connect Accounts tab first."}), 400
    try:
        queued = scan_drive_folder_for_user(uid)
        return jsonify({"status": "ok", "queued_jobs": queued})
    except Exception as exc:
        db.log_event("drive.sync_error", str(exc), level="ERROR", user_id=uid)
        return jsonify({"error": f"Google Drive sync failed: {exc}"}), 502


@app.route("/api/test-email", methods=["POST"])
@require_api_user
def api_test_email():
    res = mailsetu.send(
        subject="MailSetu Connected — ViralOS Studio",
        text_body=f"Hi {g.api_user['name']}, your ViralOS Studio workspace is connected to MailSetu!",
        html_body=f"<p>Hi <b>{g.api_user['name']}</b>, your <b>ViralOS Studio</b> workspace is connected to <b>MailSetu</b>!</p>",
        recipients=[g.api_user["email"]],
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
    res = mailsetu.send_daily_digest(db.stats(uid), db.list_jobs(uid, limit=10), recipient=g.api_user["email"])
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
            "poll_interval_seconds": user_poll_sec(uid),
            "max_retries": user_max_retries(uid),
            "default_privacy": db.get_setting(uid, "default_privacy", "public"),
        })
    d = request.get_json(silent=True) or {}
    for k in ("drive_folder_id", "auto_poll_drive", "poll_interval_seconds", "max_retries", "default_privacy"):
        if k in d:
            db.set_setting(uid, k, str(d[k]).lower() if isinstance(d[k], bool) else str(d[k]))
    db.log_event("settings.updated", f"Updated keys: {', '.join(d.keys())}", user_id=uid)
    return jsonify({"status": "saved"})


@app.route("/api/credentials", methods=["GET"])
@require_api_user
def api_get_credentials():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    return jsonify({
        "google_client_id": up.google_client_id,
        "has_google_secret": bool(up.google_client_secret),
        "has_google_refresh": bool(up.google_refresh_token),
        "drive_folder_id": user_drive_folder(uid),
        "ig_user_id": up.ig_user_id,
        "has_meta_token": bool(up.meta_token),
        "youtube_ready": up.youtube_ready,
        "instagram_ready": up.instagram_ready,
    })


@app.route("/api/credentials/youtube", methods=["POST"])
@require_api_user
def api_save_youtube_creds():
    uid = g.api_user["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("google_client_id", "google_client_secret", "google_refresh_token"):
            db.set_setting(uid, k, "")
        db.log_event("creds.youtube_cleared", "Disconnected YouTube credentials", user_id=uid)
        return jsonify({"status": "cleared"})
    if "google_client_id" in d:
        db.set_setting(uid, "google_client_id", (d.get("google_client_id") or "").strip())
    if (d.get("google_client_secret") or "").strip():
        db.set_setting(uid, "google_client_secret", d["google_client_secret"].strip())
    if (d.get("google_refresh_token") or "").strip():
        db.set_setting(uid, "google_refresh_token", d["google_refresh_token"].strip())
    if "drive_folder_id" in d:
        db.set_setting(uid, "drive_folder_id", (d.get("drive_folder_id") or "").strip())
    db.log_event("creds.youtube_saved", "Updated personal YouTube/Drive credentials", user_id=uid)
    return jsonify({"status": "saved", "youtube_ready": get_user_uploaders(uid).youtube_ready})


@app.route("/api/credentials/instagram", methods=["POST"])
@require_api_user
def api_save_instagram_creds():
    uid = g.api_user["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("ig_user_id", "meta_access_token"):
            db.set_setting(uid, k, "")
        db.log_event("creds.instagram_cleared", "Disconnected Instagram credentials", user_id=uid)
        return jsonify({"status": "cleared"})
    if "ig_user_id" in d:
        db.set_setting(uid, "ig_user_id", (d.get("ig_user_id") or "").strip())
    if (d.get("meta_access_token") or "").strip():
        db.set_setting(uid, "meta_access_token", d["meta_access_token"].strip())
    db.log_event("creds.instagram_saved", "Updated personal Instagram credentials", user_id=uid)
    return jsonify({"status": "saved", "instagram_ready": get_user_uploaders(uid).instagram_ready})


@app.route("/api/credentials/test-youtube", methods=["POST"])
@require_api_user
def api_test_youtube():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        res = up.verify_youtube(folder_id=user_drive_folder(uid))
        return jsonify(res)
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


if os.getenv("DISABLE_POLLER") != "1":
    threading.Thread(target=_background_scheduler, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), debug=False)
