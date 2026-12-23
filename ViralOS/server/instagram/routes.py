"""Flask Blueprint for ViralOS Instagram OAuth, Dual-Secret Webhook, Comment-to-DM Campaigns, Leads, Tracked Links, and Health."""
import csv
import hashlib
import io
import logging
import os
import secrets
import time
from typing import Callable, Optional

from flask import Blueprint, Response, abort, flash, g, jsonify, redirect, render_template, request, url_for

from .crypto import sign_oauth_state, verify_oauth_state, verify_webhook_signature
from .meta_api import (
    MetaGraphClient,
    build_oauth_authorize_url,
    exchange_legacy_code,
    exchange_unified_code,
    is_unified_login_enabled,
    meta_graph_api_version,
    refresh_long_lived_token,
)
from .store import InstagramStore
from config import cfg

log = logging.getLogger("viralos.instagram.routes")


def create_instagram_blueprint(
    store: InstagramStore,
    db,
    require_login: Callable,
    require_api_user: Callable,
    get_public_base_url: Callable[[int], str],
    get_state_secret: Callable[[], str],
    worker=None,
    campaign_service=None,
) -> Blueprint:
    bp = Blueprint("instagram_automation", __name__)
    pending_selections: dict = {}

    # ======================== PART 1: DUAL META OAUTH ========================
    @bp.route("/api/instagram/connect", methods=["GET"])
    @require_login
    def instagram_connect():
        uid = g.user["id"]
        base_url = get_public_base_url(uid).rstrip("/")
        redirect_uri = f"{base_url}/api/instagram/callback"
        state = sign_oauth_state(uid, get_state_secret())
        try:
            auth = build_oauth_authorize_url(redirect_uri=redirect_uri, state=state)
        except ValueError as exc:
            if request.args.get("format") == "json":
                return jsonify({"error": str(exc)}), 400
            flash(f"Instagram OAuth not configured: {exc}", "error")
            return redirect(url_for("connections_page"))

        if request.args.get("format") == "json":
            return jsonify({
                "url": auth["url"],
                "meta_login": auth["meta_login"],
                "redirect_uri": redirect_uri,
            })
        return redirect(auth["url"])

    @bp.route("/api/instagram/callback", methods=["GET"])
    def instagram_callback():
        if request.args.get("error"):
            err_msg = request.args.get("error_description") or request.args.get("error_reason") or request.args.get("error")
            flash(f"Instagram connection cancelled or failed: {err_msg}", "error")
            return redirect(url_for("connections_page"))

        state = (request.args.get("state") or "").strip()
        code = (request.args.get("code") or "").strip()
        if not code:
            return jsonify({"error": "Missing OAuth authorization code."}), 400

        try:
            payload = verify_oauth_state(state, get_state_secret(), max_age_seconds=600)
            uid = int(payload["user_id"])
        except ValueError as exc:
            if g.get("user"):
                flash(f"Invalid or expired Instagram OAuth state: {exc}", "error")
                return redirect(url_for("connections_page"))
            return jsonify({"error": f"Invalid OAuth state: {exc}"}), 400

        base_url = get_public_base_url(uid).rstrip("/")
        redirect_uri = f"{base_url}/api/instagram/callback"

        try:
            if is_unified_login_enabled():
                exchanged = exchange_unified_code(code=code, redirect_uri=redirect_uri)
            else:
                exchanged = exchange_legacy_code(code=code, redirect_uri=redirect_uri)

            accounts = exchanged.get("accounts") or []
            if not accounts:
                raise RuntimeError("No Instagram Business or Creator accounts were found on this Meta login.")

            def _finalize_single_account(acc_data: dict) -> str:
                saved = store.upsert_account(
                    user_id=uid,
                    instagram_id=acc_data["instagram_id"],
                    access_token=acc_data["access_token"],
                    meta_login=acc_data["meta_login"],
                    username=acc_data.get("username", ""),
                    name=acc_data.get("name", ""),
                    profile_picture_url=acc_data.get("profile_picture_url", ""),
                    token_expires_at=exchanged.get("token_expires_at"),
                    page_id=acc_data.get("page_id", ""),
                    page_name=acc_data.get("page_name", ""),
                    webhook_subscribed=False,
                )
                # Enforce 1 active Instagram account per ViralOS user login
                store.disconnect_other_accounts(uid, saved["id"])
                try:
                    client = MetaGraphClient(
                        instagram_id=acc_data["instagram_id"],
                        access_token=acc_data["access_token"],
                        meta_login=acc_data["meta_login"],
                    )
                    client.subscribe_webhooks(["comments", "messages"])
                    store.set_account_webhook_subscribed(saved["id"], True)
                except Exception as sub_exc:
                    log.warning("Webhook auto-subscribe failed for IG %s: %s", acc_data["instagram_id"], sub_exc)

                db.set_setting(uid, "ig_user_id", acc_data["instagram_id"])
                db.set_setting(uid, "meta_access_token", acc_data["access_token"])
                db.set_setting(uid, "meta_graph_version", meta_graph_api_version())
                return f"@{acc_data.get('username') or acc_data['instagram_id']}"

            if len(accounts) > 1:
                # Let the user choose ONE Instagram account for this ViralOS login
                now = time.time()
                for k in [k for k, v in list(pending_selections.items()) if v["expires_at"] < now]:
                    pending_selections.pop(k, None)
                sel_token = secrets.token_urlsafe(24)
                pending_selections[sel_token] = {
                    "user_id": uid,
                    "meta_login": exchanged.get("meta_login") or "UNIFIED",
                    "token_expires_at": exchanged.get("token_expires_at"),
                    "accounts": accounts,
                    "expires_at": now + 600,
                }
                return redirect(url_for("instagram_automation.instagram_select_account_page", token=sel_token))

            handle = _finalize_single_account(accounts[0])
            db.log_event(
                "instagram.oauth_connected",
                f"Connected Instagram account via {exchanged['meta_login']}: {handle}",
                user_id=uid,
            )
            flash(f"Connected Instagram account {handle}.", "success")
            return redirect(url_for("instagram_automation.instagram_campaigns_page"))
        except Exception as exc:
            log.warning("Instagram OAuth callback failed: %s", exc)
            db.log_event("instagram.oauth_error", str(exc), level="ERROR", user_id=uid)
            flash(f"Instagram OAuth error: {exc}", "error")

        return redirect(url_for("connections_page"))

    @bp.route("/instagram/select-account", methods=["GET", "POST"])
    @require_login
    def instagram_select_account_page():
        uid = g.user["id"]
        sel_token = (request.values.get("token") or "").strip()
        entry = pending_selections.get(sel_token)
        if not entry or entry["user_id"] != uid or entry["expires_at"] < time.time():
            pending_selections.pop(sel_token, None)
            flash("Instagram account selection expired. Please connect Instagram again.", "error")
            return redirect(url_for("connections_page"))

        if request.method == "POST":
            chosen_ig_id = (request.form.get("instagram_id") or "").strip()
            chosen = next((a for a in entry["accounts"] if str(a["instagram_id"]) == chosen_ig_id), None)
            if not chosen:
                flash("Please select an Instagram account to continue.", "error")
                return redirect(url_for("instagram_automation.instagram_select_account_page", token=sel_token))

            saved = store.upsert_account(
                user_id=uid,
                instagram_id=chosen["instagram_id"],
                access_token=chosen["access_token"],
                meta_login=chosen["meta_login"],
                username=chosen.get("username", ""),
                name=chosen.get("name", ""),
                profile_picture_url=chosen.get("profile_picture_url", ""),
                token_expires_at=entry.get("token_expires_at"),
                page_id=chosen.get("page_id", ""),
                page_name=chosen.get("page_name", ""),
                webhook_subscribed=False,
            )
            store.disconnect_other_accounts(uid, saved["id"])
            try:
                client = MetaGraphClient(
                    instagram_id=chosen["instagram_id"],
                    access_token=chosen["access_token"],
                    meta_login=chosen["meta_login"],
                )
                client.subscribe_webhooks(["comments", "messages"])
                store.set_account_webhook_subscribed(saved["id"], True)
            except Exception as sub_exc:
                log.warning("Webhook auto-subscribe failed for IG %s: %s", chosen["instagram_id"], sub_exc)

            db.set_setting(uid, "ig_user_id", chosen["instagram_id"])
            db.set_setting(uid, "meta_access_token", chosen["access_token"])
            db.set_setting(uid, "meta_graph_version", meta_graph_api_version())
            pending_selections.pop(sel_token, None)

            handle = f"@{chosen.get('username') or chosen['instagram_id']}"
            db.log_event("instagram.oauth_connected", f"Selected & connected Instagram account: {handle}", user_id=uid)
            flash(f"Connected Instagram account {handle}.", "success")
            return redirect(url_for("instagram_automation.instagram_campaigns_page"))

        safe_candidates = [
            {
                "instagram_id": a["instagram_id"],
                "username": a.get("username") or "",
                "name": a.get("name") or "",
                "page_name": a.get("page_name") or "",
                "profile_picture_url": a.get("profile_picture_url") or "",
                "meta_login": a.get("meta_login") or "UNIFIED",
            }
            for a in entry["accounts"]
        ]
        return render_template(
            "instagram/select_account.html",
            user=g.user,
            token=sel_token,
            candidates=safe_candidates,
            oauth_mode=entry.get("meta_login") or "UNIFIED",
        )

    @bp.route("/api/instagram/accounts", methods=["GET"])
    @require_api_user
    def api_list_instagram_accounts():
        uid = g.api_user["id"]
        accounts = store.list_accounts(user_id=uid, active_only=True, include_token=False)
        return jsonify({
            "accounts": accounts,
            "oauth_mode": "UNIFIED" if is_unified_login_enabled() else "INSTAGRAM",
            "graph_api_version": meta_graph_api_version(),
        })

    @bp.route("/api/instagram/accounts/<int:account_id>", methods=["DELETE"])
    @require_api_user
    def api_disconnect_instagram_account(account_id: int):
        uid = g.api_user["id"]
        ok = store.disconnect_account(account_id, uid)
        if not ok:
            return jsonify({"error": "Instagram account not found."}), 404
        db.log_event("instagram.account_disconnected", f"Disconnected Instagram account #{account_id}", user_id=uid)
        return jsonify({"status": "disconnected", "account_id": account_id})

    @bp.route("/api/instagram/accounts/<int:account_id>/subscribe", methods=["POST"])
    @require_api_user
    def api_resubscribe_instagram_webhooks(account_id: int):
        uid = g.api_user["id"]
        acc = store.get_account(account_id, user_id=uid, include_token=True)
        if not acc or not acc.get("is_active"):
            return jsonify({"error": "Instagram account not found."}), 404
        try:
            client = MetaGraphClient(acc["instagram_id"], acc["access_token"], acc["meta_login"])
            res = client.subscribe_webhooks(["comments", "messages"])
            store.set_account_webhook_subscribed(account_id, True)
            return jsonify({"status": "subscribed", "meta_response": res})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    @bp.route("/api/instagram/accounts/<int:account_id>/media", methods=["GET"])
    @require_api_user
    def api_list_instagram_media(account_id: int):
        uid = g.api_user["id"]
        acc = store.get_account(account_id, user_id=uid, include_token=True)
        if not acc or not acc.get("is_active"):
            return jsonify({"error": "Instagram account not found."}), 404
        try:
            client = MetaGraphClient(acc["instagram_id"], acc["access_token"], acc["meta_login"])
            reels_only = (request.args.get("reels_only") or "").lower() in ("1", "true", "yes")
            limit = min(50, max(1, int(request.args.get("limit") or 25)))
            raw_items = client.list_recent_media(limit=limit)
            items = []
            for m in raw_items:
                is_reel = (m.get("media_product_type") or "").upper() == "REELS"
                if reels_only and not is_reel:
                    continue
                items.append({
                    "id": str(m.get("id") or ""),
                    "caption": (m.get("caption") or "").strip(),
                    "media_type": m.get("media_type") or "",
                    "media_product_type": m.get("media_product_type") or "",
                    "is_reel": is_reel,
                    "thumbnail": m.get("thumbnail_url") or m.get("media_url") or "",
                    "permalink": m.get("permalink") or "",
                    "timestamp": m.get("timestamp") or "",
                    "like_count": m.get("like_count"),
                    "comments_count": m.get("comments_count"),
                })
            return jsonify({"media": items})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    # ======================== DUAL-SECRET META WEBHOOK ========================
    @bp.route("/api/webhook", methods=["GET", "POST"])
    def meta_webhook():
        if request.method == "GET":
            mode = request.args.get("hub.mode", "")
            token = request.args.get("hub.verify_token", "")
            challenge = request.args.get("hub.challenge", "")
            expected = cfg.WEBHOOK_VERIFY_TOKEN
            if mode == "subscribe" and expected and token == expected:
                return Response(challenge, status=200, mimetype="text/plain")
            return jsonify({"error": "Webhook verification failed."}), 403

        raw_body = request.get_data(cache=True)
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        secrets_list = [
            cfg.FACEBOOK_APP_SECRET,
            cfg.INSTAGRAM_APP_SECRET,
        ]
        if not verify_webhook_signature(raw_body, sig_header, secrets_list):
            return jsonify({"error": "Invalid X-Hub-Signature-256 signature."}), 403

        body = request.get_json(silent=True) or {}
        # GramSetu guard: only process Instagram object webhooks
        if body.get("object") != "instagram":
            return jsonify({"received": True, "enqueued": 0}), 200

        enqueued = 0
        for entry in body.get("entry") or []:
            entry_ig_id = str(entry.get("id") or "")
            if not entry_ig_id:
                continue
            matched_accounts = store.get_accounts_by_instagram_id(entry_ig_id, include_token=False)
            if not matched_accounts:
                continue

            # 1. Comment changes (supports comment_id fallback + boosted ad original_media_id)
            for change in entry.get("changes") or []:
                if change.get("field") != "comments":
                    continue
                val = change.get("value") or {}
                frm = val.get("from") or {}
                media = val.get("media") or {}
                comment_id = str(val.get("id") or val.get("comment_id") or "")
                from_id = str(frm.get("id") or "")
                media_id = str(media.get("id") or val.get("media_id") or "")
                original_media_id = str(media.get("original_media_id") or "")
                # Drop self-comments and malformed payloads at parse time (GramSetu)
                if not comment_id or not from_id or from_id == entry_ig_id:
                    continue
                payload = {
                    "comment_id": comment_id,
                    "media_id": media_id,
                    "original_media_id": original_media_id,
                    "text": val.get("text") or "",
                    "from_id": from_id,
                    "from_username": frm.get("username") or "",
                    "source": "webhook",
                }
                for acc in matched_accounts:
                    store.enqueue_job(
                        job_type="comment_event",
                        payload=payload,
                        user_id=acc["user_id"],
                        account_id=acc["id"],
                    )
                    enqueued += 1

            # 2. Messaging events (postbacks, inbound DMs/Story replies, and read receipts)
            for msg_ev in entry.get("messaging") or []:
                sender_id = str((msg_ev.get("sender") or {}).get("id") or "")
                if not sender_id or sender_id == entry_ig_id:
                    continue

                if msg_ev.get("postback"):
                    pb = msg_ev["postback"]
                    pb_payload = pb.get("payload") or ""
                    if not pb_payload:
                        continue
                    payload = {
                        "sender_id": sender_id,
                        "payload": pb_payload,
                        "title": pb.get("title") or "",
                        "mid": pb.get("mid") or "",
                    }
                    for acc in matched_accounts:
                        store.enqueue_job(
                            job_type="postback_event",
                            payload=payload,
                            user_id=acc["user_id"],
                            account_id=acc["id"],
                        )
                        enqueued += 1
                elif msg_ev.get("read"):
                    read_ev = msg_ev["read"]
                    payload = {
                        "sender_id": sender_id,
                        "watermark": read_ev.get("watermark"),
                        "mid": read_ev.get("mid") or "",
                    }
                    for acc in matched_accounts:
                        store.enqueue_job(
                            job_type="read_receipt_event",
                            payload=payload,
                            user_id=acc["user_id"],
                            account_id=acc["id"],
                        )
                        enqueued += 1
                elif msg_ev.get("message"):
                    msg = msg_ev["message"]
                    # GramSetu filter: ignore echoes, deleted, and unsupported messages
                    if msg.get("is_echo") or msg.get("is_deleted") or msg.get("is_unsupported"):
                        continue
                    qr = msg.get("quick_reply")
                    if isinstance(qr, dict) and qr.get("payload"):
                        payload = {
                            "sender_id": sender_id,
                            "payload": str(qr.get("payload")),
                            "title": msg.get("text") or "",
                            "mid": str(msg.get("mid") or ""),
                        }
                        for acc in matched_accounts:
                            store.enqueue_job(
                                job_type="postback_event",
                                payload=payload,
                                user_id=acc["user_id"],
                                account_id=acc["id"],
                            )
                            enqueued += 1
                        continue
                    msg_text = (msg.get("text") or "").strip()
                    if not msg_text:
                        continue
                    payload = {
                        "sender_id": sender_id,
                        "message_id": str(msg.get("mid") or ""),
                        "text": msg_text,
                        "is_story_reply": bool((msg.get("reply_to") or {}).get("story")),
                    }
                    for acc in matched_accounts:
                        store.enqueue_job(
                            job_type="dm_event",
                            payload=payload,
                            user_id=acc["user_id"],
                            account_id=acc["id"],
                        )
                        enqueued += 1

        # Bridge to Zero-Touch Auto-Campaigns so Meta webhooks work regardless of whether
        # the app dashboard points to /api/webhook or /webhooks/instagram.
        campaigns_processed = 0
        if campaign_service is not None:
            try:
                from ViralOS.server.campaigns.webhook import process_instagram_webhook_payload
                camp_res = process_instagram_webhook_payload(campaign_service, body)
                campaigns_processed = int(camp_res.get("processed") or 0)
            except Exception as camp_exc:
                log.warning("Zero-Touch campaign webhook bridge error: %s", camp_exc)

        # Respond 200 OK immediately while worker processes asynchronously
        return jsonify({"received": True, "enqueued": enqueued, "campaigns_processed": campaigns_processed}), 200

    # ======================== PART 2: CAMPAIGNS, LEADS & TRACKED LINKS ========================
    @bp.route("/api/instagram/campaigns", methods=["GET", "POST"])
    @require_api_user
    def api_instagram_campaigns():
        uid = g.api_user["id"]
        if request.method == "GET":
            account_id = request.args.get("account_id", type=int)
            return jsonify({"campaigns": store.list_campaigns(user_id=uid, account_id=account_id)})

        d = request.get_json(silent=True) or {}
        if not d.get("account_id"):
            return jsonify({"error": "Select a connected Instagram account first."}), 400
        acc = store.get_account(int(d["account_id"]), user_id=uid, include_token=False)
        if not acc or not acc.get("is_active"):
            return jsonify({"error": "Selected Instagram account is not connected."}), 404
        try:
            camp = store.create_campaign(uid, d)
            db.log_event("instagram.campaign_created", f"Created IG campaign '{camp['name']}'", user_id=uid)
            return jsonify({"status": "created", "campaign": camp}), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/api/instagram/campaigns/<int:campaign_id>", methods=["GET", "PATCH", "DELETE"])
    @require_api_user
    def api_instagram_campaign_detail(campaign_id: int):
        uid = g.api_user["id"]
        if request.method == "GET":
            camp = store.get_campaign(campaign_id, user_id=uid)
            if not camp:
                return jsonify({"error": "Campaign not found."}), 404
            return jsonify({"campaign": camp})

        if request.method == "DELETE":
            if not store.delete_campaign(campaign_id, uid):
                return jsonify({"error": "Campaign not found."}), 404
            db.log_event("instagram.campaign_deleted", f"Deleted IG campaign #{campaign_id}", user_id=uid)
            return jsonify({"status": "deleted"})

        d = request.get_json(silent=True) or {}
        try:
            updated = store.update_campaign(campaign_id, uid, d)
            if not updated:
                return jsonify({"error": "Campaign not found."}), 404
            return jsonify({"status": "updated", "campaign": updated})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @bp.route("/api/instagram/campaigns/<int:campaign_id>/duplicate", methods=["POST"])
    @require_api_user
    def api_duplicate_instagram_campaign(campaign_id: int):
        uid = g.api_user["id"]
        cloned = store.duplicate_campaign(campaign_id, uid)
        if not cloned:
            return jsonify({"error": "Campaign not found."}), 404
        db.log_event("instagram.campaign_duplicated", f"Duplicated IG campaign #{campaign_id} -> '{cloned['name']}'", user_id=uid)
        return jsonify({"status": "duplicated", "campaign": cloned}), 201

    @bp.route("/api/instagram/campaigns/<int:campaign_id>/rewind", methods=["POST"])
    @require_api_user
    def api_rewind_instagram_campaign(campaign_id: int):
        uid = g.api_user["id"]
        if worker is None or not hasattr(worker, "rewind_campaign"):
            return jsonify({"error": "Background Instagram worker is not available."}), 503
        d = request.get_json(silent=True) or {}
        try:
            limit = max(1, min(int(d.get("limit") or 100), 200))
        except (TypeError, ValueError):
            limit = 100
        try:
            max_sends = max(1, min(int(d.get("max_sends") or 50), 100))
        except (TypeError, ValueError):
            max_sends = 50
        res = worker.rewind_campaign(uid, campaign_id, limit=limit, max_sends=max_sends)
        if res.get("error"):
            return jsonify({"error": res["error"]}), int(res.get("status_code") or 400)
        rw = res.get("rewind") or {}
        db.log_event(
            "instagram.campaign_rewind",
            f"Rewound IG campaign #{campaign_id}: queued={rw.get('queued', 0)} scanned={rw.get('scanned', 0)}",
            user_id=uid,
        )
        return jsonify(res)

    @bp.route("/api/instagram/logs", methods=["GET"])
    @require_api_user
    def api_instagram_logs():
        uid = g.api_user["id"]
        campaign_id = request.args.get("campaign_id", type=int)
        limit = request.args.get("limit", default=60, type=int)
        logs = store.list_delivery_logs(user_id=uid, campaign_id=campaign_id, limit=limit)
        return jsonify({"logs": logs})

    @bp.route("/api/instagram/accounts/<int:account_id>/refresh-token", methods=["POST"])
    @require_api_user
    def api_refresh_instagram_token(account_id: int):
        uid = g.api_user["id"]
        acc = store.get_account(account_id, user_id=uid, include_token=True)
        if not acc or not acc.get("is_active"):
            return jsonify({"error": "Instagram account not found."}), 404
        if acc.get("meta_login") != "INSTAGRAM":
            return jsonify({"error": "Unified Login system tokens cannot be refreshed via ig_refresh_token; reconnect via OAuth if expired."}), 400
        try:
            refreshed = refresh_long_lived_token(acc["access_token"])
            store.update_account_token(account_id, refreshed["access_token"], refreshed.get("token_expires_at"))
            db.set_setting(uid, "meta_access_token", refreshed["access_token"])
            return jsonify({"status": "refreshed", "expires_in": refreshed["expires_in"]})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 502

    @bp.route("/api/instagram/leads", methods=["GET"])
    @require_api_user
    def api_instagram_leads():
        uid = g.api_user["id"]
        campaign_id = request.args.get("campaign_id", type=int)
        return jsonify({"leads": store.list_leads(user_id=uid, campaign_id=campaign_id)})

    @bp.route("/api/instagram/leads/export.csv", methods=["GET"])
    @require_api_user
    def api_instagram_leads_csv():
        uid = g.api_user["id"]
        campaign_id = request.args.get("campaign_id", type=int)
        leads = store.list_leads(user_id=uid, campaign_id=campaign_id, limit=5000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "Campaign", "Instagram ID", "Username", "Email", "Phone", "Welcome Email Sent", "Captured At"])
        for l in leads:
            writer.writerow([
                l["id"],
                l.get("campaign_name") or l["campaign_id"],
                l["recipient_ig_id"],
                l.get("recipient_username") or "",
                l.get("email") or "",
                l.get("phone") or "",
                "yes" if l.get("welcome_email_sent") else "no",
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(l["created_at"]))),
            ])
        return Response(
            buf.getvalue(),
            status=200,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=viralos_instagram_leads.csv"},
        )

    @bp.route("/api/instagram/clicks", methods=["GET"])
    @require_api_user
    def api_instagram_clicks():
        uid = g.api_user["id"]
        campaign_id = request.args.get("campaign_id", type=int)
        limit = request.args.get("limit", default=100, type=int)
        data = store.get_click_analytics(user_id=uid, campaign_id=campaign_id, limit=limit)
        data["public_base_url"] = get_public_base_url(uid).rstrip("/")
        return jsonify(data)

    @bp.route("/api/instagram/clicks/export.csv", methods=["GET"])
    @require_login
    def api_instagram_clicks_csv():
        uid = g.user["id"]
        campaign_id = request.args.get("campaign_id", type=int)
        data = store.get_click_analytics(user_id=uid, campaign_id=campaign_id, limit=500)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["ID", "Campaign", "Button Label", "Slug", "Destination URL", "Visitor Token", "Referrer", "User Agent", "Clicked At (UTC)"])
        for c_row in data["recent_clicks"]:
            writer.writerow([
                c_row["id"],
                c_row["campaign_name"],
                c_row["label"],
                c_row["slug"],
                c_row["target_url"],
                c_row["recipient_hash"] or c_row["ip_hash"] or "",
                c_row["referrer"],
                c_row["user_agent"],
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(c_row["clicked_at"]))),
            ])
        return Response(
            buf.getvalue(),
            status=200,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=viralos_instagram_clicks.csv"},
        )

    @bp.route("/r/<slug>", methods=["GET"])
    def tracked_link_redirect(slug: str):
        import re as _re
        xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        ip_raw = xff or (request.headers.get("X-Real-IP") or "").strip() or (request.headers.get("CF-Connecting-IP") or "").strip() or (request.remote_addr or "")
        salt = cfg.FLASK_SECRET_KEY or "viralos-click-salt"
        ip_hash = hashlib.sha256(f"{salt}:{ip_raw}".encode("utf-8")).hexdigest()[:24] if ip_raw else ""
        raw_r = (request.args.get("r") or "").strip()
        recipient_hash = raw_r if _re.fullmatch(r"[A-Za-z0-9_-]{12,32}", raw_r) else ""
        referrer = (request.headers.get("Referer") or "").strip()
        link = store.resolve_tracked_link(
            slug=slug,
            record_click=True,
            ip_hash=ip_hash,
            user_agent=request.headers.get("User-Agent", ""),
            recipient_hash=recipient_hash,
            referrer=referrer,
        )
        if not link:
            return redirect("/", code=302)
        return redirect(link["target_url"], code=302)

    @bp.route("/api/health", methods=["GET"])
    def api_health():
        db_ok = store.db_ping()
        backlog = store.queue_backlog_stats()
        heartbeats = store.get_heartbeats()
        worker_alive = any(hb.get("age_seconds", 999) < 120 for hb in heartbeats) if heartbeats else False
        return jsonify({
            "ok": db_ok,
            "db": "ok" if db_ok else "error",
            "queue_backlog": backlog,
            "worker_alive": worker_alive,
            "worker_heartbeats": heartbeats,
            "oauth_mode": "UNIFIED" if is_unified_login_enabled() else "INSTAGRAM",
            "meta_graph_api_version": meta_graph_api_version(),
        }), (200 if db_ok else 503)

    # ======================== UI PAGES ========================
    @bp.route("/instagram/campaigns", methods=["GET"])
    @require_login
    def instagram_campaigns_page():
        uid = g.user["id"]
        accounts = store.list_accounts(user_id=uid, active_only=True, include_token=False)
        return render_template(
            "instagram/campaigns.html",
            user=g.user,
            accounts=accounts,
            oauth_mode="UNIFIED" if is_unified_login_enabled() else "INSTAGRAM",
        )

    @bp.route("/instagram/leads", methods=["GET"])
    @require_login
    def instagram_leads_page():
        uid = g.user["id"]
        campaigns = store.list_campaigns(user_id=uid)
        return render_template("instagram/leads.html", user=g.user, campaigns=campaigns)

    return bp
