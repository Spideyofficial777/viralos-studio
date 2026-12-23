"""Meta Instagram Webhook handler (/webhooks/instagram) for Zero-Touch Auto-Campaigns."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from config import cfg
from ViralOS.server.campaigns.models import CampaignStore
from ViralOS.server.campaigns.service import CampaignService
from ViralOS.server.instagram.crypto import verify_webhook_signature

log = logging.getLogger("viralos.campaigns.webhook")


def verify_meta_webhook_challenge(
    store: CampaignStore,
    mode: str,
    verify_token: str,
    challenge: str,
    global_verify_token: Optional[str] = None,
) -> Tuple[bool, str]:
    """Validate Meta GET webhook challenge against global or per-account verify tokens."""
    if mode != "subscribe":
        return False, "Invalid hub.mode"
    tok = (verify_token or "").strip()
    if not tok:
        return False, "Missing hub.verify_token"

    expected_global = (global_verify_token if global_verify_token is not None else cfg.WEBHOOK_VERIFY_TOKEN or "").strip()
    if expected_global and tok == expected_global:
        return True, challenge
    if store.has_verify_token(tok):
        return True, challenge
    return False, "Webhook verification failed."


def verify_meta_post_signature(
    raw_body: bytes,
    sig_header: str,
    secrets_list: Optional[List[str]] = None,
) -> bool:
    """Verify X-Hub-Signature-256 when an app secret is configured."""
    configured = [
        s.strip()
        for s in (
            secrets_list
            if secrets_list is not None
            else [cfg.FACEBOOK_APP_SECRET, cfg.INSTAGRAM_APP_SECRET]
        )
        if s and str(s).strip()
    ]
    if not configured:
        return True
    return verify_webhook_signature(raw_body, sig_header or "", configured)


def process_instagram_webhook_payload(service: CampaignService, body: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch Instagram webhook comments, postbacks/quick_replies, and read receipts."""
    if not isinstance(body, dict):
        return {"received": True, "processed": 0}
    if body.get("object") and body.get("object") != "instagram":
        return {"received": True, "processed": 0, "ignored_object": body.get("object")}

    processed = 0
    results: List[Dict[str, Any]] = []

    for entry in body.get("entry") or []:
        entry_ig_id = str(entry.get("id") or "").strip()
        if not entry_ig_id:
            continue

        # 1. Comment events
        for change in entry.get("changes") or []:
            if change.get("field") != "comments":
                continue
            val = change.get("value") or {}
            frm = val.get("from") or {}
            media = val.get("media") or {}
            comment_id = str(val.get("id") or val.get("comment_id") or "").strip()
            from_id = str(frm.get("id") or "").strip()
            from_username = str(frm.get("username") or "").strip()
            media_id = str(media.get("id") or val.get("media_id") or "").strip()
            text = str(val.get("text") or "")

            res = service.handle_comment_event(
                entry_ig_id=entry_ig_id,
                media_id=media_id,
                comment_id=comment_id,
                ig_user_id=from_id,
                ig_username=from_username,
                comment_text=text,
            )
            results.append({"type": "comment", **res})
            if res.get("handled"):
                processed += 1

        # 2. Messaging events: postback, quick_reply, and read receipts
        for msg_ev in entry.get("messaging") or []:
            sender_id = str((msg_ev.get("sender") or {}).get("id") or "").strip()
            if not sender_id or sender_id == entry_ig_id:
                continue

            # Postback button tap
            pb = msg_ev.get("postback")
            if isinstance(pb, dict) and (pb.get("payload") or pb.get("title")):
                if pb.get("payload"):
                    res = service.handle_postback_or_quick_reply(
                        entry_ig_id=entry_ig_id,
                        sender_id=sender_id,
                        payload=str(pb.get("payload")),
                    )
                else:
                    res = service.handle_inbound_dm_text(
                        entry_ig_id=entry_ig_id,
                        sender_id=sender_id,
                        text=str(pb.get("title") or ""),
                    )
                results.append({"type": "postback", **res})
                if res.get("handled"):
                    processed += 1
                continue

            # Quick-reply button tap or plain-text button tap inside message
            msg = msg_ev.get("message")
            if isinstance(msg, dict):
                if msg.get("is_echo") or msg.get("is_deleted") or msg.get("is_unsupported"):
                    continue
                qr = msg.get("quick_reply")
                if isinstance(qr, dict) and qr.get("payload"):
                    res = service.handle_postback_or_quick_reply(
                        entry_ig_id=entry_ig_id,
                        sender_id=sender_id,
                        payload=str(qr.get("payload")),
                    )
                    results.append({"type": "quick_reply", **res})
                    if res.get("handled"):
                        processed += 1
                    continue
                msg_text = str(msg.get("text") or "").strip()
                if msg_text and hasattr(service, "handle_inbound_dm_text"):
                    res = service.handle_inbound_dm_text(
                        entry_ig_id=entry_ig_id,
                        sender_id=sender_id,
                        text=msg_text,
                    )
                    results.append({"type": "dm_text", **res})
                    if res.get("handled"):
                        processed += 1
                    continue

            # Read receipt (watermark -> opening_read_at)
            read_obj = msg_ev.get("read")
            if isinstance(read_obj, dict) and read_obj.get("watermark") is not None:
                updated = service.handle_read_receipt(
                    entry_ig_id=entry_ig_id,
                    sender_id=sender_id,
                    watermark=read_obj.get("watermark"),
                )
                results.append({"type": "read", "updated": updated})
                if updated:
                    processed += updated

    return {"received": True, "processed": processed, "results": results}
