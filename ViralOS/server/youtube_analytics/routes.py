"""Dedicated Flask Blueprint for YouTube Shorts Analytics (url_prefix='/youtube-analytics')."""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Dict

from flask import Blueprint, Response, g, jsonify, render_template, request

from ViralOS.server.youtube_analytics.service import YouTubeAnalyticsService


def _extract_filters() -> Dict[str, str]:
    keys = (
        "channel_handle",
        "content_pillar",
        "status",
        "category",
        "visual_theme",
        "thumbnail_style",
        "hook_type",
        "upload_slot",
        "date_from",
        "date_to",
        "q",
    )
    return {k: (request.args.get(k) or "").strip() for k in keys if (request.args.get(k) or "").strip()}


def create_youtube_analytics_blueprint(
    yt_analytics_service: YouTubeAnalyticsService,
    login_required: Callable,
    api_auth_required: Callable,
    get_user_uploaders: Callable,
) -> Blueprint:
    bp = Blueprint("youtube_analytics", __name__, url_prefix="/youtube-analytics")

    def _uid() -> int:
        u = getattr(g, "api_user", None) or getattr(g, "user", None)
        return int(u["id"])

    @bp.route("/")
    @bp.route("")
    @login_required
    def dashboard():
        options = yt_analytics_service.get_filter_options(_uid())
        return render_template("analytics/youtube_dashboard.html", filter_options=options)

    @bp.route("/api/videos", methods=["GET"])
    @api_auth_required
    def api_list_videos():
        filters = _extract_filters()
        sort_by = (request.args.get("sort_by") or "created_at").strip()
        sort_dir = (request.args.get("sort_dir") or "desc").strip()
        videos = yt_analytics_service.list_videos(_uid(), filters=filters, sort_by=sort_by, sort_dir=sort_dir)
        kpis = yt_analytics_service.compute_kpis(videos)
        breakdowns = yt_analytics_service.compute_breakdowns(videos)
        options = yt_analytics_service.get_filter_options(_uid())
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
        rec = yt_analytics_service.create_manual_video(_uid(), payload)
        return jsonify({"ok": True, "video": rec}), 201

    @bp.route("/api/videos/<video_id>", methods=["GET"])
    @api_auth_required
    def api_get_video(video_id: str):
        rec = yt_analytics_service.get_video(_uid(), video_id)
        if not rec:
            return jsonify({"ok": False, "error": "YouTube analytics record not found."}), 404
        return jsonify({"ok": True, "video": rec})

    @bp.route("/api/videos/<video_id>", methods=["PATCH", "PUT"])
    @api_auth_required
    def api_update_video(video_id: str):
        payload = request.get_json(silent=True) or {}
        rec = yt_analytics_service.update_video(_uid(), video_id, payload)
        if not rec:
            return jsonify({"ok": False, "error": "YouTube analytics record not found."}), 404
        return jsonify({"ok": True, "video": rec})

    @bp.route("/api/videos/<video_id>", methods=["DELETE"])
    @api_auth_required
    def api_delete_video(video_id: str):
        deleted = yt_analytics_service.delete_video(_uid(), video_id)
        if not deleted:
            return jsonify({"ok": False, "error": "YouTube analytics record not found."}), 404
        return jsonify({"ok": True})

    @bp.route("/sync-youtube", methods=["POST"])
    @api_auth_required
    def sync_youtube():
        payload = request.get_json(silent=True) or {}
        video_ids = payload.get("video_ids")
        if isinstance(video_ids, str):
            video_ids = [video_ids]
        uploader = get_user_uploaders(_uid())
        result = yt_analytics_service.sync_youtube_stats(
            _uid(),
            uploader,
            video_ids=video_ids if isinstance(video_ids, list) else None,
        )
        return jsonify(result), (200 if result.get("ok") else 400)

    @bp.route("/export/csv", methods=["GET"])
    @api_auth_required
    def export_csv():
        raw = yt_analytics_service.export_videos_csv(_uid(), filters=_extract_filters())
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="viralos_youtube_analytics_{stamp}.csv"'},
        )

    @bp.route("/export/themes-csv", methods=["GET"])
    @api_auth_required
    def export_themes_csv():
        raw = yt_analytics_service.export_themes_csv(_uid(), filters=_extract_filters())
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        return Response(
            raw,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="viralos_youtube_themes_{stamp}.csv"'},
        )

    @bp.route("/api/summary.json", methods=["GET"])
    @api_auth_required
    def api_summary_json():
        return jsonify(yt_analytics_service.build_summary_json(_uid(), filters=_extract_filters()))

    @bp.route("/export/ai-brief", methods=["GET"])
    @api_auth_required
    def export_ai_brief():
        filters = _extract_filters()
        fmt = (request.args.get("format") or "markdown").strip().lower()
        if fmt == "json":
            return jsonify(yt_analytics_service.build_summary_json(_uid(), filters=filters))
        md = yt_analytics_service.build_ai_brief_markdown(_uid(), filters=filters)
        return Response(md, mimetype="text/markdown; charset=utf-8")

    return bp
