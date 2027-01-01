"""ViralOS Studio Pro v3 — Slim Application Entry Point & Blueprint Registry."""
from __future__ import annotations

import threading
import time
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request, session, url_for

from config import cfg
from ViralOS.gem import create_gem_blueprint
from ViralOS.server.analytics import create_analytics_blueprint
from ViralOS.server.youtube_analytics import create_youtube_analytics_blueprint
from ViralOS.server.fetcher import create_fetcher_blueprint
from ViralOS.server.instagram import create_instagram_blueprint
from ViralOS.server.campaigns import create_campaigns_blueprint
from ViralOS.server.growth import create_growth_blueprint
from ViralOS.server.routes import (
    admin_bp,
    auth_bp,
    drive_bp,
    jobs_bp,
    pages_bp,
    public_bp,
    settings_bp,
)
from ViralOS.server.services.runtime import (
    ADMIN_OTP_TTL_SEC,
    ADMIN_SESSION_TTL_SEC,
    BASE_DIR,
    DATA_DIR,
    DEFAULT_ADMIN_EMAIL,
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_AUTO_POLL,
    DEFAULT_DRIVE_FOLDER_ID,
    DEFAULT_POLL_SEC,
    MEDIA_DIR,
    PUBLIC_BASE_URL,
    THUMB_DIR,
    UPLOAD_DIR,
    analytics_service,
    campaign_service,
    growth_service,
    campaign_store,
    campaign_worker,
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
    ig_funnel,
    ig_store,
    ig_worker,
    load_or_create_secret,
    log,
    mailsetu,
    require_admin_otp,
    require_admin_role,
    require_api_user,
    require_login,
    storage_cleaner,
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
    _auto_delete_drive_after_publish,
    _background_scheduler,
    execute_job,
    scan_drive_folder_for_user,
    spawn_job,
)

# --- Error Page Metadata ---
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

# Maps legacy unprefixed endpoint names used by existing templates/blueprints to modular Blueprint endpoints
_LEGACY_ENDPOINT_MAP = {
    "login_page": "auth.login_page",
    "register_page": "auth.register_page",
    "verify_email_page": "auth.verify_email_page",
    "resend_verification": "auth.resend_verification",
    "verify_request_page": "auth.verify_request_page",
    "auth_magic_verify": "auth.auth_magic_verify",
    "logout": "auth.logout",
    "home_page": "pages.home_page",
    "dashboard": "pages.dashboard",
    "connections_page": "pages.connections_page",
    "settings_page": "pages.settings_page",
    "admin_otp_page": "admin.admin_otp_page",
    "admin_dashboard": "admin.admin_dashboard",
    "health": "public.health",
    "serve_media": "public.serve_media",
    "share_clip_page": "public.share_clip_page",
    "serve_thumb": "public.serve_thumb",
}


def _wants_json_error() -> bool:
    if request.path.startswith("/api/") or request.path.startswith("/analytics/api/") or request.path.startswith("/campaigns/api/"):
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
    if _wants_json_error():
        return jsonify({"error": title, "message": default_msg, "status": code}), code
    return (
        render_template(
            "error.html",
            status_code=code,
            title=title,
            badge=badge,
            message=default_msg,
            accent_hex=accent_hex,
            accent_glow=accent_glow,
            accent_glow_light=accent_glow_light,
            request_path=request.path,
        ),
        code,
    )


def create_app() -> Flask:
    templates_dir = Path(__file__).resolve().parent.parent / "templates"
    flask_app = Flask(__name__, template_folder=str(templates_dir))
    flask_app.secret_key = load_or_create_secret()
    flask_app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = True
    flask_app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    @flask_app.before_request
    def load_current_user():
        g.user = None
        uid = session.get("user_id")
        if uid:
            u = db.get_user_by_id(int(uid))
            if u and u["is_active"] and float(u.get("blocked_until") or 0) <= time.time():
                g.user = u
            else:
                session.clear()

    # Preserve 100% compatibility with legacy unprefixed url_for("dashboard") calls
    def _resolve_legacy_endpoint(error, endpoint, values):
        mapped = _LEGACY_ENDPOINT_MAP.get(endpoint)
        if mapped:
            return url_for(mapped, **values)
        raise error

    flask_app.url_build_error_handlers.append(_resolve_legacy_endpoint)

    # Register modular Core Blueprints
    for bp in (auth_bp, pages_bp, admin_bp, public_bp, jobs_bp, drive_bp, settings_bp):
        flask_app.register_blueprint(bp)

    # Register Feature Blueprints (Fetcher, Gem Watermark, Instagram Automation, Analytics)
    flask_app.register_blueprint(
        create_fetcher_blueprint(db, require_login, require_api_user, get_user_uploaders, DATA_DIR)
    )
    flask_app.register_blueprint(
        create_gem_blueprint(
            db,
            gem_store,
            require_api_user,
            processor=gem_processor,
            get_user_uploaders=get_user_uploaders,
            user_drive_folder=user_drive_folder,
        )
    )
    flask_app.register_blueprint(create_growth_blueprint(growth_service, db, require_api_user, require_login))
    flask_app.register_blueprint(
        create_instagram_blueprint(
            store=ig_store,
            db=db,
            require_login=require_login,
            require_api_user=require_api_user,
            get_public_base_url=user_public_base_url,
            get_state_secret=lambda: flask_app.secret_key,
            worker=ig_worker,
            campaign_service=campaign_service,
        )
    )
    flask_app.register_blueprint(
        create_analytics_blueprint(
            analytics_service=analytics_service,
            login_required=require_login,
            api_auth_required=require_api_user,
            get_user_uploaders=get_user_uploaders,
        )
    )
    flask_app.register_blueprint(
        create_youtube_analytics_blueprint(
            yt_analytics_service=youtube_analytics_service,
            login_required=require_login,
            api_auth_required=require_api_user,
            get_user_uploaders=get_user_uploaders,
        )
    )
    flask_app.register_blueprint(
        create_campaigns_blueprint(
            store=campaign_store,
            service=campaign_service,
            ig_store=ig_store,
            require_login=require_login,
            require_api_user=require_api_user,
            get_public_base_url=user_public_base_url,
        )
    )

    for _err_code in (400, 403, 404, 405, 429, 500, 502, 503):
        @flask_app.errorhandler(_err_code)
        def _handle_http_code(exc, _code=_err_code):
            if _code >= 500:
                log.exception("Unhandled HTTP %s on %s", _code, request.path)
            return _render_error_response(_code)

    return flask_app


app = create_app()

if not cfg.DISABLE_POLLER:
    threading.Thread(target=_background_scheduler, daemon=True).start()
    ig_worker.start()
    campaign_worker.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=cfg.PORT, debug=False)
