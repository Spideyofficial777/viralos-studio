"""Flask Blueprint for ViralOS Growth & Health Hub."""
from __future__ import annotations

from flask import Blueprint, g, jsonify, render_template, request


def create_growth_blueprint(growth_service, db, require_api_user, login_required):
    bp = Blueprint("growth", __name__)

    @bp.route("/growth")
    @login_required
    def growth_page():
        return render_template("growth/dashboard.html", user=g.user)

    @bp.route("/api/growth/overview", methods=["GET"])
    @require_api_user
    def api_growth_overview():
        uid = g.api_user["id"]
        return jsonify({
            "settings": growth_service.get_settings(uid),
            "health": growth_service.get_health_report(uid),
            "peak_slots": growth_service.recommend_peak_slots(uid),
            "hook_insights": growth_service.compute_hook_insights(uid),
            "crosspost_candidates": growth_service.find_crosspost_candidates(uid),
            "evergreen_candidates": growth_service.find_evergreen_repost_candidates(uid),
        })

    @bp.route("/api/growth/health", methods=["GET"])
    @require_api_user
    def api_growth_health():
        return jsonify(growth_service.get_health_report(g.api_user["id"]))

    @bp.route("/api/growth/disk-clean", methods=["POST"])
    @require_api_user
    def api_growth_disk_clean():
        uid = g.api_user["id"]
        limit_mb = growth_service.get_settings(uid)["disk_limit_mb"]
        res = growth_service.storage_cleaner.run_disk_guard(limit_mb=limit_mb, force=True)
        db.log_event(
            "growth.disk_clean_manual",
            f"Manual disk cleanup: {res['before']['used_mb']} MB -> {res['after']['used_mb']} MB",
            user_id=uid,
        )
        return jsonify(res)

    @bp.route("/api/growth/peak-slots", methods=["GET"])
    @require_api_user
    def api_growth_peak_slots():
        return jsonify(growth_service.recommend_peak_slots(g.api_user["id"]))

    @bp.route("/api/growth/hook-insights", methods=["GET"])
    @require_api_user
    def api_growth_hook_insights():
        return jsonify(growth_service.compute_hook_insights(g.api_user["id"]))

    @bp.route("/api/growth/winners", methods=["GET"])
    @require_api_user
    def api_growth_winners():
        uid = g.api_user["id"]
        min_age = int(request.args.get("min_age_days", 30) or 30)
        return jsonify({
            "crosspost_candidates": growth_service.find_crosspost_candidates(uid),
            "evergreen_candidates": growth_service.find_evergreen_repost_candidates(uid, min_age_days=min_age),
        })

    @bp.route("/api/growth/repost/<job_id>", methods=["POST"])
    @require_api_user
    def api_growth_repost(job_id: str):
        uid = g.api_user["id"]
        data = request.get_json(silent=True) or {}
        try:
            res = growth_service.trigger_evergreen_repost(
                uid,
                job_id,
                new_title=data.get("title"),
                new_ig_caption=data.get("ig_caption"),
                platforms=data.get("platforms"),
            )
            return jsonify(res)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/api/growth/crosspost-winners", methods=["POST"])
    @require_api_user
    def api_growth_crosspost_winners():
        uid = g.api_user["id"]
        data = request.get_json(silent=True) or {}
        max_n = max(1, min(5, int(data.get("max_per_run", 2) or 2)))
        return jsonify(growth_service.run_auto_crosspost_winners(uid, max_per_run=max_n))

    @bp.route("/api/growth/send-digest", methods=["POST"])
    @require_api_user
    def api_growth_send_digest():
        uid = g.api_user["id"]
        res = growth_service.maybe_send_daily_digest(uid, force=True)
        status_code = 200 if res.get("sent") else 400
        return jsonify(res), status_code

    @bp.route("/api/growth/settings", methods=["POST"])
    @require_api_user
    def api_growth_settings():
        uid = g.api_user["id"]
        data = request.get_json(silent=True) or {}
        updated = growth_service.save_settings(uid, data)
        return jsonify({"status": "saved", "settings": updated})

    return bp
