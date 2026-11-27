"""
ViralOS Studio — Advanced Flask + Tailwind Pro Auto-Uploader
Features:
  - Dual-mode ingestion: Secret API trigger (`/api/trigger`, `/api/upload-file`) + Google Drive auto-watcher
  - Scheduled future publishing (`scheduled_for` epoch timestamp)
  - Automatic retries with exponential backoff + 1-click manual retry (`/api/jobs/<id>/retry`)
  - FFmpeg pre-flight video inspection & automatic dashboard thumbnails (`/thumbs/<name>.jpg`)
  - MailSetu REST API v1 alerts on success, failure, and daily summary digest (`/api/digest`)
  - Reusable creator caption/hashtag templates & live runtime settings persisted in SQLite
  - Real-time audit activity logs (`/api/logs`) and KPI analytics (`/api/stats`)
"""
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import List, Optional

from flask import Flask, jsonify, render_template, request, send_from_directory

from services.db import Database
from services.mailsetu import MailSetuClient
from services.uploaders import CloudUploaders
from services.video_tools import extract_thumbnail, inspect_video

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("viralos")

API_SECRET_CODE = os.getenv("API_SECRET_CODE", "")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
DEFAULT_DRIVE_FOLDER_ID = os.getenv("DRIVE_FOLDER_ID", "1uj6Gpt7Eisa6W7SAoTNlt4Qv10MyAtWo")
DEFAULT_AUTO_POLL = os.getenv("AUTO_POLL_DRIVE", "true").lower() == "true"
DEFAULT_POLL_SEC = int(os.getenv("POLL_INTERVAL_SECONDS", "600"))

DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/viralos_flask_pro"))
MEDIA_DIR = DATA_DIR / "media"
UPLOAD_DIR = DATA_DIR / "uploads"
THUMB_DIR = DATA_DIR / "thumbs"
for d in (MEDIA_DIR, UPLOAD_DIR, THUMB_DIR):
    d.mkdir(parents=True, exist_ok=True)

db = Database(DATA_DIR / "viralos.db")
mailsetu = MailSetuClient()
uploaders = CloudUploaders()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024


