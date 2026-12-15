"""Modular Flask Blueprint: Public Health, Media/Cover Serving, Thumbnails, and Share Links"""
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

public_bp = Blueprint("public", __name__)

# ======================== PUBLIC HEALTH & MEDIA ========================
@public_bp.route("/health")
def health():
    return jsonify({
        "ok": True,
        "app": "ViralOS Studio v3 (Multi-User + Admin OTP)",
        "youtube_configured": uploaders.youtube_ready,
        "instagram_configured": uploaders.instagram_ready,
        "mailsetu_configured": mailsetu.configured,
    })


@public_bp.route("/media/<path:filename>")
def serve_temp_media(filename: str):
    safe = Path(filename).name
    if not (MEDIA_DIR / safe).exists():
        return jsonify({"error": "Media expired or not found."}), 404
    ext = Path(safe).suffix.lower()
    mime = "image/jpeg" if ext in (".jpg", ".jpeg") else ("image/png" if ext == ".png" else "video/mp4")
    return send_from_directory(MEDIA_DIR, safe, mimetype=mime)


@public_bp.route("/s/<job_id>")
def public_share_clip(job_id: str):
    job = db.get_job(job_id)
    if not job or job.get("status") != "done":
        abort(404)
    owner = db.get_user_by_id(int(job["user_id"]))
    creator_name = owner["name"] if owner else "ViralOS Creator"
    share_url = f"{get_global_base_url()}/s/{job_id}"
    return render_template("studio/share_clip.html", job=job, creator_name=creator_name, share_url=share_url)


@public_bp.route("/thumbs/<path:filename>")
def serve_thumb(filename: str):
    safe = Path(filename).name
    if not (THUMB_DIR / safe).exists():
        return jsonify({"error": "Thumbnail not found."}), 404
    return send_from_directory(THUMB_DIR, safe, mimetype="image/jpeg")


