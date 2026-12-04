"""Multi-step Comment-to-DM & Growth Automation Funnel Engine."""
import logging
import os
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .meta_api import MetaAPIError, MetaGraphClient
from .store import InstagramStore

log = logging.getLogger("viralos.instagram.funnel")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-().]{6,18}\d)")

META_HOURLY_DM_CAP = 750


def comment_dm_max_per_hour() -> int:
    try:
        return max(1, int(os.getenv("COMMENT_DM_MAX_PER_HOUR", "90")))
    except ValueError:
        return 90


def extract_email(text: str) -> str:
    m = EMAIL_RE.search(text or "")
    return m.group(0).strip().lower() if m else ""


def extract_phone(text: str) -> str:
    m = PHONE_RE.search(text or "")
    if not m:
        return ""
    raw = m.group(0).strip()
    digits = re.sub(r"\D", "", raw)
    if 7 <= len(digits) <= 15:
        return raw
    return ""


def matches_keywords(text: str, keyword_mode: str, keywords: List[str], match_mode: str = "whole_word") -> bool:
    """Match comment or DM text against campaign keywords (whole-word or partial) or 'any'."""
    if (keyword_mode or "specific").lower() == "any":
        return True
    cleaned = (text or "").strip()
    if not cleaned or not keywords:
        return False
    lowered = cleaned.lower()
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        if match_mode == "partial":
            if k in lowered:
                return True
        else:
            # Whole-word boundary match (handles emojis/symbols gracefully)
            pattern = r"(?<!\w)" + re.escape(k) + r"(?!\w)"
            if re.search(pattern, lowered, flags=re.IGNORECASE):
                return True
    return False


def campaign_matches_comment(campaign: Dict[str, Any], media_id: str, comment_text: str, now: Optional[float] = None) -> bool:
    if InstagramStore.compute_schedule_badge(campaign, now=now) != "Active":
        return False
    ttype = campaign.get("trigger_type") or "any_post"
    if ttype == "next_reel":
        return False  # Waiting for next published reel to attach
    if ttype == "specific_post":
        if not campaign.get("target_media_id") or str(campaign["target_media_id"]) != str(media_id):
            return False
    return matches_keywords(
        comment_text,
        campaign.get("keyword_mode", "specific"),
        campaign.get("keywords") or [],
        campaign.get("match_mode", "whole_word"),
    )


def campaign_matches_dm(campaign: Dict[str, Any], dm_text: str, now: Optional[float] = None) -> bool:
    if not campaign.get("dm_trigger_enabled"):
        return False
    if InstagramStore.compute_schedule_badge(campaign, now=now) != "Active":
        return False
    return matches_keywords(
        dm_text,
        campaign.get("keyword_mode", "specific"),
        campaign.get("keywords") or [],
        campaign.get("match_mode", "whole_word"),
    )


