"""Modular Flask Blueprint: Google Drive Folder Listing, Metadata Preview, Cleanup, and Sync"""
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

drive_bp = Blueprint("drive", __name__)

@drive_bp.route("/api/drive/files", methods=["GET"])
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


@drive_bp.route("/api/drive/files/<file_id>", methods=["DELETE"])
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


@drive_bp.route("/api/drive/cleanup-done", methods=["POST"])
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


@drive_bp.route("/api/drive/meta/<file_id>", methods=["GET"])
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



@drive_bp.route("/api/sync-drive", methods=["POST"])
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