# --- Auth Guard ---
def require_secret(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not API_SECRET_CODE:
            return jsonify({"error": "Server misconfigured: API_SECRET_CODE is not set."}), 500
        provided = request.headers.get("X-API-Secret", "")
        if not provided or not secrets.compare_digest(provided, API_SECRET_CODE):
            return jsonify({"error": "Invalid or missing X-API-Secret header."}), 401
        return fn(*args, **kwargs)
    return wrapper


# --- Runtime Settings Helpers ---
def cfg_drive_folder() -> str:
    return db.get_setting("drive_folder_id", DEFAULT_DRIVE_FOLDER_ID)


def cfg_auto_poll() -> bool:
    return db.get_setting("auto_poll_drive", "true" if DEFAULT_AUTO_POLL else "false").lower() == "true"


def cfg_poll_sec() -> int:
    return max(60, int(db.get_setting("poll_interval_seconds", str(DEFAULT_POLL_SEC)) or DEFAULT_POLL_SEC))


def cfg_max_retries() -> int:
    return max(0, min(5, int(db.get_setting("max_retries", "2") or 2)))


# --- Core Job Runner (with FFmpeg inspection, Thumbnail, Auto-Retry & MailSetu) ---
def execute_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        return
    token = secrets.token_urlsafe(16)
    media_path = MEDIA_DIR / f"{token}.mp4"
    platforms = json.loads(job.get("platforms_json") or '["youtube","instagram"]')
    tags = json.loads(job.get("tags_json") or '["gta6","shorts","gaming"]')
    yt_title = job["title"]
    yt_desc = job.get("yt_description") or yt_title
    ig_cap = job.get("ig_caption") or yt_title
    privacy = job.get("privacy") or "public"

    db.update_job(job_id, status="running", error="")
    db.log_event("job.started", f"Started job {job_id}: {yt_title}")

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
            uploaders.download_from_drive(src_ref, media_path)
        elif src_type == "url":
            uploaders.download_from_url(src_ref, media_path)
        else:
            raise ValueError(f"Unknown source_type: {src_type}")

        # Pre-flight FFmpeg inspection & thumbnail extraction
        info = inspect_video(media_path)
        thumb_name = f"{job_id}.jpg"
        has_thumb = extract_thumbnail(media_path, THUMB_DIR / thumb_name)
        db.update_job(
            job_id,
            duration_sec=info["duration_sec"],
            thumbnail=f"/thumbs/{thumb_name}" if has_thumb else "",
        )

        if "youtube" in platforms and not yt_url:
            yt_url = uploaders.upload_youtube_shorts(media_path, yt_title, yt_desc, tags, privacy)
            db.log_event("youtube.uploaded", f"{yt_title} -> {yt_url}")

        if "instagram" in platforms and not ig_id:
            if not PUBLIC_BASE_URL:
                raise RuntimeError("PUBLIC_BASE_URL must be set for Instagram Reels upload.")
            public_url = f"{PUBLIC_BASE_URL}/media/{token}.mp4"
            ig_id = uploaders.upload_instagram_reels(public_url, ig_cap)
            db.log_event("instagram.uploaded", f"{yt_title} -> Reel ID {ig_id}")

        db.update_job(job_id, status="done", youtube_url=yt_url, instagram_id=ig_id, error="")
        mailsetu.notify_upload_success(job_id, yt_title, yt_url, ig_id)
    except Exception as exc:
        err_msg = str(exc)
        retries = int(job.get("retry_count") or 0) + 1
        max_r = int(job.get("max_retries") or cfg_max_retries())
        log.exception("[%s] Upload error (attempt %d/%d): %s", job_id, retries, max_r, err_msg)
        db.log_event("job.error", f"{yt_title} (attempt {retries}/{max_r}): {err_msg}", level="ERROR")

        if retries <= max_r:
            delay = min(900, 60 * (2 ** (retries - 1)))
            db.update_job(
                job_id,
                status="scheduled",
                retry_count=retries,
                scheduled_for=time.time() + delay,
                youtube_url=yt_url,
                instagram_id=ig_id,
                error=f"Retry {retries}/{max_r} in {delay}s: {err_msg}",
            )
        else:
            db.update_job(
                job_id,
                status="failed",
                retry_count=retries,
                youtube_url=yt_url,
                instagram_id=ig_id,
                error=err_msg,
            )
            mailsetu.notify_upload_failure(job_id, yt_title, err_msg, retries, max_r)
    finally:
        media_path.unlink(missing_ok=True)


def spawn_job(job_id: str):
    threading.Thread(target=execute_job, args=(job_id,), daemon=True).start()


# --- Google Drive Folder Sync ---
def scan_drive_folder() -> List[str]:
    folder_id = cfg_drive_folder()
    if not folder_id or not uploaders.youtube_ready:
        return []
    files = uploaders.list_drive_files(folder_id)
    by_stem = {}
    for f in files:
        stem = Path(f["name"]).stem
        by_stem.setdefault(stem, {})[Path(f["name"]).suffix.lower()] = f

    queued = []
    for stem, group in by_stem.items():
        mp4 = group.get(".mp4")
        if not mp4:
            continue
        source_key = f"drive:{mp4['id']}"
        if db.is_source_processed(source_key):
            continue

        meta = {}
        if ".json" in group:
            tmp_json = DATA_DIR / f"{mp4['id']}.json"
            try:
                uploaders.download_from_drive(group[".json"]["id"], tmp_json)
                meta = json.loads(tmp_json.read_text(encoding="utf-8"))
            except Exception as exc:
                db.log_event("drive.meta_warning", f"{stem}: {exc}", level="WARN")
            finally:
                tmp_json.unlink(missing_ok=True)

        job_id = secrets.token_hex(8)
        yt_title = meta.get("yt_title") or stem.replace("_", " ").title()
        sched = float(meta.get("scheduled_for") or 0)
        status = "scheduled" if sched > time.time() else "queued"
        db.create_job({
            "job_id": job_id,
            "source_key": source_key,
            "title": yt_title,
            "yt_description": meta.get("yt_description") or f"{yt_title} #shorts #gta6 #gaming",
            "ig_caption": meta.get("ig_caption") or f"{yt_title} #reels #gta6 #gaming",
            "tags": meta.get("tags") or ["gta6", "shorts", "gaming"],
            "platforms": meta.get("platforms") or ["youtube", "instagram"],
            "privacy": meta.get("privacy") or db.get_setting("default_privacy", "public"),
            "source_type": "drive",
            "source_ref": mp4["id"],
            "status": status,
            "scheduled_for": sched,
            "max_retries": cfg_max_retries(),
        })
        if status == "queued":
            spawn_job(job_id)
        queued.append(job_id)

    if queued:
        db.log_event("drive.synced", f"Queued {len(queued)} clip(s) from Drive folder {folder_id}")
    return queued


# --- Background Scheduler Thread (Due Scheduled Jobs + Drive Poller) ---
def _background_scheduler():
    last_drive_poll = 0.0
    while True:
        now = time.time()
        try:
            for j in db.due_scheduled_jobs():
                db.update_job(j["job_id"], status="queued")
                spawn_job(j["job_id"])
            if cfg_auto_poll() and (now - last_drive_poll) >= cfg_poll_sec():
                last_drive_poll = now
                scan_drive_folder()
        except Exception as exc:
            log.warning("Scheduler tick error: %s", exc)
        time.sleep(20)


# --- Routes: UI & Static ---
@app.route("/")
def index():
    status = {
        "youtube": uploaders.youtube_ready,
        "instagram": uploaders.instagram_ready,
        "drive": bool(cfg_drive_folder() and uploaders.youtube_ready),
        "mailsetu": mailsetu.configured,
        "auto_poll": cfg_auto_poll(),
        "poll_mins": max(1, cfg_poll_sec() // 60),
        "drive_folder_id": cfg_drive_folder(),
        "max_retries": cfg_max_retries(),
        "default_privacy": db.get_setting("default_privacy", "public"),
        "public_base_url": PUBLIC_BASE_URL or request.host_url.rstrip("/"),
    }
    return render_template("index.html", status=status)


@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "ViralOS Flask Pro",
        "youtube_configured": uploaders.youtube_ready,
        "instagram_configured": uploaders.instagram_ready,
        "mailsetu_configured": mailsetu.configured,
        "drive_poller": cfg_auto_poll(),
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


# --- Routes: API ---
@app.route("/api/stats", methods=["GET"])
@require_secret
def api_stats():
    return jsonify(db.stats())


@app.route("/api/jobs", methods=["GET"])
@require_secret
def api_jobs():
    st = request.args.get("status", "all")
    return jsonify({"jobs": db.list_jobs(status_filter=st, limit=50)})


@app.route("/api/jobs/<job_id>/retry", methods=["POST"])
@require_secret
def api_retry_job(job_id: str):
    job = db.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", retry_count=0, error="", scheduled_for=0)
    db.log_event("job.manual_retry", f"Retrying job {job_id}")
    spawn_job(job_id)
    return jsonify({"status": "queued", "job_id": job_id})


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
@require_secret
def api_delete_job(job_id: str):
    db.delete_job(job_id)
    db.log_event("job.deleted", f"Deleted job {job_id}")
    return jsonify({"status": "deleted"})


@app.route("/api/trigger", methods=["POST"])
@require_secret
def api_trigger():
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
        "job_id": job_id,
        "source_key": f"api:{job_id}",
        "title": yt_title,
        "yt_description": data.get("yt_description") or yt_title,
        "ig_caption": data.get("ig_caption") or yt_title,
        "tags": data.get("tags") or ["gta6", "shorts", "gaming"],
        "platforms": data.get("platforms") or ["youtube", "instagram"],
        "privacy": data.get("privacy") or db.get_setting("default_privacy", "public"),
        "source_type": "drive" if drive_id else "url",
        "source_ref": drive_id or video_url,
        "status": status,
        "scheduled_for": sched_ts,
        "max_retries": cfg_max_retries(),
    })
    db.log_event("api.trigger", f"Queued {job_id} ({status}): {yt_title}")
    if status == "queued":
        spawn_job(job_id)
    return jsonify({"status": status, "job_id": job_id})


