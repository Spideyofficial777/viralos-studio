"""Modular Flask Blueprint: Per-User Job Queue, Manual Trigger, Direct File Upload, and Activity Logs"""
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests
from flask import (
    Blueprint, abort, current_app, flash, g, jsonify, redirect,
    render_template, request, send_from_directory, session, url_for,
)

from config import cfg
from ViralOS.server.services.runtime import (
    ADMIN_OTP_TTL_SEC,
    ADMIN_SESSION_TTL_SEC,
    DATA_DIR,
    DEFAULT_ADMIN_EMAIL,
    DEFAULT_AUTO_POLL,
    DEFAULT_DRIVE_FOLDER_ID,
    DEFAULT_POLL_SEC,
    MEDIA_DIR,
    PUBLIC_BASE_URL,
    THUMB_DIR,
    UPLOAD_DIR,
    analytics_service,
    youtube_analytics_service,
    db,
    default_admin,
    gem_processor,
    gem_store,
    get_global_base_url,
    get_global_mailsetu,
    get_user_creds,
    get_user_mailsetu,
    get_user_uploaders,
    ig_store,
    log,
    mailsetu,
    require_admin_otp,
    require_admin_role,
    require_api_user,
    require_login,
    resolve_app_attr,
    uploaders,
    user_attach_drive_cover,
    user_auto_delete_drive,
    user_auto_platforms,
    user_auto_poll,
    user_auto_schedule,
    user_daily_goal,
    user_drive_folder,
    user_max_retries,
    user_poll_sec,
    user_public_base_url,
    user_require_approval,
    user_schedule_gap_mins,
)
from ViralOS.server.services.worker import (
    execute_job,
    scan_drive_folder_for_user,
    spawn_job,
)

jobs_bp = Blueprint("jobs", __name__)

# ======================== PER-USER ISOLATED API ROUTES ========================
@jobs_bp.route("/api/stats", methods=["GET"])
@require_api_user
def api_stats():
    uid = g.api_user["id"]
    st = db.stats(user_id=uid)
    st["daily_goal"] = user_daily_goal(uid)
    return jsonify(st)


@jobs_bp.route("/api/jobs", methods=["GET"])
@require_api_user
def api_jobs():
    st = request.args.get("status", "all")
    return jsonify({"jobs": db.list_jobs(user_id=g.api_user["id"], status_filter=st, limit=50)})


@jobs_bp.route("/api/jobs/<job_id>/retry", methods=["POST"])
@require_api_user
def api_retry_job(job_id: str):
    job = db.get_job(job_id, user_id=g.api_user["id"])
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", retry_count=0, error="", scheduled_for=0)
    db.log_event("job.manual_retry", f"Retrying job {job_id}", user_id=g.api_user["id"])
    spawn_job(job_id)
    return jsonify({"status": "queued", "job_id": job_id})


@jobs_bp.route("/api/jobs/<job_id>/run-now", methods=["POST"])
@require_api_user
def api_run_job_now(job_id: str):
    job = db.get_job(job_id, user_id=g.api_user["id"])
    if not job:
        return jsonify({"error": "Job not found."}), 404
    db.update_job(job_id, status="queued", scheduled_for=0, error="")
    db.log_event("job.run_now", f"Manually triggered scheduled job {job_id}", user_id=g.api_user["id"])
    spawn_job(job_id)
    return jsonify({"status": "queued", "job_id": job_id})


@jobs_bp.route("/api/jobs/<job_id>/post-now", methods=["POST"])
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


@jobs_bp.route("/api/jobs/<job_id>/crosspost-ig", methods=["POST"])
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


@jobs_bp.route("/api/jobs/<job_id>/approve", methods=["POST"])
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


@jobs_bp.route("/api/jobs/<job_id>/reschedule", methods=["POST"])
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


@jobs_bp.route("/api/jobs/retry-failed", methods=["POST"])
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



@jobs_bp.route("/api/jobs/<job_id>", methods=["DELETE"])
@require_api_user
def api_delete_job(job_id: str):
    db.delete_job(job_id, user_id=g.api_user["id"])
    db.log_event("job.deleted", f"Deleted job {job_id}", user_id=g.api_user["id"])
    return jsonify({"status": "deleted"})


@jobs_bp.route("/api/trigger", methods=["POST"])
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
    try:
        _j = db.get_job(job_id)
        if _j:
            analytics_service.sync_from_job(_j, extra_meta=data)
            youtube_analytics_service.sync_from_job(_j, extra_meta=data)
    except Exception as _an_exc:
        log.warning("Analytics sync on api_trigger warning (%s): %s", job_id, _an_exc)
    db.log_event("api.trigger", f"Queued {job_id} ({status}): {yt_title}", user_id=uid)
    if status == "queued":
        spawn_job(job_id)
    elif status == "pending_approval":
        get_global_mailsetu().send_approval_request(
            g.api_user["email"], g.api_user["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
        )
    return jsonify({"status": status, "job_id": job_id})


@jobs_bp.route("/api/upload-file", methods=["POST"])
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
    try:
        _j = db.get_job(job_id)
        if _j:
            analytics_service.sync_from_job(_j, extra_meta=dict(request.form))
            youtube_analytics_service.sync_from_job(_j, extra_meta=dict(request.form))
    except Exception as _an_exc:
        log.warning("Analytics sync on api_upload_file warning (%s): %s", job_id, _an_exc)
    db.log_event("api.upload_file", f"Uploaded {job_id} ({status}): {yt_title}", user_id=uid)
    if status == "queued":
        spawn_job(job_id)
    elif status == "pending_approval":
        get_global_mailsetu().send_approval_request(
            g.api_user["email"], g.api_user["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
        )
    return jsonify({"status": status, "job_id": job_id})



@jobs_bp.route("/api/logs", methods=["GET"])
@require_api_user
def api_logs():
    return jsonify({"logs": db.recent_logs(user_id=g.api_user["id"], limit=60)})

