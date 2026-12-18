"""Modular Flask Blueprint: OTP-Gated Admin Console & User Management"""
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

admin_bp = Blueprint("admin", __name__)

# ======================== ADMIN OTP + ADMIN PANEL (NON-PUBLIC!) ========================
def _mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if len(local) <= 3:
        return f"{local[0]}***@{domain}"
    return f"{local[:3]}***{local[-1]}@{domain}"


@admin_bp.route("/admin/otp", methods=["GET", "POST"])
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


@admin_bp.route("/admin")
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
        "send_mode": ms.send_mode,
        "smtp_id": ms.smtp_id,
        "sender": ms.sender,
        "reply_to": ms.reply_to,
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


@admin_bp.route("/admin/api/mailsetu", methods=["POST"])
@require_admin_otp
def admin_save_mailsetu():
    aid = default_admin["id"]
    d = request.get_json(silent=True) or {}
    if d.get("clear"):
        for k in ("mailsetu_base_url", "mailsetu_send_mode", "mailsetu_api_key", "mailsetu_smtp_id", "mailsetu_from", "mailsetu_reply_to", "notify_email_to", "public_base_url"):
            db.set_setting(aid, k, "")
        db.log_event("admin.mailsetu_reset", "Reset global MailSetu settings to .env", user_id=g.user["id"])
        return jsonify({"status": "cleared"})
    for k in ("mailsetu_base_url", "mailsetu_send_mode", "mailsetu_smtp_id", "mailsetu_from", "mailsetu_reply_to", "notify_email_to", "public_base_url"):
        if k in d:
            db.set_setting(aid, k, (d.get(k) or "").strip())
    if (d.get("mailsetu_api_key") or "").strip():
        db.set_setting(aid, "mailsetu_api_key", d["mailsetu_api_key"].strip())
    db.log_event("admin.mailsetu_updated", f"Updated global MailSetu settings by {g.user['email']}", user_id=g.user["id"])
    return jsonify({"status": "saved", "configured": get_global_mailsetu().configured})


@admin_bp.route("/admin/api/mailsetu/test", methods=["POST"])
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
        return jsonify({"error": ms.missing_config_reason() or "Configure MailSetu API Key first."}), 400
    if isinstance(res, dict) and res.get("error"):
        db.log_event("admin.mailsetu_error", res["error"], level="ERROR", user_id=g.user["id"])
        return jsonify({"error": res["error"]}), 502
    db.log_event("admin.mailsetu_test", f"Admin test email sent to {target}", user_id=g.user["id"])
    return jsonify({"status": "sent", "mailsetu_response": res})


@admin_bp.route("/admin/api/email/preview", methods=["POST"])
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


@admin_bp.route("/admin/api/email/send", methods=["POST"])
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


@admin_bp.route("/admin/api/users/<int:target_id>/block", methods=["POST"])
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


@admin_bp.route("/admin/api/users/<int:target_id>/reset-password", methods=["POST"])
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


@admin_bp.route("/admin/api/users/<int:target_id>/toggle-role", methods=["POST"])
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


@admin_bp.route("/admin/api/users/<int:target_id>/toggle-active", methods=["POST"])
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


@admin_bp.route("/admin/api/users/<int:target_id>/verify", methods=["POST"])
@require_admin_otp
def admin_verify_user(target_id: int):
    db.update_user_admin(target_id, is_verified=1)
    db.log_event("admin.manual_verify", f"Manually verified user #{target_id}", user_id=g.user["id"])
    return jsonify({"status": "ok"})


@admin_bp.route("/admin/api/users/<int:target_id>", methods=["DELETE"])
@require_admin_otp
def admin_delete_user(target_id: int):
    target = db.get_user_by_id(target_id)
    if not target or target["email"] == DEFAULT_ADMIN_EMAIL:
        return jsonify({"error": "Cannot delete default admin."}), 400
    db.delete_user_admin(target_id)
    db.log_event("admin.user_deleted", f"Deleted user {target['email']}", user_id=g.user["id"])
    return jsonify({"status": "deleted"})