@app.route("/api/upload-file", methods=["POST"])
@require_secret
def api_upload_file():
    if "file" not in request.files:
        return jsonify({"error": "Missing video file."}), 400
    f = request.files["file"]
    yt_title = (request.form.get("yt_title") or Path(f.filename or "clip").stem).strip()
    job_id = secrets.token_hex(8)
    saved_path = UPLOAD_DIR / f"{job_id}.mp4"
    f.save(saved_path)

    sched_iso = (request.form.get("scheduled_for_iso") or "").strip()
    sched_ts = 0.0
    if sched_iso:
        sched_ts = datetime.fromisoformat(sched_iso.replace("Z", "+00:00")).timestamp()

    plats = [p.strip().lower() for p in (request.form.get("platforms") or "youtube,instagram").split(",") if p.strip()]
    status = "scheduled" if sched_ts > time.time() else "queued"
    db.create_job({
        "job_id": job_id,
        "source_key": f"file:{job_id}",
        "title": yt_title,
        "yt_description": request.form.get("yt_description") or yt_title,
        "ig_caption": request.form.get("ig_caption") or yt_title,
        "tags": ["gta6", "shorts", "gaming"],
        "platforms": plats,
        "privacy": request.form.get("privacy") or db.get_setting("default_privacy", "public"),
        "source_type": "file",
        "source_ref": str(saved_path),
        "status": status,
        "scheduled_for": sched_ts,
        "max_retries": cfg_max_retries(),
    })
    db.log_event("api.upload_file", f"Uploaded {job_id} ({status}): {yt_title}")
    if status == "queued":
        spawn_job(job_id)
    return jsonify({"status": status, "job_id": job_id})


