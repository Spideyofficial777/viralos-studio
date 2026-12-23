"""Flask Blueprint for Zero-Touch Auto-Campaigns Dashboard, Click Tracking (/c/), Funnel Analytics, Per-Account Settings API, and /webhooks/instagram."""
from __future__ import annotations

import sqlite3

from typing import Any, Callable, Dict, List, Optional

from flask import Blueprint, Response, g, jsonify, redirect, render_template, request

from config import cfg
from ViralOS.server.campaigns.models import CampaignStore
from ViralOS.server.campaigns.service import CampaignService, clean_url, strip_raw_urls
from ViralOS.server.campaigns.webhook import (
    process_instagram_webhook_payload,
    verify_meta_post_signature,
    verify_meta_webhook_challenge,
)


def create_campaigns_blueprint(
    store: CampaignStore,
    service: CampaignService,
    ig_store: Any,
    require_login: Callable,
    require_api_user: Callable,
    get_public_base_url: Callable[[int], str],
) -> Blueprint:
    bp = Blueprint("campaigns", __name__)

    def _user_ig_accounts(uid: int) -> List[Dict[str, Any]]:
        if ig_store is None:
            return []
        try:
            accs = ig_store.list_accounts(int(uid), include_token=False)
            return [
                {
                    "id": a.get("id"),
                    "instagram_id": str(a.get("instagram_id") or ""),
                    "username": str(a.get("username") or "").lstrip("@"),
                    "name": a.get("name") or "",
                    "profile_picture_url": a.get("profile_picture_url") or "",
                    "is_active": bool(a.get("is_active")),
                }
                for a in accs
            ]
        except Exception:
            return []

    def _resolve_scoped_ig_account(uid: int, requested_acct_id: Optional[str]) -> Dict[str, Any]:
        """Strictly verify requested ig_account_id belongs to uid (prevent cross-user or cross-account leakage)."""
        accs = _user_ig_accounts(uid)
        req_id = str(requested_acct_id or "").strip()
        if req_id:
            for a in accs:
                if a["instagram_id"] == req_id:
                    return {"ok": True, "account": a, "accounts": accs}
            return {"ok": False, "error": "Instagram account does not belong to your ViralOS login.", "accounts": accs}

        # Default to user's active connected IG account (or empty string if none connected yet)
        active = next((a for a in accs if a["is_active"]), accs[0] if accs else None)
        return {
            "ok": True,
            "account": active or {"instagram_id": "", "username": "", "name": "", "profile_picture_url": ""},
            "accounts": accs,
        }

    # ------------------------------------------------------------------
    # Public Tracked Shortlink Redirect (/c/<click_token>)
    # ------------------------------------------------------------------
    @bp.route("/c/<click_token>", methods=["GET"])
    def tracked_click_redirect(click_token: str):
        res = service.record_tracked_click(
            click_token=click_token,
            referrer=request.referrer or "",
            user_agent=request.headers.get("User-Agent", ""),
            remote_addr=(request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or ""),
        )
        if not res:
            return jsonify({"error": "Link not found or expired."}), 404
        resp = redirect(res["destination_url"], code=302)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    # ------------------------------------------------------------------
    # Dashboard Page (/campaigns)
    # ------------------------------------------------------------------
    @bp.route("/campaigns")
    @require_login
    def campaigns_page():
        uid = int(g.user["id"])
        req_acct = request.args.get("ig_account_id", "").strip()
        scoped = _resolve_scoped_ig_account(uid, req_acct or None)
        if not scoped["ok"]:
            scoped = _resolve_scoped_ig_account(uid, None)
        active_acct = scoped["account"]
        acct_id = active_acct["instagram_id"]
        settings = store.get_settings(uid, acct_id, default_verify_token=cfg.WEBHOOK_VERIFY_TOKEN)
        base_url = (get_public_base_url(uid) or "").rstrip("/")
        webhook_url = f"{base_url}/webhooks/instagram" if base_url else "/webhooks/instagram"
        return render_template(
            "campaigns/dashboard.html",
            accounts=scoped["accounts"],
            active_account=active_acct,
            settings=settings,
            webhook_url=webhook_url,
        )

    # ------------------------------------------------------------------
    # Campaigns REST API (Strictly Isolated per User + IG Account)
    # ------------------------------------------------------------------
    @bp.route("/campaigns/api/list", methods=["GET"])
    @require_api_user
    def api_list_campaigns():
        uid = int(g.api_user["id"])
        req_acct = request.args.get("ig_account_id")
        scoped = _resolve_scoped_ig_account(uid, req_acct if req_acct else None)
        if not scoped["ok"]:
            return jsonify({"error": scoped["error"]}), 403
        acct_id = scoped["account"]["instagram_id"]
        settings = store.get_settings(uid, acct_id, default_verify_token=cfg.WEBHOOK_VERIFY_TOKEN)
        items = store.list_campaigns(uid, ig_account_id=acct_id)

        dms_completed = sum(c["stats"]["completed"] for c in items)
        unique_clicks = sum(c["stats"]["unique_clicks"] for c in items)
        total_clicks = sum(c["stats"]["total_clicks"] for c in items)
        est_revenue = round(sum(c["stats"]["estimated_revenue"] for c in items), 2)

        totals = {
            "total": len(items),
            "live": sum(1 for c in items if c["status"] == "LIVE"),
            "waiting": sum(1 for c in items if c["status"] == "WAITING_THRESHOLD"),
            "paused": sum(1 for c in items if c["status"] == "PAUSED"),
            "dms_completed": dms_completed,
            "follow_conversions": sum(c["stats"]["follow_conversions"] for c in items),
            "buffered": sum(c["stats"]["buffered"] for c in items),
            "unique_clicks": unique_clicks,
            "total_clicks": total_clicks,
            "ctr_pct": round((unique_clicks / dms_completed) * 100.0, 1) if dms_completed > 0 else 0.0,
            "estimated_revenue": est_revenue,
            "currency": settings["currency"],
        }
        return jsonify({
            "campaigns": items,
            "totals": totals,
            "active_account": scoped["account"],
            "accounts": scoped["accounts"],
        })

    @bp.route("/campaigns/api/funnel", methods=["GET"])
    @require_api_user
    def api_funnel_analytics():
        uid = int(g.api_user["id"])
        req_acct = request.args.get("ig_account_id")
        scoped = _resolve_scoped_ig_account(uid, req_acct if req_acct else None)
        if not scoped["ok"]:
            return jsonify({"error": scoped["error"]}), 403
        try:
            days = int(request.args.get("days") or 14)
        except ValueError:
            days = 14
        acct_id = scoped["account"]["instagram_id"]
        analytics = store.get_funnel_analytics(uid, acct_id, days=days)
        return jsonify({
            "funnel": analytics,
            "active_account": scoped["account"],
        })

    @bp.route("/campaigns/api/media", methods=["GET"])
    @require_api_user
    def api_list_ig_media():
        uid = int(g.api_user["id"])
        req_acct = request.args.get("ig_account_id")
        scoped = _resolve_scoped_ig_account(uid, req_acct if req_acct else None)
        if not scoped["ok"]:
            return jsonify({"error": scoped["error"]}), 403
        try:
            limit = max(1, min(int(request.args.get("limit") or 30), 50))
        except ValueError:
            limit = 30
        acct = scoped["account"]
        res = service.list_account_media(uid, acct["instagram_id"], limit=limit)
        if res.get("error"):
            return jsonify({"error": res["error"], "media": []}), 400
        return jsonify({
            "media": res.get("media") or [],
            "active_account": acct,
            "api_host": res.get("api_host") or "",
        })

    @bp.route("/campaigns/api/create", methods=["POST"])
    @require_api_user
    def api_create_campaign():
        uid = int(g.api_user["id"])
        data = request.get_json(silent=True) or {}
        scoped = _resolve_scoped_ig_account(uid, data.get("ig_account_id"))
        if not scoped["ok"]:
            return jsonify({"error": scoped["error"]}), 403

        media_id = str(data.get("media_id") or "").strip()
        any_comment_dm = bool(data.get("any_comment_dm", False))
        keyword = str(data.get("comment_keyword") or "").strip()
        if any_comment_dm and not keyword:
            keyword = "*"
        source_url = clean_url(data.get("source_url") or "")
        if not media_id:
            return jsonify({"error": "media_id is required."}), 400
        if not keyword and not any_comment_dm:
            return jsonify({"error": "comment_keyword is required unless DM on Every Comment is enabled."}), 400
        if not source_url:
            return jsonify({"error": "source_url is required."}), 400

        acct = scoped["account"]
        settings = store.get_settings(uid, acct["instagram_id"])
        threshold = int(
            data["auto_live_threshold"]
            if data.get("auto_live_threshold") is not None
            else settings["auto_live_threshold"]
        )
        replies = data.get("public_replies")
        if not replies:
            replies = settings["default_public_replies"]

        camp = store.create_campaign(
            {
                "user_id": uid,
                "ig_account_id": acct["instagram_id"],
                "ig_username": acct["username"],
                "media_id": media_id,
                "post_title": str(data.get("post_title") or f"Reel {media_id[-6:]}").strip(),
                "comment_keyword": keyword,
                "any_comment_dm": any_comment_dm,
                "source_url": source_url,
                "dm_message": strip_raw_urls(
                    data.get("dm_message") or "Hey! Here is your link. Tap the button below to open it."
                ),
                "dm_button_title": str(data.get("dm_button_title") or settings["dm_button_title"]).strip()[:20],
                "public_replies": replies,
                "follow_required": bool(data["follow_required"]) if "follow_required" in data else settings["follow_required"],
                "opening_dm_enabled": bool(data["opening_dm_enabled"]) if "opening_dm_enabled" in data else settings["opening_dm_enabled"],
                "opening_dm_text": str(data.get("opening_dm_text") or settings["opening_dm_text"]).strip(),
                "opening_dm_button": str(data.get("opening_dm_button") or settings["opening_dm_button"]).strip()[:20],
                "opening_dm_fallback_minutes": int(data.get("opening_dm_fallback_minutes") or settings["opening_dm_fallback_minutes"]),
                "auto_live_threshold": max(0, threshold),
                "click_tracking_enabled": bool(data["click_tracking_enabled"]) if "click_tracking_enabled" in data else settings["click_tracking_enabled"],
                "revenue_per_click": float(data["revenue_per_click"]) if data.get("revenue_per_click") is not None else settings["default_revenue_per_click"],
                "manual_revenue": float(data.get("manual_revenue") or 0.0),
                "status": "LIVE" if threshold == 0 else "WAITING_THRESHOLD",
            }
        )
        service.sync_preexisting_comments_on_create(camp)
        camp = store.get_campaign(camp["id"], user_id=uid) or camp
        camp["stats"] = store.get_campaign_stats(camp["id"], campaign=camp)
        return jsonify({"campaign": camp}), 201

    @bp.route("/campaigns/api/<int:campaign_id>", methods=["PUT", "PATCH"])
    @require_api_user
    def api_update_campaign(campaign_id: int):
        uid = int(g.api_user["id"])
        data = request.get_json(silent=True) or {}
        if "source_url" in data:
            data["source_url"] = clean_url(data["source_url"])
        if "dm_message" in data:
            data["dm_message"] = strip_raw_urls(data["dm_message"])
        if data.get("any_comment_dm") and "comment_keyword" in data and not str(data.get("comment_keyword") or "").strip():
            data["comment_keyword"] = "*"
        try:
            updated = store.update_campaign(campaign_id, uid, data)
        except sqlite3.IntegrityError:
            return jsonify({"error": "Another campaign is already linked to that Reel Media ID."}), 409
        if not updated:
            return jsonify({"error": "Campaign not found."}), 404
        updated["stats"] = store.get_campaign_stats(updated["id"], campaign=updated)
        return jsonify({"campaign": updated})

    @bp.route("/campaigns/api/<int:campaign_id>/revenue", methods=["POST"])
    @require_api_user
    def api_update_campaign_revenue(campaign_id: int):
        uid = int(g.api_user["id"])
        data = request.get_json(silent=True) or {}
        updates: Dict[str, Any] = {}
        for field in ("revenue_per_click", "manual_revenue", "add_manual_revenue"):
            if field in data and data[field] is not None and data[field] != "":
                try:
                    updates[field] = float(data[field])
                except (TypeError, ValueError):
                    return jsonify({"error": f"Invalid numeric value for {field}."}), 400
        if not updates:
            return jsonify({"error": "Provide revenue_per_click, manual_revenue, or add_manual_revenue."}), 400
        updated = store.update_campaign(campaign_id, uid, updates)
        if not updated:
            return jsonify({"error": "Campaign not found."}), 404
        updated["stats"] = store.get_campaign_stats(updated["id"], campaign=updated)
        return jsonify({"campaign": updated})

    @bp.route("/campaigns/api/<int:campaign_id>/go-live", methods=["POST"])
    @require_api_user
    def api_go_live_now(campaign_id: int):
        uid = int(g.api_user["id"])
        updated = service.go_live_now(uid, campaign_id)
        if not updated:
            return jsonify({"error": "Campaign not found."}), 404
        return jsonify({"campaign": updated})

    @bp.route("/campaigns/api/<int:campaign_id>/rewind", methods=["POST"])
    @require_api_user
    def api_rewind_campaign(campaign_id: int):
        uid = int(g.api_user["id"])
        data = request.get_json(silent=True) or {}
        try:
            limit = max(1, min(int(data.get("limit") or 100), 200))
        except (TypeError, ValueError):
            limit = 100
        try:
            max_sends = max(1, min(int(data.get("max_sends") or 50), 100))
        except (TypeError, ValueError):
            max_sends = 50
        res = service.rewind_campaign(uid, campaign_id, limit=limit, max_sends=max_sends)
        if res is None:
            return jsonify({"error": "Campaign not found."}), 404
        if res.get("error"):
            return jsonify({"error": res["error"], "rewind": res.get("rewind")}), 400
        return jsonify(res)

    @bp.route("/campaigns/api/<int:campaign_id>/pause", methods=["POST"])
    @require_api_user
    def api_pause_campaign(campaign_id: int):
        uid = int(g.api_user["id"])
        updated = store.update_campaign(campaign_id, uid, {"status": "PAUSED"})
        if not updated:
            return jsonify({"error": "Campaign not found."}), 404
        updated["stats"] = store.get_campaign_stats(updated["id"], campaign=updated)
        return jsonify({"campaign": updated})

    @bp.route("/campaigns/api/<int:campaign_id>/resume", methods=["POST"])
    @require_api_user
    def api_resume_campaign(campaign_id: int):
        uid = int(g.api_user["id"])
        camp = store.get_campaign(campaign_id, user_id=uid)
        if not camp:
            return jsonify({"error": "Campaign not found."}), 404
        next_status = (
            "LIVE"
            if (camp.get("went_live_at") or camp["current_comment_count"] >= camp["auto_live_threshold"])
            else "WAITING_THRESHOLD"
        )
        updated = store.update_campaign(campaign_id, uid, {"status": next_status})
        if updated and next_status == "LIVE":
            service.backfill_buffered_comments(updated["id"])
        if updated:
            updated["stats"] = store.get_campaign_stats(updated["id"], campaign=updated)
        return jsonify({"campaign": updated})

    @bp.route("/campaigns/api/<int:campaign_id>", methods=["DELETE"])
    @require_api_user
    def api_delete_campaign(campaign_id: int):
        uid = int(g.api_user["id"])
        if not store.delete_campaign(campaign_id, uid):
            return jsonify({"error": "Campaign not found."}), 404
        return jsonify({"deleted": True, "id": campaign_id})

    # ------------------------------------------------------------------
    # Per-User & Per-IG-Account Isolated Campaign Settings API
    # ------------------------------------------------------------------
    @bp.route("/campaigns/api/settings", methods=["GET", "POST"])
    @require_api_user
    def api_campaign_settings():
        uid = int(g.api_user["id"])
        req_acct = (
            request.args.get("ig_account_id")
            if request.method == "GET"
            else (request.get_json(silent=True) or {}).get("ig_account_id")
        )
        scoped = _resolve_scoped_ig_account(uid, req_acct if req_acct else None)
        if not scoped["ok"]:
            return jsonify({"error": scoped["error"]}), 403

        acct_id = scoped["account"]["instagram_id"]
        base_url = (get_public_base_url(uid) or "").rstrip("/")
        webhook_url = f"{base_url}/webhooks/instagram" if base_url else "/webhooks/instagram"

        if request.method == "GET":
            settings = store.get_settings(uid, acct_id, default_verify_token=cfg.WEBHOOK_VERIFY_TOKEN)
            return jsonify({
                "settings": settings,
                "active_account": scoped["account"],
                "webhook_url": webhook_url,
            })

        payload = request.get_json(silent=True) or {}
        updated = store.update_settings(uid, acct_id, payload)
        return jsonify({
            "settings": updated,
            "active_account": scoped["account"],
            "webhook_url": webhook_url,
        })

    # ------------------------------------------------------------------
    # Instagram Webhook Endpoint (/webhooks/instagram)
    # ------------------------------------------------------------------
    @bp.route("/webhooks/instagram", methods=["GET", "POST"])
    def instagram_webhook():
        if request.method == "GET":
            ok, out = verify_meta_webhook_challenge(
                store=store,
                mode=request.args.get("hub.mode", ""),
                verify_token=request.args.get("hub.verify_token", ""),
                challenge=request.args.get("hub.challenge", ""),
            )
            if ok:
                return Response(out, status=200, mimetype="text/plain")
            return jsonify({"error": out}), 403

        raw_body = request.get_data(cache=True)
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        if not verify_meta_post_signature(raw_body, sig_header):
            return jsonify({"error": "Invalid X-Hub-Signature-256 signature."}), 403

        body = request.get_json(silent=True) or {}
        result = process_instagram_webhook_payload(service, body)
        return jsonify(result), 200

    return bp