# ======================== ADMIN ANALYTICS & OAUTH CONTROL CENTER ========================
@admin_bp.route("/admin/api/analytics/overview", methods=["GET"])
@require_admin_otp
def admin_analytics_overview():
    users = db.list_users_admin()
    aid = default_admin["id"]
    flags = {
        "feature_ig_analytics": db.get_setting(aid, "feature_ig_analytics", "true").lower() == "true",
        "feature_yt_analytics": db.get_setting(aid, "feature_yt_analytics", "true").lower() == "true",
        "feature_auto_insights_sync": db.get_setting(aid, "feature_auto_insights_sync", "true").lower() == "true",
    }
    user_rows = []
    tot_ig_reels = tot_ig_views = tot_ig_leads = 0
    tot_yt_shorts = tot_yt_views = tot_yt_subs = 0
    connected_ig_users = connected_yt_users = 0

    for u in users:
        uid = int(u["id"])
        ig_s = analytics_service.admin_user_summary(uid)
        yt_s = youtube_analytics_service.admin_user_summary(uid)
        tot_ig_reels += ig_s["count"]
        tot_ig_views += ig_s["total_views"]
        tot_ig_leads += ig_s["total_leads"]
        tot_yt_shorts += yt_s["count"]
        tot_yt_views += yt_s["total_views"]
        tot_yt_subs += yt_s["total_subs"]
        if ig_s["connected_handles"]:
            connected_ig_users += 1
        if yt_s["connected_email"] or yt_s["connected_handle"]:
            connected_yt_users += 1
        user_rows.append({
            "id": uid,
            "name": u["name"],
            "email": u["email"],
            "username": u.get("username") or "",
            "ig_handles": ig_s["connected_handles"],
            "ig_reels": ig_s["count"],
            "ig_views": ig_s["total_views"],
            "ig_leads": ig_s["total_leads"],
            "yt_email": yt_s["connected_email"],
            "yt_handle": yt_s["connected_handle"],
            "yt_shorts": yt_s["count"],
            "yt_views": yt_s["total_views"],
            "yt_subs": yt_s["total_subs"],
        })

    return jsonify({
        "ok": True,
        "flags": flags,
        "totals": {
            "ig_reels": tot_ig_reels,
            "ig_views": tot_ig_views,
            "ig_leads": tot_ig_leads,
            "yt_shorts": tot_yt_shorts,
            "yt_views": tot_yt_views,
            "yt_subs": tot_yt_subs,
            "connected_ig_users": connected_ig_users,
            "connected_yt_users": connected_yt_users,
        },
        "users": user_rows,
    })


@admin_bp.route("/admin/api/analytics/settings", methods=["POST"])
@require_admin_otp
def admin_analytics_settings():
    data = request.get_json(silent=True) or {}
    aid = default_admin["id"]
    for key in ("feature_ig_analytics", "feature_yt_analytics", "feature_auto_insights_sync"):
        if key in data:
            db.set_setting(aid, key, "true" if bool(data[key]) else "false")
    db.log_event("admin.analytics_settings", "Updated global analytics feature controls", user_id=g.user["id"])
    return jsonify({"ok": True})


@admin_bp.route("/admin/api/analytics/cleanup-handles", methods=["POST"])
@require_admin_otp
def admin_analytics_cleanup_handles():
    ig_cleaned = analytics_service.cleanup_stale_channel_handles()
    yt_cleaned = youtube_analytics_service.cleanup_stale_channel_handles()
    db.log_event("admin.cleanup_handles", f"Cleaned {ig_cleaned} IG and {yt_cleaned} YT stale channel handles", user_id=g.user["id"])
    return jsonify({"ok": True, "ig_cleaned": ig_cleaned, "yt_cleaned": yt_cleaned})


@admin_bp.route("/admin/api/analytics/users/<int:target_id>/sync", methods=["POST"])
@require_admin_otp
def admin_analytics_sync_user(target_id: int):
    data = request.get_json(silent=True) or {}
    platform = (data.get("platform") or "ig").strip().lower()
    up = get_user_uploaders(target_id)
    if platform == "yt":
        res = youtube_analytics_service.sync_youtube_stats(target_id, up)
    else:
        res = analytics_service.sync_instagram_insights(target_id, up)
    return jsonify(res), (200 if res.get("ok") else 400)


@admin_bp.route("/admin/api/analytics/users/<int:target_id>/clear", methods=["POST"])
@require_admin_otp
def admin_analytics_clear_user(target_id: int):
    data = request.get_json(silent=True) or {}
    platform = (data.get("platform") or "all").strip().lower()
    ig_del = analytics_service.clear_user_records(target_id) if platform in ("ig", "all") else 0
    yt_del = youtube_analytics_service.clear_user_records(target_id) if platform in ("yt", "all") else 0
    db.log_event("admin.analytics_clear", f"Cleared analytics for user {target_id}: IG={ig_del}, YT={yt_del}", user_id=g.user["id"])
    return jsonify({"ok": True, "ig_deleted": ig_del, "yt_deleted": yt_del})
