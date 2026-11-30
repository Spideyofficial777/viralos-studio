"""Flask Blueprint for the dedicated Raw Clip Fetcher page and APIs."""
import json
import threading
from pathlib import Path
from typing import Callable, Dict

from flask import Blueprint, g, jsonify, render_template, request

from .engine import (
    _parse_start_time,
    _set_running,
    _try_begin,
    fetch_segment_direct_to_drive,
    get_fetcher_config,
    is_fetch_running,
    is_youtube_url,
    run_batch_fetch_for_user,
)



def _normalize_netscape_cookies(raw_text: str) -> str:
    """Fix mobile copy-paste where tabs become spaces and ensure valid Netscape header."""
    lines = ["\n".strip()]
    out = ["# Netscape HTTP Cookie File"]
    for line in (raw_text or "").splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        if "\t" in s:
            out.append(s)
        else:
            parts = s.split()
            if len(parts) >= 7:
                out.append("\t".join(parts[:6] + [" ".join(parts[6:])]))
    return "\n".join(out) + "\n"


def create_fetcher_blueprint(db, require_login: Callable, require_api_user: Callable, get_user_uploaders: Callable, data_dir: Path) -> Blueprint:
    bp = Blueprint("fetcher", __name__)

    @bp.route("/fetcher")
    @require_login
    def fetcher_page():
        return render_template("fetcher/dashboard.html", user=g.user)

    @bp.route("/api/fetcher/config", methods=["GET", "POST"])
    @require_api_user
    def api_fetcher_config():
        uid = g.api_user["id"]
        if request.method == "GET":
            return jsonify(get_fetcher_config(db, uid, data_dir))

        d = request.get_json(silent=True) or {}
        # Validate everything before writing anything, so bad input returns 400 and saves nothing.
        try:
            int_updates: Dict[str, str] = {}
            if "fetch_daily_count" in d:
                int_updates["fetch_daily_count"] = str(max(1, min(6, int(d["fetch_daily_count"] or 3))))
            if "fetch_clip_seconds" in d:
                int_updates["fetch_clip_seconds"] = str(max(35, min(60, int(d["fetch_clip_seconds"] or 52))))
            if "fetch_morning_hour_ist" in d:
                int_updates["fetch_morning_hour_ist"] = str(max(0, min(23, int(d["fetch_morning_hour_ist"]))))
            if "fetch_evening_hour_ist" in d:
                int_updates["fetch_evening_hour_ist"] = str(max(0, min(23, int(d["fetch_evening_hour_ist"]))))
        except (TypeError, ValueError):
            return jsonify({"error": "Daily count, clip length and hours must be whole numbers."}), 400

        cleaned = []
        if isinstance(d.get("creators"), list):
            for c in d["creators"]:
                if not isinstance(c, dict):
                    continue
                name = str(c.get("name") or "").strip()
                url = str(c.get("url") or "").strip()
                if name and url:
                    if not is_youtube_url(url):
                        return jsonify({"error": f"Creator '{name}' must be a YouTube channel link."}), 400
                    cleaned.append({"name": name, "url": url, "enabled": bool(c.get("enabled", True))})

        if "auto_fetch_enabled" in d:
            db.set_setting(uid, "auto_fetch_enabled", "true" if d["auto_fetch_enabled"] else "false")
        if "raw_clips_folder_id" in d:
            db.set_setting(uid, "raw_clips_folder_id", str(d["raw_clips_folder_id"] or "").strip())
        for key, val in int_updates.items():
            db.set_setting(uid, key, val)
        if "fetch_keyword_filter" in d:
            db.set_setting(uid, "fetch_keyword_filter", str(d["fetch_keyword_filter"] or "").strip())
        if cleaned:
            db.set_setting(uid, "fetch_creators_json", json.dumps(cleaned))
        if (d.get("yt_cookies_text") or "").strip():
            cookies_path = data_dir / f"yt_cookies_{uid}.txt"
            cookies_path.write_text(_normalize_netscape_cookies(d["yt_cookies_text"]), encoding="utf-8")
        if d.get("clear_cookies"):
            cookies_path = data_dir / f"yt_cookies_{uid}.txt"
            cookies_path.unlink(missing_ok=True)

        db.log_event("fetcher.config_saved", "Updated Raw Clip Fetcher settings", user_id=uid)
        return jsonify({"ok": True, "config": get_fetcher_config(db, uid, data_dir)})

    @bp.route("/api/fetcher/upload-cookies", methods=["POST"])
    @require_api_user
    def api_upload_cookies():
        uid = g.api_user["id"]
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify({"error": "Select a cookies.txt file first."}), 400
        raw = f.read().decode("utf-8", errors="replace")
        norm = _normalize_netscape_cookies(raw)
        if len(norm.splitlines()) < 3:
            return jsonify({"error": "Invalid cookies.txt file — export using 'Get cookies.txt LOCALLY'."}), 400
        cookies_path = data_dir / f"yt_cookies_{uid}.txt"
        cookies_path.write_text(norm, encoding="utf-8")
        db.log_event("fetcher.cookies_uploaded", f"Uploaded YouTube cookies ({len(norm.splitlines()) - 1} entries)", user_id=uid)
        return jsonify({"ok": True, "entries": len(norm.splitlines()) - 1})

    @bp.route("/api/fetcher/history", methods=["GET"])
    @require_api_user
    def api_fetcher_history():
        uid = g.api_user["id"]
        return jsonify({
            "running": is_fetch_running(uid),
            "items": db.list_fetched_segments(user_id=uid, limit=50),
        })

    @bp.route("/api/fetcher/history/<int:seg_id>", methods=["DELETE"])
    @require_api_user
    def api_delete_fetcher_history(seg_id: int):
        db.delete_fetched_segment(seg_id, user_id=g.api_user["id"])
        return jsonify({"ok": True})

    @bp.route("/api/fetcher/run-now", methods=["POST"])
    @require_api_user
    def api_fetcher_run_now():
        uid = g.api_user["id"]
        if is_fetch_running(uid):
            return jsonify({"error": "A raw clip fetch is already running. Please wait."}), 409
        d = request.get_json(silent=True) or {}
        try:
            count = int(d.get("count") or 0) or None
        except (TypeError, ValueError):
            return jsonify({"error": "Count must be a whole number."}), 400
        threading.Thread(
            target=run_batch_fetch_for_user,
            args=(db, uid, get_user_uploaders, data_dir, count),
            daemon=True,
        ).start()
        return jsonify({"ok": True, "message": "Started fetching fresh 1080p segments directly to Google Drive Raw Clips!"}), 202

    @bp.route("/api/fetcher/fetch-url", methods=["POST"])
    @require_api_user
    def api_fetcher_fetch_url():
        uid = g.api_user["id"]
        d = request.get_json(silent=True) or {}
        url = (d.get("url") or "").strip()
        if not url or not is_youtube_url(url):
            return jsonify({"error": "Enter a valid YouTube video or livestream URL."}), 400
        creator = (d.get("creator") or "").strip()
        start_sec = _parse_start_time(str(d.get("start_time") or ""))
        cfg = get_fetcher_config(db, uid, data_dir)
        try:
            clip_sec = max(30, min(60, int(d.get("duration_sec") or cfg["fetch_clip_seconds"])))
        except (TypeError, ValueError):
            return jsonify({"error": "Clip length must be a whole number of seconds."}), 400
        user_up = get_user_uploaders(uid)
        if not user_up.drive_ready:
            return jsonify({"error": "Connect your Google Drive account in Integrations first."}), 400
        if not cfg["raw_clips_folder_id"]:
            return jsonify({"error": "Set your Raw Clips Google Drive Folder ID first."}), 400
        # Share the per-user lock with the batch runner so the zero-duplicate check cannot race.
        if not _try_begin(uid):
            return jsonify({"error": "A raw clip fetch is already running. Please wait."}), 409
        try:
            res = fetch_segment_direct_to_drive(
                db=db,
                uid=uid,
                user_up=user_up,
                data_dir=data_dir,
                video_url=url,
                creator_name=creator,
                raw_folder_id=cfg["raw_clips_folder_id"],
                start_sec=start_sec,
                clip_sec=clip_sec,
            )
            return jsonify(res)
        except Exception as exc:
            return jsonify({"error": str(exc)}), 400
        finally:
            _set_running(uid, False)

    return bp
