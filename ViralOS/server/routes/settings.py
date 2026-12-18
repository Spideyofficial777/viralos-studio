"""Modular Flask Blueprint: Per-User Settings, Credentials, Templates, Email Test, and Digest"""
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

settings_bp = Blueprint("settings", __name__)

@settings_bp.route("/api/test-email", methods=["POST"])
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
        return jsonify({"error": ms.missing_config_reason() or "Configure MAILSETU_API_KEY in server environment."}), 400
    if isinstance(res, dict) and res.get("error"):
        db.log_event("mailsetu.error", res["error"], level="ERROR", user_id=g.api_user["id"])
        return jsonify({"error": res["error"]}), 502
    db.log_event("mailsetu.test", f"Sent test email to {g.api_user['email']}", user_id=g.api_user["id"])
    return jsonify({"status": "sent", "mailsetu_response": res})


@settings_bp.route("/api/digest", methods=["POST"])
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


@settings_bp.route("/api/templates", methods=["GET", "POST"])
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


@settings_bp.route("/api/templates/<int:tpl_id>", methods=["DELETE"])
@require_api_user
def api_delete_template(tpl_id: int):
    db.delete_template(g.api_user["id"], tpl_id)
    return jsonify({"status": "deleted"})


@settings_bp.route("/api/settings", methods=["GET", "POST"])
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


@settings_bp.route("/api/credentials", methods=["GET"])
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


@settings_bp.route("/api/credentials/youtube", methods=["POST"])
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


@settings_bp.route("/api/credentials/drive", methods=["POST"])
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


@settings_bp.route("/api/credentials/instagram", methods=["POST"])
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


@settings_bp.route("/api/credentials/test-youtube", methods=["POST"])
@require_api_user
def api_test_youtube():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        return jsonify(up.verify_youtube())
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@settings_bp.route("/api/credentials/test-drive", methods=["POST"])
@require_api_user
def api_test_drive():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        return jsonify(up.verify_drive(folder_id=user_drive_folder(uid)))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@settings_bp.route("/api/credentials/test-instagram", methods=["POST"])
@require_api_user
def api_test_instagram():
    uid = g.api_user["id"]
    up = get_user_uploaders(uid)
    try:
        res = up.verify_instagram()
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


