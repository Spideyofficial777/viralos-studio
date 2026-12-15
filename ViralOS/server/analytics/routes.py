"""Flask Blueprint for ViralOS Analytics Dashboard, Live IG Insights Sync, and AI-Ready Exports."""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Dict

from flask import Blueprint, Response, g, jsonify, render_template, request

from ViralOS.server.analytics.service import AnalyticsService


def _extract_filters() -> Dict[str, str]:
    keys = (
        "channel_handle",
        "content_pillar",
        "status",
        "category",
        "visual_theme",
        "cover_style",
        "hook_type",
        "upload_slot",
        "date_from",
        "date_to",
        "q",
    )
    return {k: (request.args.get(k) or "").strip() for k in keys if (request.args.get(k) or "").strip()}


def create_analytics_blueprint(
    analytics_service: AnalyticsService,
    login_required: Callable,
    api_auth_required: Callable,
    get_user_uploaders: Callable,
) -> Blueprint:
    def _uid() -> int:
        u = getattr(g, "api_user", None) or getattr(g, "user", None)
        return int(u["id"])

    bp = Blueprint("analytics", __name__, url_prefix="/analytics")

    @bp.route("/")
    @bp.route("")
    @login_required
    def dashboard():
        options = analytics_service.get_filter_options(_uid())
        return render_template("analytics/dashboard.html", filter_options=options)

    @bp.route("/api/videos", methods=["GET"])
    @api_auth_required
    def api_list_videos():
        filters = _extract_filters()
        sort_by = (request.args.get("sort_by") or "created_at").strip()
        sort_dir = (request.args.get("sort_dir") or "desc").strip()
        videos = analytics_service.list_videos(_uid(), filters=filters, sort_by=sort_by, sort_dir=sort_dir)
        kpis = analytics_service.compute_kpis(videos)
        breakdowns = analytics_service.compute_breakdowns(videos)
        options = analytics_service.get_filter_options(_uid())
        return jsonify({
            "ok": True,
            "videos": videos,
            "kpis": kpis,
            "breakdowns": breakdowns,
            "filter_options": options,
        })

    @bp.route("/api/videos", methods=["POST"])
    @api_auth_required
    def api_create_video():
        payload = request.get_json(silent=True) or {}
        if not (payload.get("title") or "").strip():
            return jsonify({"ok": False, "error": "Title is required."}), 400
        rec = analytics_service.create_manual_video(_uid(), payload)
        return jsonify({"ok": True, "video": rec}), 201

    @bp.route("/api/videos/<video_id>", methods=["GET"])
    @api_auth_required
    def api_get_video(video_id: str):
        rec = analytics_service.get_video(_uid(), video_id)
        if not rec:
            return jsonify({"ok": False, "error": "Video analytics record not found."}), 404
        return jsonify({"ok": True, "video": rec})

    @bp.route("/api/videos/<video_id>", methods=["PATCH", "PUT"])
    @api_auth_required
    def api_update_video(video_id: str):
        payload = request.get_json(silent=True) or {}
        rec = analytics_service.update_video(_uid(), video_id, payload)
        if not rec:
            return jsonify({"ok": False, "error": "Video analytics record not found."}), 404
        return jsonify({"ok": True, "video": rec})

    @bp.route("/api/videos/<video_id>", methods=["DELETE"])
    @api_auth_required
    def api_delete_video(video_id: str):
        deleted = analytics_service.delete_video(_uid(), video_id)
        if not deleted:
            return jsonify({"ok": False, "error": "Video analytics record not found."}), 404
        return jsonify({"ok": True})

    @bp.route("/sync-instagram", methods=["POST"])
    @api_auth_required
    def sync_instagram():
        payload = request.get_json(silent=True) or {}
        video_ids = payload.get("video_ids")
        if isinstance(video_ids, str):
            video_ids = [video_ids]
        uploader = get_user_uploaders(_uid())
        result = analytics_service.sync_instagram_insights(
            _uid(),
            uploader,
            video_ids=video_ids if isinstance(video_ids, list) else None,
        )
        status_code = 200 if result.get("ok") else 400
        return jsonify(result), status_code

    @bp.route("/export/csv", methods=["GET"])
    @api_auth_required
    def export_csv():
        filters = _extract_filters()
        raw = analytics_service.export_videos_csv(_uid(), filters=filters)
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="viralos_analytics_{stamp}.csv"'},
        )

    @bp.route("/export/themes-csv", methods=["GET"])
    @api_auth_required
    def export_themes_csv():
        filters = _extract_filters()
        raw = analytics_service.export_themes_csv(_uid(), filters=filters)
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="viralos_themes_{stamp}.csv"'},
        )

    @bp.route("/api/summary.json", methods=["GET"])
    @api_auth_required
    def api_summary_json():
        filters = _extract_filters()
        return jsonify(analytics_service.build_summary_json(_uid(), filters=filters))

    @bp.route("/export/ai-brief", methods=["GET"])
    @api_auth_required
    def export_ai_brief():
        filters = _extract_filters()
        fmt = (request.args.get("format") or "markdown").strip().lower()
        if fmt == "json":
            return jsonify(analytics_service.build_summary_json(_uid(), filters=filters))
        md = analytics_service.build_ai_brief_markdown(_uid(), filters=filters)
        return Response(md, mimetype="text/markdown; charset=utf-8")

    return bp