@app.route("/api/sync-drive", methods=["POST"])
@require_secret
def api_sync_drive():
    try:
        queued = scan_drive_folder()
        return jsonify({"status": "ok", "queued_jobs": queued})
    except Exception as exc:
        db.log_event("drive.sync_error", str(exc), level="ERROR")
        return jsonify({"error": str(exc)}), 500


@app.route("/api/test-email", methods=["POST"])
@require_secret
def api_test_email():
    res = mailsetu.send(
        subject="MailSetu Connected — ViralOS Flask Pro",
        text_body="ViralOS Flask Pro is connected to MailSetu and ready for upload alerts!",
        html_body="<p><b>ViralOS Flask Pro</b> is connected to <b>MailSetu</b> and ready for daily upload alerts!</p>",
    )
    if res is None:
        return jsonify({"error": "Set MAILSETU_API_KEY, MAILSETU_FROM, and NOTIFY_EMAIL_TO."}), 400
    db.log_event("mailsetu.test", "Sent test email via MailSetu")
    return jsonify({"status": "sent", "mailsetu_response": res})


@app.route("/api/digest", methods=["POST"])
@require_secret
def api_digest():
    res = mailsetu.send_daily_digest(db.stats(), db.list_jobs(limit=10))
    if res is None:
        return jsonify({"error": "MailSetu is not configured."}), 400
    db.log_event("mailsetu.digest", "Sent daily summary digest email")
    return jsonify({"status": "sent", "mailsetu_response": res})


@app.route("/api/templates", methods=["GET", "POST"])
@require_secret
def api_templates():
    if request.method == "GET":
        return jsonify({"templates": db.list_templates()})
    d = request.get_json(silent=True) or {}
    if not d.get("name"):
        return jsonify({"error": "Template name is required."}), 400
    tid = db.add_template(
        d["name"], d.get("creator", "General"), d.get("yt_title_prefix", ""),
        d.get("yt_description", ""), d.get("ig_caption", ""), d.get("hashtags", "#gta6 #shorts #reels"),
    )
    return jsonify({"status": "created", "id": tid})


@app.route("/api/templates/<int:tpl_id>", methods=["DELETE"])
@require_secret
def api_delete_template(tpl_id: int):
    db.delete_template(tpl_id)
    return jsonify({"status": "deleted"})


@app.route("/api/settings", methods=["GET", "POST"])
@require_secret
def api_settings():
    if request.method == "GET":
        return jsonify({
            "drive_folder_id": cfg_drive_folder(),
            "auto_poll_drive": cfg_auto_poll(),
            "poll_interval_seconds": cfg_poll_sec(),
            "max_retries": cfg_max_retries(),
            "default_privacy": db.get_setting("default_privacy", "public"),
        })
    d = request.get_json(silent=True) or {}
    for k in ("drive_folder_id", "auto_poll_drive", "poll_interval_seconds", "max_retries", "default_privacy"):
        if k in d:
            db.set_setting(k, str(d[k]).lower() if isinstance(d[k], bool) else str(d[k]))
    db.log_event("settings.updated", f"Updated keys: {', '.join(d.keys())}")
    return jsonify({"status": "saved"})


@app.route("/api/logs", methods=["GET"])
@require_secret
def api_logs():
    return jsonify({"logs": db.recent_logs(60)})


if os.getenv("DISABLE_POLLER") != "1":
    threading.Thread(target=_background_scheduler, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8000")), debug=False)
