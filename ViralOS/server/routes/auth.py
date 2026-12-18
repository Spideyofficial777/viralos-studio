"""Modular Flask Blueprint: Authentication, Magic Links, and Email Verification"""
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

auth_bp = Blueprint("auth", __name__)

# ======================== AUTH ROUTES ========================
@auth_bp.route("/api/check-username", methods=["GET"])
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


@auth_bp.route("/api/check-email", methods=["GET"])
def api_check_email():
    raw = (request.args.get("email") or "").strip().lower()
    if "@" not in raw or "." not in raw.split("@")[-1]:
        return jsonify({"available": False, "message": "Enter a valid email address."})
    avail = db.get_user_by_email(raw) is None
    return jsonify({
        "available": avail,
        "message": "Email is available!" if avail else "This email is already registered. Please sign in.",
    })


@auth_bp.route("/register", methods=["GET", "POST"])
def register_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    return redirect(url_for("login_page"))


@auth_bp.route("/verify-email", methods=["GET", "POST"])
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


@auth_bp.route("/resend-verification", methods=["POST"])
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


@auth_bp.route("/login", methods=["GET"])
def login_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    cb = _safe_callback_url(request.args.get("next") or request.args.get("callbackUrl"))
    return render_template("auth/login.html", error=None, callback_url=cb)


@auth_bp.route("/verify-request", methods=["GET"])
def verify_request_page():
    if g.user and g.user["is_verified"]:
        return redirect(url_for("dashboard"))
    return render_template(
        "auth/verify_request.html",
        pending_email=session.get("magic_pending_email") or "",
        callback_url=_safe_callback_url(session.get("magic_callback_url")),
    )


@auth_bp.route("/auth/verify", methods=["GET"])
@auth_bp.route("/auth/magic/verify", methods=["GET"])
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


@auth_bp.route("/api/auth/magic/start", methods=["POST"])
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
    ms = get_global_mailsetu()
    if not ms.configured:
        _MAGIC_CHALLENGES.pop(challenge_id, None)
        _MAGIC_TOKEN_INDEX.pop(token_hash, None)
        reason = ms.missing_config_reason() or "MailSetu is not configured"
        log.warning("[MAGIC_LOGIN] Blocked because MailSetu is unconfigured: %s", reason)
        return jsonify({
            "success": False,
            "error": f"Email delivery is not configured ({reason}). Set MAILSETU_API_KEY in server environment or Admin Panel.",
        }), 503

    res = ms.send_magic_login_link(email, display_name, magic_url)
    log.info("[MAGIC_LOGIN] email=%s url=%s", email, magic_url)
    if res is None:
        _MAGIC_CHALLENGES.pop(challenge_id, None)
        _MAGIC_TOKEN_INDEX.pop(token_hash, None)
        return jsonify({
            "success": False,
            "error": f"Could not send sign-in email: {ms.missing_config_reason() or 'MailSetu offline/unconfigured'}",
        }), 503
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


@auth_bp.route("/api/auth/magic/consume", methods=["POST"])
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


@auth_bp.route("/api/auth/magic/verify-otp", methods=["POST"])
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


@auth_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login_page"))


