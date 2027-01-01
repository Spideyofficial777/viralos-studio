"""Flask Blueprint routes for Gemini Watermark Remover settings, connection tests, and Drive folder cleanup.

Mounted under ViralOS Studio's existing authenticated API (`/api/gem/*`) using
the existing `@require_api_user` decorator — no new auth or user dashboard added.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from flask import Blueprint, g, jsonify, request

from ViralOS.gem.client import GemWatermarkClient, GemWatermarkClientError, normalize_base_url
from ViralOS.gem.processor import GemCoverProcessor
from ViralOS.gem.store import GemStore


def create_gem_blueprint(
    db: Any,
    store: GemStore,
    require_api_user: Callable,
    *,
    client_factory: Optional[Callable[..., GemWatermarkClient]] = None,
    processor: Optional[GemCoverProcessor] = None,
    get_user_uploaders: Optional[Callable[[int], Any]] = None,
    user_drive_folder: Optional[Callable[[int], str]] = None,
) -> Blueprint:
    bp = Blueprint("gem_watermark", __name__)

    def _resolve_runtime_helpers():
        from ViralOS.server.services import runtime as _rt

        proc = _rt.resolve_app_attr("gem_processor", processor or _rt.gem_processor)
        up_fn = _rt.resolve_app_attr("get_user_uploaders", get_user_uploaders or _rt.get_user_uploaders)
        folder_fn = _rt.resolve_app_attr("user_drive_folder", user_drive_folder or _rt.user_drive_folder)
        return proc, up_fn, folder_fn

    @bp.route("/api/gem/config", methods=["GET"])
    @require_api_user
    def api_gem_get_config():
        uid = g.api_user["id"]
        return jsonify(store.get_public_config(uid))

    @bp.route("/api/gem/config", methods=["POST"])
    @require_api_user
    def api_gem_save_config():
        uid = g.api_user["id"]
        body = request.get_json(silent=True) or {}

        enabled = body.get("enabled") if "enabled" in body else None
        if enabled is not None:
            enabled = bool(enabled)

        api_url = body.get("api_url") if "api_url" in body else None
        if api_url is not None:
            try:
                api_url = normalize_base_url(str(api_url))
            except GemWatermarkClientError as exc:
                return jsonify({"error": str(exc)}), 400

        clear_api_key = bool(body.get("clear_api_key", False))
        api_key = body.get("api_key") if "api_key" in body else None
        if api_key is not None:
            api_key = str(api_key).strip()

        updated = store.save_user_config(
            uid,
            enabled=enabled,
            api_url=api_url,
            api_key=api_key,
            clear_api_key=clear_api_key,
        )
        db.log_event(
            "gem.config_saved",
            f"Updated Gemini Watermark Remover settings (enabled={updated['enabled']}).",
            user_id=uid,
        )
        return jsonify({"ok": True, "config": updated})

    @bp.route("/api/gem/test", methods=["POST"])
    @require_api_user
    def api_gem_test_connection():
        uid = g.api_user["id"]
        body = request.get_json(silent=True) or {}
        eff = store.get_effective_config(uid)

        raw_url = str(body.get("api_url") or "").strip() or eff["api_url"]
        raw_key = str(body.get("api_key") or "").strip() or eff["api_key"]

        if not raw_url or not raw_key:
            missing = "API URL and API key are required." if (not raw_url and not raw_key) else (
                "API URL is required." if not raw_url else "API key is required."
            )
            status_payload = {
                "ok": False,
                "status": "unconfigured",
                "message": missing,
                "checked_at": time.time(),
            }
            store.save_connection_status(uid, status_payload)
            return jsonify(status_payload), 400

        try:
            factory = client_factory or GemWatermarkClient
            client = factory(raw_url, raw_key, timeout_sec=eff["timeout_sec"])
            result = client.test_connection()
            result["checked_at"] = time.time()
            store.save_connection_status(uid, result)
            return jsonify(result)
        except GemWatermarkClientError as exc:
            status_payload = {
                "ok": False,
                "status": "error",
                "code": exc.code,
                "message": str(exc),
                "checked_at": time.time(),
            }
            store.save_connection_status(uid, status_payload)
            http_status = 400 if exc.code in ("INVALID_API_URL", "MISSING_API_URL", "MISSING_API_KEY") else 502
            if exc.status_code in (401, 403):
                http_status = exc.status_code
            return jsonify(status_payload), http_status

    @bp.route("/api/gem/drive-images", methods=["GET"])
    @require_api_user
    def api_gem_drive_images():
        """List all supported images in the logged-in user's Google Drive folder with watermark status."""
        uid = int(g.api_user["id"])
        proc, up_fn, folder_fn = _resolve_runtime_helpers()
        folder_id = folder_fn(uid)
        if not folder_id:
            return jsonify({"error": "Set your Google Drive Folder ID in Integrations first."}), 400
        user_up = up_fn(uid)
        if not getattr(user_up, "drive_ready", False):
            return jsonify({"error": "Connect your Google Drive account in Integrations first."}), 400
        try:
            images = proc.get_drive_folder_image_statuses(uid, user_up, folder_id)
            return jsonify({
                "ok": True,
                "user_id": uid,
                "folder_id": folder_id,
                "total_images": len(images),
                "images": images,
            })
        except Exception as exc:
            return jsonify({"error": f"Could not list Google Drive images: {exc}"}), 502

    @bp.route("/api/gem/process-drive-folder", methods=["POST"])
    @require_api_user
    def api_gem_process_drive_folder():
        """Remove Gemini watermarks one by one from all images in the logged-in user's Drive folder."""
        uid = int(g.api_user["id"])
        body = request.get_json(silent=True) or {}
        force = bool(body.get("force", False))

        eff = store.get_effective_config(uid)
        if not eff["enabled"]:
            return jsonify({
                "ok": False,
                "error": "Enable automatic Gemini watermark removal first.",
            }), 400
        if not eff["api_url"] or not eff["api_key"]:
            return jsonify({
                "ok": False,
                "error": "Configure your Gemini Watermark Remover API URL and API key first.",
            }), 400

        proc, up_fn, folder_fn = _resolve_runtime_helpers()
        folder_id = folder_fn(uid)
        if not folder_id:
            return jsonify({
                "ok": False,
                "error": "Set your Google Drive Folder ID in Integrations first.",
            }), 400
        user_up = up_fn(uid)
        if not getattr(user_up, "drive_ready", False):
            return jsonify({
                "ok": False,
                "error": "Connect your Google Drive account in Integrations first.",
            }), 400

        try:
            summary = proc.process_drive_folder_images_sequentially(
                uid,
                user_up,
                folder_id,
                force=force,
            )
            return jsonify(summary), 200
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Drive folder watermark removal failed: {exc}"}), 502

    return bp