class FunnelEngine:
    """Executes Comment-to-DM, Opening DM, Follow Gate, Lead Capture, Tracked Links, and Follow-up steps."""

    def __init__(
        self,
        store: InstagramStore,
        get_public_base_url: Callable[[int], str],
        get_mailsetu_client: Optional[Callable[[int], Any]] = None,
        client_factory: Optional[Callable[[Dict[str, Any]], MetaGraphClient]] = None,
    ):
        self.store = store
        self.get_public_base_url = get_public_base_url
        self.get_mailsetu_client = get_mailsetu_client
        self.client_factory = client_factory or self._default_client_factory

    @staticmethod
    def _default_client_factory(account: Dict[str, Any]) -> MetaGraphClient:
        return MetaGraphClient(
            instagram_id=account["instagram_id"],
            access_token=account["access_token"],
            meta_login=account.get("meta_login", "INSTAGRAM"),
        )

    def check_rate_limit(self, account_id: int, is_comment_dm: bool = False) -> Tuple[bool, float, str]:
        """Enforce Meta 750/hr global DM cap + configurable COMMENT_DM_MAX_PER_HOUR pacing."""
        acc = self.store.get_account(account_id, include_token=False)
        now = time.time()
        if acc and float(acc.get("dm_blocked_until") or 0) > now:
            return False, float(acc["dm_blocked_until"]), acc.get("dm_block_reason") or "Account comment DMs temporarily paused"
        total_hr = self.store.count_recent_rate_events(account_id, "dm_sent", window_seconds=3600, now=now)
        if total_hr >= META_HOURLY_DM_CAP:
            return False, now + 300, f"Meta 750/hr DM cap reached ({total_hr}/750)"
        if is_comment_dm:
            pacing_cap = comment_dm_max_per_hour()
            comment_hr = self.store.count_recent_rate_events(account_id, "comment_dm_sent", window_seconds=3600, now=now)
            if comment_hr >= pacing_cap:
                return False, now + 120, f"Comment DM pacing limit reached ({comment_hr}/{pacing_cap}/hr)"
        return True, 0.0, ""

    def _send_with_safety(
        self,
        account: Dict[str, Any],
        campaign_id: int,
        comment_id: str,
        recipient_ig_id: str,
        is_comment_dm: bool,
        send_fn: Callable[[], Dict[str, Any]],
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Execute a DM send with block-detector (100/2534001) and ambiguous code=1 handling."""
        try:
            res = send_fn()
            self.store.record_rate_event(account["id"], "dm_sent")
            if is_comment_dm:
                self.store.record_rate_event(account["id"], "comment_dm_sent")
                self.store.clear_block_events(account["id"])
            return "sent", res
        except MetaAPIError as exc:
            # Ambiguous Meta code=1: treat as unconfirmed delivery and DO NOT retry/duplicate
            if exc.code == 1:
                self.store.update_delivery_claim(
                    campaign_id, comment_id, status="reward_sent", dm_delivery_unconfirmed=True, error=str(exc)
                )
                return "unconfirmed", {"warning": str(exc)}
            # Account-wide block detector: 3 consecutive code=100, subcode=2534001 across distinct commenters in 10 min
            if is_comment_dm and exc.code == 100 and exc.subcode == 2534001:
                paused, until_ts = self.store.record_block_error(
                    account_id=account["id"],
                    commenter_ig_id=recipient_ig_id,
                    error_code=100,
                    error_subcode=2534001,
                )
                if paused:
                    log.warning("Account %s auto-paused until %s due to 100/2534001", account["id"], until_ts)
                return "blocked_error", {"paused": paused, "until": until_ts, "error": str(exc)}
            raise

    # ---------- COMMENT TRIGGER ----------
    def handle_comment_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        comment_id = str(event.get("comment_id") or "")
        media_id = str(event.get("media_id") or "")
        comment_text = str(event.get("text") or "")
        from_id = str(event.get("from_id") or "")
        from_username = str(event.get("from_username") or "")

        # Self-comment filtering: never reply to or DM the account's own comments
        if not comment_id or not from_id or from_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "self_or_invalid_comment"}

        campaigns = self.store.list_campaigns(user_id=account["user_id"], account_id=account["id"])
        matched = [c for c in campaigns if campaign_matches_comment(c, media_id, comment_text)]
        if not matched:
            return {"status": "ignored", "reason": "no_matching_campaign"}

        client = self.client_factory(account)
        results = []
        for camp in matched:
            # Rate limit & block guard BEFORE claiming so held jobs can retry cleanly
            allowed, hold_until, reason = self.check_rate_limit(account["id"], is_comment_dm=True)
            if not allowed:
                return {"status": "hold", "run_after": hold_until, "reason": reason}

            # Atomic pre-send idempotent claim
            claimed = self.store.try_claim_delivery(camp["id"], account["id"], comment_id, from_id)
            if not claimed:
                results.append({"campaign_id": camp["id"], "status": "duplicate_skipped"})
                continue

            # Optional randomized public comment reply
            if camp.get("public_reply_enabled") and camp.get("public_replies"):
                reply_text = random.choice(camp["public_replies"])
                try:
                    client.reply_to_comment(comment_id, reply_text)
                except Exception as exc:
                    log.warning("Public comment reply failed (comment=%s): %s", comment_id, exc)

            # Step 1: Optional Opening DM with 1 postback button + 5-min read-receipt fallback
            if camp.get("opening_dm_enabled"):
                next_action = "followcheck" if camp.get("follow_gate_enabled") else "reveal"
                payload_str = f"{next_action}:{camp['id']}:{comment_id}"
                open_text = camp.get("opening_dm_text") or "Tap the button below to get your link!"
                btn_label = (camp.get("opening_dm_button_label") or "Send me the link")[:20]

                outcome, _ = self._send_with_safety(
                    account, camp["id"], comment_id, from_id, is_comment_dm=True,
                    send_fn=lambda: client.send_button_template_dm(
                        recipient_id=from_id,
                        text=open_text,
                        buttons=[{"type": "postback", "title": btn_label, "payload": payload_str}],
                        comment_id=comment_id,
                    ),
                )
                if outcome == "sent":
                    self.store.update_delivery_claim(camp["id"], comment_id, status="opening_sent")
                    # Enqueue 5-minute read-receipt fallback in case user reads without tapping button
                    fb_mins = max(1, int(camp.get("opening_dm_fallback_minutes") or 5))
                    self.store.enqueue_job(
                        job_type="read_receipt_fallback",
                        payload={
                            "campaign_id": camp["id"],
                            "comment_id": comment_id,
                            "recipient_ig_id": from_id,
                            "recipient_username": from_username,
                        },
                        user_id=account["user_id"],
                        account_id=account["id"],
                        campaign_id=camp["id"],
                        run_after=time.time() + (fb_mins * 60),
                    )
                results.append({"campaign_id": camp["id"], "status": outcome, "step": "opening_dm"})
            else:
                res = self.advance_funnel(
                    account=account,
                    campaign=camp,
                    recipient_ig_id=from_id,
                    recipient_username=from_username,
                    comment_id=comment_id,
                    use_comment_id_recipient=True,
                    client=client,
                )
                results.append({"campaign_id": camp["id"], **res})
        return {"status": "processed", "results": results}

    # ---------- POSTBACK & READ-RECEIPT FALLBACK ----------
    def handle_postback_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        payload_str = str(event.get("payload") or "")
        sender_id = str(event.get("sender_id") or "")
        sender_username = str(event.get("sender_username") or "")
        if not payload_str or not sender_id or sender_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "invalid_postback"}

        parts = payload_str.split(":", 2)
        if len(parts) < 2:
            return {"status": "ignored", "reason": "unknown_payload_format"}
        action = parts[0]
        try:
            campaign_id = int(parts[1])
        except ValueError:
            return {"status": "ignored", "reason": "bad_campaign_id"}
        comment_id = parts[2] if len(parts) > 2 else f"pb:{sender_id}:{int(time.time())}"

        camp = self.store.get_campaign(campaign_id, user_id=account["user_id"])
        if not camp:
            return {"status": "ignored", "reason": "campaign_not_found"}

        client = self.client_factory(account)
        if action in ("followcheck", "followretry"):
            return self._run_follow_gate(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username,
                comment_id=comment_id,
                is_retry=(action == "followretry"),
                client=client,
            )
        if action == "reveal":
            return self.advance_funnel(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username,
                comment_id=comment_id,
                skip_follow_gate=not camp.get("follow_gate_enabled"),
                use_comment_id_recipient=False,
                client=client,
            )
        return {"status": "ignored", "reason": f"unhandled_action:{action}"}

    def handle_read_receipt_fallback(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        campaign_id = int(payload["campaign_id"])
        comment_id = str(payload["comment_id"])
        claim = self.store.get_delivery_claim(campaign_id, comment_id)
        # Only fire fallback if user hasn't already moved past opening_sent
        if not claim or claim.get("status") != "opening_sent":
            return {"status": "skipped", "reason": "already_progressed"}
        camp = self.store.get_campaign(campaign_id, user_id=account["user_id"])
        if not camp:
            return {"status": "skipped", "reason": "campaign_deleted"}
        return self.advance_funnel(
            account=account,
            campaign=camp,
            recipient_ig_id=str(payload["recipient_ig_id"]),
            recipient_username=str(payload.get("recipient_username") or ""),
            comment_id=comment_id,
            use_comment_id_recipient=False,
            client=self.client_factory(account),
        )

    # ---------- INBOUND DM / STORY REPLY + LEAD CAPTURE ----------
    def handle_dm_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        sender_id = str(event.get("sender_id") or "")
        sender_username = str(event.get("sender_username") or "")
        text = str(event.get("text") or "").strip()
        msg_id = str(event.get("message_id") or f"dm:{sender_id}:{int(time.time())}")

        if not sender_id or sender_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "self_or_empty_dm"}

        client = self.client_factory(account)

        # 1. Check active pending lead capture FIRST (early return on invalid reply!)
        pending = self.store.get_pending_lead(account["id"], sender_id)
        if pending:
            camp = self.store.get_campaign(pending["campaign_id"], user_id=account["user_id"])
            if camp:
                cap_type = pending.get("capture_type") or camp.get("lead_capture_type") or "email"
                email = extract_email(text) if cap_type in ("email", "both") else ""
                phone = extract_phone(text) if cap_type in ("phone", "both") else ""
                valid = bool(email or phone)
                if not valid:
                    # Early return on invalid reply so other DM keyword campaigns do NOT fire
                    invalid_msg = camp.get("lead_capture_invalid_msg") or "Please reply with a valid email or phone number."
                    client.send_text_dm(sender_id, invalid_msg)
                    return {"status": "lead_invalid_early_return", "campaign_id": camp["id"]}

                # Valid lead captured!
                self.store.clear_pending_lead(account["id"], sender_id)
                welcome_sent = False
                if email and camp.get("lead_capture_send_welcome_email") and self.get_mailsetu_client:
                    try:
                        ms = self.get_mailsetu_client(account["user_id"])
                        if ms and ms.configured:
                            subj = camp.get("lead_capture_email_subject") or f"Your link from @{account.get('username') or 'ViralOS'}"
                            body_text = camp.get("lead_capture_email_body") or camp.get("reward_dm_text") or "Thanks for connecting!"
                            attach_url = (camp.get("lead_capture_email_attachment_url") or "").strip()
                            if attach_url:
                                body_text = f"{body_text}\n\nResource: {attach_url}"
                            res = ms.send(
                                subject=subj,
                                text_body=body_text,
                                html_body=f"<p>{body_text.replace(chr(10), '<br>')}</p>",
                                recipients=[email],
                            )
                            welcome_sent = bool(res and not (isinstance(res, dict) and res.get("error")))
                    except Exception as exc:
                        log.warning("Lead welcome email via MailSetu failed: %s", exc)

                self.store.save_lead(
                    user_id=account["user_id"],
                    account_id=account["id"],
                    campaign_id=camp["id"],
                    recipient_ig_id=sender_id,
                    recipient_username=sender_username or pending.get("recipient_username", ""),
                    email=email,
                    phone=phone,
                    source_comment_id=pending.get("comment_id", ""),
                    welcome_email_sent=welcome_sent,
                )
                return self.deliver_reward_dm(
                    account=account,
                    campaign=camp,
                    recipient_ig_id=sender_id,
                    comment_id=pending.get("comment_id") or msg_id,
                    use_comment_id_recipient=False,
                    client=client,
                )

        # 2. Otherwise check inbound DM / Story reply trigger campaigns
        campaigns = self.store.list_campaigns(user_id=account["user_id"], account_id=account["id"])
        matched = [c for c in campaigns if campaign_matches_dm(c, text)]
        if not matched:
            return {"status": "ignored", "reason": "no_matching_dm_campaign"}

        results = []
        for camp in matched:
            if not self.store.try_claim_delivery(camp["id"], account["id"], msg_id, sender_id):
                results.append({"campaign_id": camp["id"], "status": "duplicate_skipped"})
                continue
            res = self.advance_funnel(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username,
                comment_id=msg_id,
                use_comment_id_recipient=False,
                client=client,
            )
            results.append({"campaign_id": camp["id"], **res})
        return {"status": "processed", "results": results}

    # ---------- FUNNEL STEPS: FOLLOW GATE -> LEAD CAPTURE -> REWARD + FOLLOW-UP ----------
    def advance_funnel(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        recipient_username: str,
        comment_id: str,
        skip_follow_gate: bool = False,
        skip_lead_capture: bool = False,
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        if campaign.get("follow_gate_enabled") and not skip_follow_gate:
            return self._run_follow_gate(
                account=account,
                campaign=campaign,
                recipient_ig_id=recipient_ig_id,
                recipient_username=recipient_username,
                comment_id=comment_id,
                is_retry=False,
                use_comment_id_recipient=use_comment_id_recipient,
                client=c,
            )
        if campaign.get("lead_capture_enabled") and not skip_lead_capture:
            return self._prompt_lead_capture(
                account=account,
                campaign=campaign,
                recipient_ig_id=recipient_ig_id,
                recipient_username=recipient_username,
                comment_id=comment_id,
                use_comment_id_recipient=use_comment_id_recipient,
                client=c,
            )
        return self.deliver_reward_dm(
            account=account,
            campaign=campaign,
            recipient_ig_id=recipient_ig_id,
            comment_id=comment_id,
            use_comment_id_recipient=use_comment_id_recipient,
            client=c,
        )

    def _run_follow_gate(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        recipient_username: str,
        comment_id: str,
        is_retry: bool = False,
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        is_following = c.check_is_following(recipient_ig_id)

        # Short retry on button tap if False on first check (Meta propagation lag)
        if is_following is False and is_retry:
            time.sleep(0.05)  # lightweight pause before final check
            is_following = c.check_is_following(recipient_ig_id)

        # Fail-open when Meta returns None (unverifiable) OR confirmed True
        if is_following is True or is_following is None:
            return self.advance_funnel(
                account=account,
                campaign=campaign,
                recipient_ig_id=recipient_ig_id,
                recipient_username=recipient_username,
                comment_id=comment_id,
                skip_follow_gate=True,
                use_comment_id_recipient=use_comment_id_recipient,
                client=c,
            )

        # Confirmed NOT following -> send Follow Gate prompt with optional Visit Profile above I'm following
        buttons: List[Dict[str, str]] = []
        owner_username = (account.get("username") or "").lstrip("@")
        if campaign.get("follow_gate_visit_profile", True) and owner_username:
            buttons.append({
                "type": "web_url",
                "title": "Visit profile",
                "url": f"https://instagram.com/{owner_username}",
            })
        buttons.append({
            "type": "postback",
            "title": (campaign.get("follow_gate_button_label") or "I'm following")[:20],
            "payload": f"followretry:{campaign['id']}:{comment_id}",
        })
        text = campaign.get("follow_gate_text") or "Follow our account first, then tap below to unlock your link!"
        outcome, _ = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_id_recipient,
            send_fn=lambda: c.send_button_template_dm(
                recipient_id=recipient_ig_id,
                text=text,
                buttons=buttons,
                comment_id=comment_id if use_comment_id_recipient else None,
            ),
        )
        if outcome == "sent":
            self.store.update_delivery_claim(campaign["id"], comment_id, status="follow_gate_sent")
        return {"status": outcome, "step": "follow_gate"}

    def _prompt_lead_capture(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        recipient_username: str,
        comment_id: str,
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        self.store.set_pending_lead(
            user_id=account["user_id"],
            account_id=account["id"],
            campaign_id=campaign["id"],
            recipient_ig_id=recipient_ig_id,
            capture_type=campaign.get("lead_capture_type") or "email",
            comment_id=comment_id,
            recipient_username=recipient_username,
            ttl_seconds=86400,
        )
        prompt_text = campaign.get("lead_capture_prompt") or "Reply with your best email address to unlock your link!"
        outcome, _ = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_id_recipient,
            send_fn=lambda: c.send_text_dm(
                recipient_id=recipient_ig_id,
                text=prompt_text,
                comment_id=comment_id if use_comment_id_recipient else None,
            ),
        )
        if outcome == "sent":
            self.store.update_delivery_claim(campaign["id"], comment_id, status="lead_prompt_sent")
        return {"status": outcome, "step": "lead_capture_prompt"}

    def deliver_reward_dm(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        comment_id: str,
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        base_url = self.get_public_base_url(account["user_id"]).rstrip("/")
        raw_buttons = campaign.get("buttons") or []
        dm_buttons = []
        for btn in raw_buttons[:3]:
            slug = btn.get("slug")
            tracked_url = f"{base_url}/r/{slug}" if slug else btn.get("url", "")
            if tracked_url:
                dm_buttons.append({
                    "type": "web_url",
                    "title": (btn.get("label") or "Open Link")[:20],
                    "url": tracked_url,
                })

        reward_text = campaign.get("reward_dm_text") or "Here is your link!"
        if dm_buttons:
            send_fn = lambda: c.send_button_template_dm(
                recipient_id=recipient_ig_id,
                text=reward_text,
                buttons=dm_buttons,
                comment_id=comment_id if use_comment_id_recipient else None,
                allow_plain_text_fallback=True,
            )
        else:
            send_fn = lambda: c.send_text_dm(
                recipient_id=recipient_ig_id,
                text=reward_text,
                comment_id=comment_id if use_comment_id_recipient else None,
            )

        outcome, _ = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_dm_flag(use_comment_id_recipient),
            send_fn=send_fn,
        )
        if outcome == "sent":
            self.store.update_delivery_claim(campaign["id"], comment_id, status="reward_sent")
            # Optional delayed follow-up DM (0–1440 min)
            if campaign.get("followup_dm_enabled") and (campaign.get("followup_dm_text") or "").strip():
                delay_min = max(0, min(1440, int(campaign.get("followup_dm_delay_minutes") or 0)))
                self.store.enqueue_job(
                    job_type="followup_dm",
                    payload={
                        "campaign_id": campaign["id"],
                        "recipient_ig_id": recipient_ig_id,
                        "text": campaign["followup_dm_text"].strip(),
                    },
                    user_id=account["user_id"],
                    account_id=account["id"],
                    campaign_id=campaign["id"],
                    run_after=time.time() + (delay_min * 60),
                )
        return {"status": outcome, "step": "reward_dm"}

    def handle_followup_dm(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        recipient_ig_id = str(payload.get("recipient_ig_id") or "")
        text = str(payload.get("text") or "").strip()
        if not recipient_ig_id or not text:
            return {"status": "ignored"}
        allowed, hold_until, reason = self.check_rate_limit(account["id"], is_comment_dm=False)
        if not allowed:
            return {"status": "hold", "run_after": hold_until, "reason": reason}
        client = self.client_factory(account)
        client.send_text_dm(recipient_ig_id, text)
        self.store.record_rate_event(account["id"], "dm_sent")
        return {"status": "sent", "step": "followup_dm"}


def use_comment_dm_flag(use_comment_id_recipient: bool) -> bool:
    return bool(use_comment_id_recipient)
