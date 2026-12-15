"""Modular Flask Blueprint: Studio Pages, Connections, Settings UI, and Dual Google OAuth"""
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

pages_bp = Blueprint("pages", __name__)

# ======================== PUBLIC HOME PAGE ========================
@pages_bp.route("/")
def home_page():
    return render_template("home.html", user=g.user)


# ======================== USER DASHBOARD ========================
@pages_bp.route("/dashboard")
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
@pages_bp.route("/connections")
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


@pages_bp.route("/settings")
@require_login
def settings_page():
    return render_template("studio/settings.html", user=g.user)


@pages_bp.route("/oauth/google/start/<service>")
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
        "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly https://www.googleapis.com/auth/userinfo.email"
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


@pages_bp.route("/oauth/google/callback/<service>")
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


