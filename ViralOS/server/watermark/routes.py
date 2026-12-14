"""Flask blueprint exposing Gemini Watermark Remover UI & proxy API routes."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from flask import Blueprint, Response, jsonify, render_template, request, url_for
from werkzeug.utils import secure_filename

from ViralOS.server.services.watermark_client import (
    GeminiWatermarkClient,
    GeminiWatermarkClientError,
    RESULT_TOKEN_RE,
)

ALLOWED_MIME_TYPES = {"image/png", "image/jpeg", "image/webp"}
EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_BATCH_FILES = 10


def _resolve_mime(filename: str, provided_mime: str | None) -> str | None:
    mime = (provided_mime or "").split(";")[0].strip().lower()
    if mime in ALLOWED_MIME_TYPES:
        return mime
    ext = Path(filename or "").suffix.lower()
    return EXT_TO_MIME.get(ext)


def create_watermark_blueprint(
    require_login: Callable,
    require_api_user: Callable,
    client: GeminiWatermarkClient | None = None,
) -> Blueprint:
    bp = Blueprint("watermark", __name__)
    wm_client = client or GeminiWatermarkClient()

    @bp.route("/watermark-remover", methods=["GET"])
    @require_login
    def watermark_page():
        return render_template(
            "studio/watermark_remover.html",
            wm_configured=wm_client.is_configured(),
        )

    @bp.route("/api/watermark/status", methods=["GET"])
    @require_api_user
    def api_watermark_status():
        return jsonify(wm_client.get_status())

    @bp.route("/api/watermark/remove", methods=["POST"])
    @require_api_user
    def api_watermark_remove():
        uploaded = request.files.get("image")
        if not uploaded or not uploaded.filename:
            return jsonify({"error": "Please upload an image file (PNG, JPEG, or WebP)."}), 400

        safe_name = secure_filename(uploaded.filename) or "image.png"
        mime_type = _resolve_mime(safe_name, uploaded.mimetype)
        if not mime_type:
            return jsonify({"error": "Unsupported file type. Only PNG, JPEG, and WebP are supported."}), 415

        image_bytes = uploaded.read()
        if not image_bytes:
            return jsonify({"error": "Uploaded image file is empty."}), 400
        if len(image_bytes) > MAX_UPLOAD_BYTES:
            return jsonify({"error": "Image exceeds the 15 MB upload limit."}), 413

        try:
            result = wm_client.remove_watermark(
                image_bytes=image_bytes,
                filename=safe_name,
                mime_type=mime_type,
            )
        except GeminiWatermarkClientError as exc:
            status = exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 502
            return jsonify({"error": str(exc), "code": exc.code, "requestId": exc.request_id}), status

        stem, ext = os.path.splitext(safe_name)
        out_ext = ".jpg" if result.content_type == "image/jpeg" else ".webp" if result.content_type == "image/webp" else ".png"
        out_name = f"{stem or 'image'}_clean{out_ext}"

        headers = {
            "Content-Disposition": f'inline; filename="{out_name}"',
            "Cache-Control": "private, no-store",
            "X-GWR-Watermark-Detected": "true" if result.watermark_detected else "false",
            "X-GWR-Watermark-Removed": "true" if result.watermark_removed else "false",
        }
        if result.skip_reason:
            headers["X-GWR-Skip-Reason"] = result.skip_reason
        if result.processing_ms is not None:
            headers["X-GWR-Processing-Ms"] = str(result.processing_ms)
        if result.request_id:
            headers["X-GWR-Request-Id"] = result.request_id

        return Response(result.image_bytes, status=200, mimetype=result.content_type, headers=headers)

    @bp.route("/api/watermark/remove/batch", methods=["POST"])
    @require_api_user
    def api_watermark_remove_batch():
        uploaded_list = request.files.getlist("images")
        if not uploaded_list:
            return jsonify({"error": "Please upload one or more images using field 'images'."}), 400
        if len(uploaded_list) > MAX_BATCH_FILES:
            return jsonify({"error": f"Maximum {MAX_BATCH_FILES} images allowed per batch."}), 400

        payload_files = []
        for f in uploaded_list:
            safe_name = secure_filename(f.filename or "image.png") or "image.png"
            mime_type = _resolve_mime(safe_name, f.mimetype)
            if not mime_type:
                return jsonify({"error": f"Unsupported file type for '{safe_name}'. Use PNG, JPEG, or WebP."}), 415
            raw = f.read()
            if not raw:
                return jsonify({"error": f"File '{safe_name}' is empty."}), 400
            if len(raw) > MAX_UPLOAD_BYTES:
                return jsonify({"error": f"File '{safe_name}' exceeds the 15 MB limit."}), 413
            payload_files.append((safe_name, raw, mime_type))

        try:
            batch_res = wm_client.remove_watermark_batch(payload_files)
        except GeminiWatermarkClientError as exc:
            status = exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 502
            return jsonify({"error": str(exc), "code": exc.code, "requestId": exc.request_id}), status

        # Rewrite remote resultUrl to ViralOS authenticated proxy URL so API key stays server-side.
        for item in batch_res.get("results", []):
            remote_url = item.get("resultUrl") or ""
            token = remote_url.rstrip("/").split("/")[-1] if remote_url else ""
            if RESULT_TOKEN_RE.match(token):
                item["downloadUrl"] = url_for("watermark.api_watermark_download", token=token)
            item.pop("resultUrl", None)

        return jsonify(batch_res), 200

    @bp.route("/api/watermark/results/<token>", methods=["GET"])
    @require_api_user
    def api_watermark_download(token: str):
        try:
            data, content_type = wm_client.download_result(token)
        except GeminiWatermarkClientError as exc:
            status = exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 502
            return jsonify({"error": str(exc), "code": exc.code}), status

        ext = ".jpg" if content_type == "image/jpeg" else ".webp" if content_type == "image/webp" else ".png"
        return Response(
            data,
            status=200,
            mimetype=content_type,
            headers={
                "Content-Disposition": f'attachment; filename="viralos_clean{ext}"',
                "Cache-Control": "private, no-store",
            },
        )

    return bp
