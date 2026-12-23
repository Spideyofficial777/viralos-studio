"""Multi-step Comment-to-DM & Growth Automation Funnel Engine (GramSetu-aligned production logic)."""
import hashlib
import logging
import os
import random
import re
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional, Tuple

from .meta_api import MetaAPIError, MetaGraphClient, RateLimitError
from .store import InstagramStore
from config import cfg

log = logging.getLogger("viralos.instagram.funnel")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"(?:\+?\d[\d\s\-().]{6,18}\d)")

META_HOURLY_DM_CAP = 750
RATE_LIMIT_PAUSE_SEC = 900  # 15 minutes on Meta 4/17/368/613/80002
REWARDED_RE_TAP_COOLDOWN_SEC = 15.0
FOLLOW_CONFIRM_PHRASES = (
    "i'm following", "im following", "i've followed", "ive followed",
    "followed", "following", "done", "verified", "check",
)


def _normalize_dm_text(text: str) -> str:
    s = str(text or "").replace("\u2019", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", s.strip()).lower()

DEFAULT_NON_CLICKER_MESSAGE = (
    "Hey {username}! Just checking in — here's your link again in case you missed it:"
)


def comment_dm_max_per_hour() -> int:
    try:
        return cfg.COMMENT_DM_MAX_PER_HOUR
    except ValueError:
        return 90


def follow_recheck_delays_sec() -> List[int]:
    """GramSetu propagation-lag recheck schedule (default 20s, then 40s)."""
    return cfg.FOLLOW_RECHECK_DELAYS_SEC
    if not raw:
        return []
    out: List[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            val = int(part)
            if val > 0:
                out.append(val)
        except ValueError:
            continue
    return out


def hash_recipient_id(recipient_ig_id: str) -> str:
    """16-char deterministic recipient token for click attribution (?r=...)."""
    return hashlib.sha256(str(recipient_ig_id).encode("utf-8")).hexdigest()[:16]


def render_message(
    template: str,
    username: str = "",
    tracked_url: str = "",
    strip_link: bool = False,
) -> str:
    """Personalize {username} and optionally replace or strip {link} (GramSetu tracking/message.ts)."""
    if not template:
        return ""
    handle = (username or "").strip().lstrip("@") or "there"
    out = re.sub(r"\{username\}", handle, template, flags=re.IGNORECASE)
    if strip_link:
        out = re.sub(r"\s*\{link\}\s*", " ", out, flags=re.IGNORECASE).strip()
    elif tracked_url:
        out = re.sub(r"\{link\}", tracked_url, out, flags=re.IGNORECASE)
    return out.strip()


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


def _is_latin_char(ch: str) -> bool:
    try:
        return "LATIN" in unicodedata.name(ch, "")
    except Exception:
        return False


def _fold_latin_diacritics(text: str) -> str:
    """Remove diacritics from Latin letters only, preserving Devanagari/Arabic/CJK marks."""
    out: List[str] = []
    base_is_latin = False
    for ch in unicodedata.normalize("NFD", text):
        cat = unicodedata.category(ch)
        if cat.startswith("M"):
            if not base_is_latin:
                out.append(ch)
            continue
        base_is_latin = _is_latin_char(ch)
        out.append(ch)
    return unicodedata.normalize("NFC", "".join(out))


def _normalize_for_keyword_match(text: str) -> str:
    """Strip emojis & punctuation while preserving Unicode letters, numbers, and combining marks."""
    kept: List[str] = []
    for ch in text or "":
        cat = unicodedata.category(ch)
        if cat[0] in ("L", "N", "M") or ch.isspace():
            kept.append(ch)
        else:
            kept.append(" ")
    cleaned = re.sub(r"\s+", " ", "".join(kept)).strip()
    return _fold_latin_diacritics(cleaned).lower()


def _is_numeric_like_keyword(cleaned_kw: str) -> bool:
    return bool(re.fullmatch(r"[0-9oO]+", cleaned_kw))


def matches_keywords(text: str, keyword_mode: str, keywords: List[str], match_mode: str = "whole_word") -> bool:
    """Unicode-aware keyword matcher with Latin diacritic folding and numeric O/0 homoglyph folding."""
    if (keyword_mode or "specific").lower() == "any":
        return True
    cleaned_text = _normalize_for_keyword_match(text or "")
    if not cleaned_text or not keywords:
        return False

    for kw in keywords:
        cleaned_kw = _normalize_for_keyword_match(kw or "")
        if not cleaned_kw:
            continue
        numeric_like = _is_numeric_like_keyword(cleaned_kw)
        cmp_text = re.sub(r"o", "0", cleaned_text, flags=re.IGNORECASE) if numeric_like else cleaned_text
        cmp_kw = re.sub(r"o", "0", cleaned_kw, flags=re.IGNORECASE) if numeric_like else cleaned_kw

        if match_mode == "partial":
            if cmp_kw in cmp_text:
                return True
        else:
            # Word boundaries: whitespace or string edges (punctuation was already normalized to spaces)
            pattern = r"(?:^|\s)" + re.escape(cmp_kw) + r"(?:$|\s)"
            if re.search(pattern, cmp_text, flags=re.IGNORECASE):
                return True
    return False


def campaign_matches_comment(
    campaign: Dict[str, Any],
    media_id: str,
    comment_text: str,
    original_media_id: str = "",
    now: Optional[float] = None,
) -> bool:
    if InstagramStore.compute_schedule_badge(campaign, now=now) != "Active":
        return False
    ttype = campaign.get("trigger_type") or "any_post"
    if ttype == "next_reel":
        return False  # Waiting for next published reel to attach
    if ttype == "specific_post":
        target = str(campaign.get("target_media_id") or "").strip()
        if not target:
            return False
        candidates = {str(media_id or "").strip()}
        if original_media_id:
            candidates.add(str(original_media_id).strip())
        if target not in candidates:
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
        self._last_rewarded_reply_ts: Dict[tuple, float] = {}

    @staticmethod
    def _default_client_factory(account: Dict[str, Any]) -> MetaGraphClient:
        return MetaGraphClient(
            instagram_id=account["instagram_id"],
            access_token=account["access_token"],
            meta_login=account.get("meta_login", "INSTAGRAM"),
        )

    def _resolve_username(self, client: MetaGraphClient, recipient_ig_id: str, known_username: str = "") -> str:
        if known_username and known_username.strip():
            return known_username.strip()
        getter = getattr(client, "get_user_username", None)
        if callable(getter):
            try:
                return getter(recipient_ig_id) or ""
            except Exception:
                return ""
        return ""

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
        """Execute a DM send with rate-limit pause, block-detector (100/2534001), and ambiguous code=1 handling."""
        try:
            res = send_fn()
            self.store.record_rate_event(account["id"], "dm_sent")
            if is_comment_dm:
                self.store.record_rate_event(account["id"], "comment_dm_sent")
                self.store.clear_block_events(account["id"])
            return "sent", res
        except RateLimitError as exc:
            until_ts = time.time() + RATE_LIMIT_PAUSE_SEC
            self.store.set_account_dm_block(
                account["id"],
                until_ts,
                reason=f"Paused 15m after Meta rate limit (code={exc.code})",
            )
            log.warning("Account %s paused 15m after Meta rate limit code=%s", account["id"], exc.code)
            return "rate_limited", {"run_after": until_ts, "error": str(exc)}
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
        original_media_id = str(event.get("original_media_id") or "")
        comment_text = str(event.get("text") or "")
        from_id = str(event.get("from_id") or "")
        from_username = str(event.get("from_username") or "")

        # Self-comment filtering: never reply to or DM the account's own comments
        if not comment_id or not from_id or from_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "self_or_invalid_comment"}

        campaigns = self.store.list_campaigns(user_id=account["user_id"], account_id=account["id"])
        matched = [
            c for c in campaigns
            if campaign_matches_comment(c, media_id, comment_text, original_media_id=original_media_id)
        ]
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
            claimed = self.store.try_claim_delivery(
                camp["id"], account["id"], comment_id, from_id, recipient_username=from_username
            )
            if not claimed:
                results.append({"campaign_id": camp["id"], "status": "duplicate_skipped"})
                continue

            # Optional randomized public comment reply — decoupled from DM leg (GramSetu)
            if camp.get("public_reply_enabled") and camp.get("public_replies"):
                reply_text = render_message(random.choice(camp["public_replies"]), username=from_username)
                try:
                    client.reply_to_comment(comment_id, reply_text)
                    self.store.mark_public_reply_sent(camp["id"], comment_id)
                except Exception as exc:
                    log.warning("Public comment reply failed (comment=%s): %s", comment_id, exc)

            # Meta allows strictly ONE private reply per comment across ALL campaigns (GramSetu)
            if self.store.has_any_comment_dm_sent(account["id"], comment_id, exclude_campaign_id=camp["id"]):
                self.store.update_delivery_claim(
                    camp["id"],
                    comment_id,
                    status="skipped_dedup",
                    error="Another campaign already sent the single private reply Meta allows for this comment",
                )
                results.append({"campaign_id": camp["id"], "status": "skipped_dedup"})
                continue

            # Step 1: Optional Opening DM with 1 postback button
            # (5-min read-receipt fallback is scheduled ONLY when Meta sends a messaging[].read event!)
            if camp.get("opening_dm_enabled"):
                next_action = "followcheck" if camp.get("follow_gate_enabled") else "reveal"
                payload_str = f"{next_action}:{camp['id']}:open:{comment_id}"
                open_text = render_message(
                    camp.get("opening_dm_text") or "Tap the button below to get your link!",
                    username=from_username,
                    strip_link=True,
                )
                btn_label = (camp.get("opening_dm_button_label") or "Send me the link")[:20]

                outcome, meta = self._send_with_safety(
                    account, camp["id"], comment_id, from_id, is_comment_dm=True,
                    send_fn=lambda: client.send_button_template_dm(
                        recipient_id=from_id,
                        text=open_text,
                        buttons=[{"type": "postback", "title": btn_label, "payload": payload_str}],
                        comment_id=comment_id,
                    ),
                )
                if outcome == "rate_limited":
                    return {"status": "hold", "run_after": meta["run_after"], "reason": meta["error"]}
                if outcome == "sent":
                    self.store.update_delivery_claim(camp["id"], comment_id, status="opening_sent")
                results.append({"campaign_id": camp["id"], "status": outcome, "step": "opening_dm"})
            else:
                res = self.advance_funnel(
                    account=account,
                    campaign=camp,
                    recipient_ig_id=from_id,
                    recipient_username=from_username,
                    comment_id=comment_id,
                    use_comment_id_recipient=True,
                    is_comment_initial=True,
                    client=client,
                )
                if res.get("status") == "hold":
                    return res
                results.append({"campaign_id": camp["id"], **res})
        return {"status": "processed", "results": results}

    # ---------- READ RECEIPT WEBHOOK -> SCHEDULE 5-MIN FALLBACK ----------
    def handle_read_receipt_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        """GramSetu read-receipt handler: schedule 5-min fallback ONLY after user actually reads Opening DM."""
        sender_id = str(event.get("sender_id") or "")
        if not sender_id or sender_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "self_or_empty_read"}

        opening_claims = self.store.get_opening_sent_claims_for_recipient(account["id"], sender_id)
        if not opening_claims:
            return {"status": "ignored", "reason": "no_pending_opening_dm", "scheduled": 0}

        scheduled = 0
        for claim in opening_claims:
            camp = self.store.get_campaign(claim["campaign_id"], user_id=account["user_id"])
            if not camp or not camp.get("opening_dm_enabled"):
                continue
            if InstagramStore.compute_schedule_badge(camp) != "Active":
                continue
            if not self.store.mark_fallback_scheduled(camp["id"], claim["comment_id"]):
                continue
            fb_mins = max(1, int(camp.get("opening_dm_fallback_minutes") or 5))
            self.store.enqueue_job(
                job_type="read_receipt_fallback",
                payload={
                    "campaign_id": camp["id"],
                    "comment_id": claim["comment_id"],
                    "recipient_ig_id": sender_id,
                    "recipient_username": claim.get("recipient_username") or "",
                },
                user_id=account["user_id"],
                account_id=account["id"],
                campaign_id=camp["id"],
                run_after=time.time() + (fb_mins * 60),
            )
            scheduled += 1
        return {"status": "scheduled" if scheduled else "ignored", "scheduled": scheduled}

    # ---------- POSTBACK & READ-RECEIPT FALLBACK ----------
    def handle_postback_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        payload_str = str(event.get("payload") or "")
        sender_id = str(event.get("sender_id") or "")
        sender_username = str(event.get("sender_username") or "")
        recheck_attempt = int(event.get("follow_recheck_attempt") or 0)

        if not payload_str or not sender_id or sender_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "invalid_postback"}

        parts = payload_str.split(":")
        if len(parts) < 2:
            return {"status": "ignored", "reason": "unknown_payload_format"}
        action = parts[0]
        try:
            campaign_id = int(parts[1])
        except ValueError:
            return {"status": "ignored", "reason": "bad_campaign_id"}

        from_opening_dm = False
        if len(parts) >= 3 and parts[2] == "open":
            from_opening_dm = True
            comment_id = ":".join(parts[3:]) if len(parts) > 3 else f"pb:{sender_id}:{int(time.time())}"
        elif len(parts) >= 3:
            comment_id = ":".join(parts[2:])
        else:
            comment_id = f"pb:{sender_id}:{int(time.time())}"

        camp = self.store.get_campaign(campaign_id, user_id=account["user_id"])
        if not camp:
            return {"status": "ignored", "reason": "campaign_not_found"}

        client = self.client_factory(account)
        sender_username = self._resolve_username(client, sender_id, sender_username)

        existing_claim = self.store.get_delivery_claim(campaign_id, comment_id)
        if existing_claim and existing_claim.get("status") == "reward_sent" and action in ("followcheck", "followretry", "reveal"):
            return self._handle_already_rewarded_tap(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username or existing_claim.get("recipient_username", ""),
                comment_id=comment_id,
                client=client,
            )

        if action in ("followcheck", "followretry"):
            return self._run_follow_gate(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username,
                comment_id=comment_id,
                is_retry=(action == "followretry" or (action == "followcheck" and not from_opening_dm)),
                from_opening_dm=from_opening_dm,
                recheck_attempt=recheck_attempt,
                postback_payload=payload_str,
                use_comment_id_recipient=False,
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
                from_opening_dm=from_opening_dm,
                client=client,
            )
        return {"status": "ignored", "reason": f"unhandled_action:{action}"}

    def handle_read_receipt_fallback(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        """GramSetu speculative read fallback: strict follow gate (no fail-open), no lead bypass, silent on closed window."""
        campaign_id = int(payload["campaign_id"])
        comment_id = str(payload["comment_id"])
        recipient_ig_id = str(payload["recipient_ig_id"])
        claim = self.store.get_delivery_claim(campaign_id, comment_id)
        # Only fire fallback if user hasn't already moved past opening_sent
        if not claim or claim.get("status") != "opening_sent" or claim.get("dm_delivery_unconfirmed"):
            return {"status": "skipped", "reason": "already_progressed"}

        camp = self.store.get_campaign(campaign_id, user_id=account["user_id"])
        if not camp or InstagramStore.compute_schedule_badge(camp) != "Active":
            return {"status": "skipped", "reason": "campaign_inactive"}

        client = self.client_factory(account)
        recipient_username = self._resolve_username(
            client, recipient_ig_id, str(payload.get("recipient_username") or claim.get("recipient_username") or "")
        )

        # Strict follow-gate on fallback: NEVER fail open when Meta returns None (consent required before tap)
        if camp.get("follow_gate_enabled"):
            follows = client.check_is_following(recipient_ig_id)
            if follows is not True:
                return {"status": "skipped", "reason": "follow_not_confirmed_on_fallback"}

        # Never bypass lead capture on speculative fallback
        if camp.get("lead_capture_enabled") and not self.store.has_captured_lead(camp["id"], recipient_ig_id):
            return {"status": "skipped", "reason": "lead_capture_requires_interaction"}

        try:
            return self.deliver_reward_dm(
                account=account,
                campaign=camp,
                recipient_ig_id=recipient_ig_id,
                recipient_username=recipient_username,
                comment_id=comment_id,
                use_comment_id_recipient=False,
                client=client,
            )
        except MetaAPIError as exc:
            # Expected when user only read the opening DM without tapping/replying (24h window closed)
            log.info("Read-receipt fallback skipped (messaging window closed): %s", exc)
            return {"status": "skipped", "reason": "window_closed_on_fallback"}

    # ---------- INBOUND DM / STORY REPLY + LEAD CAPTURE ----------
    def handle_dm_event(self, account: Dict[str, Any], event: Dict[str, Any]) -> Dict[str, Any]:
        sender_id = str(event.get("sender_id") or "")
        sender_username = str(event.get("sender_username") or "")
        text = str(event.get("text") or "").strip()
        msg_id = str(event.get("message_id") or f"dm:{sender_id}:{int(time.time())}")

        if not sender_id or sender_id == str(account["instagram_id"]):
            return {"status": "ignored", "reason": "self_or_empty_dm"}

        client = self.client_factory(account)
        sender_username = self._resolve_username(client, sender_id, sender_username)

        # 1. Check active pending lead capture FIRST (early return on invalid reply!)
        pending = self.store.get_pending_lead(account["id"], sender_id)
        if pending:
            camp = self.store.get_campaign(pending["campaign_id"], user_id=account["user_id"])
            if camp and camp.get("lead_capture_enabled"):
                cap_type = (pending.get("capture_type") or camp.get("lead_capture_type") or "email").lower()
                email = extract_email(text) if cap_type in ("email", "both", "either") else ""
                phone = extract_phone(text) if cap_type in ("phone", "both", "either") else ""
                valid = bool(email or phone)
                if not valid:
                    # Early return on invalid reply so other DM keyword campaigns do NOT fire
                    invalid_msg = render_message(
                        camp.get("lead_capture_invalid_msg") or "Please reply with a valid email or phone number.",
                        username=sender_username or pending.get("recipient_username", ""),
                    )
                    client.send_text_dm(sender_id, invalid_msg)
                    return {"status": "lead_invalid_early_return", "campaign_id": camp["id"]}

                # Valid lead captured!
                self.store.clear_pending_lead(account["id"], sender_id)
                lead_username = sender_username or pending.get("recipient_username", "")
                welcome_sent = False
                if email and camp.get("lead_capture_send_welcome_email") and self.get_mailsetu_client:
                    try:
                        ms = self.get_mailsetu_client(account["user_id"])
                        if ms and ms.configured:
                            brand_label = f"@{account.get('username')}" if account.get("username") else "ViralOS Studio"
                            tpl_type = (camp.get("lead_capture_email_template") or "welcome").strip().lower()
                            subj = (camp.get("lead_capture_email_subject") or "").strip()
                            primary_url = self._primary_tracked_url(account["user_id"], camp, sender_id)
                            attach_url = (camp.get("lead_capture_email_attachment_url") or "").strip()
                            material_url = attach_url or primary_url
                            cta_label = (camp.get("lead_capture_email_cta_label") or "Collect Material").strip()
                            body_text = render_message(
                                camp.get("lead_capture_email_body") or camp.get("reward_dm_text") or "",
                                username=lead_username,
                                tracked_url=material_url,
                            )
                            from ViralOS.server.services.mailsetu import render_template_email
                            final_subj, text_body, html_body = render_template_email(
                                template_type=tpl_type,
                                recipient_name=lead_username or "there",
                                brand_name=brand_label,
                                subject=subj,
                                message=body_text,
                                material_url=material_url,
                                material_label=camp.get("name") or "Your Resource",
                                cta_label=cta_label,
                            )
                            res = ms.send(
                                subject=final_subj,
                                text_body=text_body,
                                html_body=html_body,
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
                    recipient_username=lead_username,
                    email=email,
                    phone=phone,
                    source_comment_id=pending.get("comment_id", ""),
                    welcome_email_sent=welcome_sent,
                )
                return self.deliver_reward_dm(
                    account=account,
                    campaign=camp,
                    recipient_ig_id=sender_id,
                    recipient_username=lead_username,
                    comment_id=pending.get("comment_id") or msg_id,
                    use_comment_id_recipient=False,
                    client=client,
                )

        # 1b. Handle Opening DM / Follow-Gate button taps delivered as plain DM text
        msg_norm = _normalize_dm_text(text)
        if hasattr(self.store, "get_pending_interactive_claims_for_recipient"):
            pending_claims = self.store.get_pending_interactive_claims_for_recipient(
                account["id"], sender_id, recipient_username=sender_username
            )
            for claim in pending_claims:
                camp = self.store.get_campaign(claim["campaign_id"], user_id=account["user_id"])
                if not camp or InstagramStore.compute_schedule_badge(camp) != "Active":
                    continue
                st = str(claim.get("status") or "").lower()
                if st == "opening_sent":
                    open_lbl = _normalize_dm_text(camp.get("opening_dm_button_label") or "Send me the link")
                    if msg_norm == open_lbl or (open_lbl and open_lbl in msg_norm) or (len(msg_norm) >= 4 and msg_norm in open_lbl):
                        return self.advance_funnel(
                            account=account,
                            campaign=camp,
                            recipient_ig_id=sender_id,
                            recipient_username=sender_username or claim.get("recipient_username", ""),
                            comment_id=claim["comment_id"],
                            skip_follow_gate=not camp.get("follow_gate_enabled"),
                            use_comment_id_recipient=False,
                            from_opening_dm=True,
                            client=client,
                        )
                elif st == "follow_gate_sent":
                    fg_lbl = _normalize_dm_text(camp.get("follow_gate_button_label") or "I'm following")
                    if msg_norm == fg_lbl or any(ph in msg_norm for ph in FOLLOW_CONFIRM_PHRASES):
                        return self._run_follow_gate(
                            account=account,
                            campaign=camp,
                            recipient_ig_id=sender_id,
                            recipient_username=sender_username or claim.get("recipient_username", ""),
                            comment_id=claim["comment_id"],
                            is_retry=True,
                            from_opening_dm=False,
                            use_comment_id_recipient=False,
                            client=client,
                        )

        # 1c. User tapped 'I've Followed ✅' (or opening button) again AFTER reward link was already delivered
        if hasattr(self.store, "get_recent_reward_sent_claim_for_recipient"):
            rewarded_claim = self.store.get_recent_reward_sent_claim_for_recipient(
                account["id"], sender_id, recipient_username=sender_username
            )
            if rewarded_claim:
                camp = self.store.get_campaign(rewarded_claim["campaign_id"], user_id=account["user_id"])
                if camp and InstagramStore.compute_schedule_badge(camp) == "Active":
                    open_lbl = _normalize_dm_text(camp.get("opening_dm_button_label") or "Send me the link")
                    fg_lbl = _normalize_dm_text(camp.get("follow_gate_button_label") or "I'm following")
                    is_repeat_tap = (
                        any(ph in msg_norm for ph in FOLLOW_CONFIRM_PHRASES)
                        or (fg_lbl and msg_norm == fg_lbl)
                        or (open_lbl and (msg_norm == open_lbl or open_lbl in msg_norm))
                    )
                    if is_repeat_tap:
                        return self._handle_already_rewarded_tap(
                            account=account,
                            campaign=camp,
                            recipient_ig_id=sender_id,
                            recipient_username=sender_username or rewarded_claim.get("recipient_username", ""),
                            comment_id=rewarded_claim.get("comment_id") or "",
                            client=client,
                        )

        # 2. Otherwise check inbound DM / Story reply trigger campaigns
        campaigns = self.store.list_campaigns(user_id=account["user_id"], account_id=account["id"])
        matched = [c for c in campaigns if campaign_matches_dm(c, text)]
        if not matched:
            return {"status": "ignored", "reason": "no_matching_dm_campaign"}

        results = []
        for camp in matched:
            if not self.store.try_claim_delivery(camp["id"], account["id"], msg_id, sender_id, recipient_username=sender_username):
                results.append({"campaign_id": camp["id"], "status": "duplicate_skipped"})
                continue
            res = self.advance_funnel(
                account=account,
                campaign=camp,
                recipient_ig_id=sender_id,
                recipient_username=sender_username,
                comment_id=msg_id,
                use_comment_id_recipient=False,
                is_comment_initial=False,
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
        is_comment_initial: bool = False,
        from_opening_dm: bool = False,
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
                is_comment_initial=is_comment_initial,
                from_opening_dm=from_opening_dm,
                use_comment_id_recipient=use_comment_id_recipient,
                client=c,
            )
        if (
            campaign.get("lead_capture_enabled")
            and not skip_lead_capture
            and not self.store.has_captured_lead(campaign["id"], recipient_ig_id)
        ):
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
            recipient_username=recipient_username,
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
        is_comment_initial: bool = False,
        from_opening_dm: bool = False,
        recheck_attempt: int = 0,
        postback_payload: str = "",
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        is_following = c.check_is_following(recipient_ig_id)

        # GramSetu rule:
        # - At comment time (before user has ever tapped a button), Meta often returns None
        #   ("User consent is required"). Only confirmed True skips the follow prompt!
        # - On a button tap (or inbound DM where conversation is open), True OR None fails
        #   open so a real follower is never trapped.
        if is_comment_initial:
            passes = is_following is True
        else:
            passes = (is_following is True) or (is_following is None)

        if passes:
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

        # GramSetu propagation-lag recheck: when user taps "I'm following" (is_retry and not
        # from_opening_dm) and Meta returns False, enqueue delayed recheck (20s -> 40s)
        # instead of sleeping 50ms in-process.
        if is_retry and not from_opening_dm and is_following is False:
            delays = follow_recheck_delays_sec()
            if recheck_attempt < len(delays):
                delay_sec = delays[recheck_attempt]
                self.store.enqueue_job(
                    job_type="postback_event",
                    payload={
                        "sender_id": recipient_ig_id,
                        "sender_username": recipient_username,
                        "payload": postback_payload or f"followretry:{campaign['id']}:{comment_id}",
                        "follow_recheck_attempt": recheck_attempt + 1,
                    },
                    user_id=account["user_id"],
                    account_id=account["id"],
                    campaign_id=campaign["id"],
                    run_after=time.time() + delay_sec,
                )
                return {
                    "status": "recheck_scheduled",
                    "step": "follow_gate",
                    "attempt": recheck_attempt + 1,
                    "delay_seconds": delay_sec,
                }

        # Confirmed NOT following (or unverifiable at comment time) -> send Follow Gate prompt
        buttons: List[Dict[str, str]] = []
        owner_username = (account.get("username") or "").lstrip("@")
        if campaign.get("follow_gate_visit_profile", True) and owner_username:
            buttons.append({
                "type": "web_url",
                "title": (campaign.get("follow_gate_visit_label") or "Visit profile")[:20],
                "url": f"https://instagram.com/{owner_username}",
            })
        buttons.append({
            "type": "postback",
            "title": (campaign.get("follow_gate_button_label") or "I'm following")[:20],
            "payload": f"followretry:{campaign['id']}:{comment_id}",
        })
        text = render_message(
            campaign.get("follow_gate_text") or "Follow our account first, then tap below to unlock your link!",
            username=recipient_username,
            strip_link=True,
        )
        outcome, meta = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_id_recipient,
            send_fn=lambda: c.send_button_template_dm(
                recipient_id=recipient_ig_id,
                text=text,
                buttons=buttons,
                comment_id=comment_id if use_comment_id_recipient else None,
            ),
        )
        if outcome == "rate_limited":
            return {"status": "hold", "run_after": meta["run_after"], "reason": meta["error"]}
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
        prompt_text = render_message(
            campaign.get("lead_capture_prompt") or "Reply with your best email address to unlock your link!",
            username=recipient_username,
            strip_link=True,
        )
        outcome, meta = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_id_recipient,
            send_fn=lambda: c.send_text_dm(
                recipient_id=recipient_ig_id,
                text=prompt_text,
                comment_id=comment_id if use_comment_id_recipient else None,
            ),
        )
        if outcome == "rate_limited":
            return {"status": "hold", "run_after": meta["run_after"], "reason": meta["error"]}
        if outcome == "sent":
            self.store.update_delivery_claim(campaign["id"], comment_id, status="lead_prompt_sent")
        return {"status": outcome, "step": "lead_capture_prompt"}

    def _build_tracked_buttons(self, user_id: int, campaign: Dict[str, Any], recipient_ig_id: str) -> List[Dict[str, str]]:
        base_url = self.get_public_base_url(user_id).rstrip("/")
        r_token = hash_recipient_id(recipient_ig_id)
        dm_buttons = []
        for btn in (campaign.get("buttons") or [])[:3]:
            slug = btn.get("slug")
            tracked_url = f"{base_url}/r/{slug}?r={r_token}" if slug else btn.get("url", "")
            if tracked_url:
                dm_buttons.append({
                    "type": "web_url",
                    "title": (btn.get("label") or "Open Link")[:20],
                    "url": tracked_url,
                })
        return dm_buttons

    def _primary_tracked_url(self, user_id: int, campaign: Dict[str, Any], recipient_ig_id: str) -> str:
        btns = self._build_tracked_buttons(user_id, campaign, recipient_ig_id)
        return btns[0]["url"] if btns else ""

    def _handle_already_rewarded_tap(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        recipient_username: str = "",
        comment_id: str = "",
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        """Reply on repeated taps after reward_sent; re-check follow status if follow_gate_enabled."""
        key = (int(campaign["id"]), str(recipient_ig_id or ""))
        now = time.time()
        last_ts = self._last_rewarded_reply_ts.get(key, 0.0)
        if now - last_ts < REWARDED_RE_TAP_COOLDOWN_SEC:
            return {"status": "already_rewarded_cooldown", "step": "reward_dm"}
        self._last_rewarded_reply_ts[key] = now

        c = client or self.client_factory(account)

        # Re-verify live follow status so unfollowed users do NOT keep getting the link
        if campaign.get("follow_gate_enabled"):
            is_following = c.check_is_following(recipient_ig_id)
            if is_following is False:
                owner_username = (account.get("username") or "").lstrip("@")
                handle = f"@{owner_username}" if owner_username else "our account"
                prompt = (
                    f"Looks like you unfollowed {handle}! "
                    f"Please follow {handle} again and tap the button below to unlock the link 👇"
                )
                fg_buttons: List[Dict[str, str]] = []
                if campaign.get("follow_gate_visit_profile", True) and owner_username:
                    fg_buttons.append({
                        "type": "web_url",
                        "title": (campaign.get("follow_gate_visit_label") or "Visit profile")[:20],
                        "url": f"https://instagram.com/{owner_username}",
                    })
                fg_buttons.append({
                    "type": "postback",
                    "title": (campaign.get("follow_gate_button_label") or "I'm following")[:20],
                    "payload": f"followretry:{campaign['id']}:{comment_id or recipient_ig_id}",
                })
                try:
                    c.send_button_template_dm(
                        recipient_id=recipient_ig_id,
                        text=prompt,
                        buttons=fg_buttons,
                        comment_id=None,
                    )
                    if comment_id:
                        self.store.update_delivery_claim(campaign["id"], comment_id, status="follow_gate_sent")
                    self.store.record_rate_event(account["id"], "dm_sent")
                    return {"status": "unfollowed_follow_gate_resent", "step": "follow_gate"}
                except Exception as exc:
                    self._last_rewarded_reply_ts.pop(key, None)
                    log.warning("Failed unfollow follow-gate reply for campaign %s user %s: %s", campaign["id"], recipient_ig_id, exc)
                    return {"status": "unfollowed_reply_failed", "error": str(exc), "step": "follow_gate"}

        dm_buttons = self._build_tracked_buttons(account["user_id"], campaign, recipient_ig_id)
        reply_text = "You've already unlocked this link! Tap the button below to open it again 👇"
        try:
            if dm_buttons:
                c.send_button_template_dm(
                    recipient_id=recipient_ig_id,
                    text=reply_text,
                    buttons=dm_buttons,
                    comment_id=None,
                    allow_plain_text_fallback=True,
                )
            else:
                c.send_text_dm(
                    recipient_id=recipient_ig_id,
                    text="You've already unlocked the link above! Check the message just above in this chat ✅",
                )
            self.store.record_rate_event(account["id"], "dm_sent")
            return {"status": "already_rewarded_resent", "step": "reward_dm"}
        except Exception as exc:
            self._last_rewarded_reply_ts.pop(key, None)
            log.warning("Failed already-rewarded reply for campaign %s user %s: %s", campaign["id"], recipient_ig_id, exc)
            return {"status": "already_rewarded_reply_failed", "error": str(exc), "step": "reward_dm"}

    def deliver_reward_dm(
        self,
        account: Dict[str, Any],
        campaign: Dict[str, Any],
        recipient_ig_id: str,
        comment_id: str,
        recipient_username: str = "",
        use_comment_id_recipient: bool = False,
        client: Optional[MetaGraphClient] = None,
    ) -> Dict[str, Any]:
        c = client or self.client_factory(account)
        dm_buttons = self._build_tracked_buttons(account["user_id"], campaign, recipient_ig_id)

        raw_reward = campaign.get("reward_dm_text") or "Here is your link!"
        # Rewrite any raw target URL pasted inside reward_dm_text to its tracked /r/<slug>?r=<token> link
        for raw_btn, tracked_btn in zip((campaign.get("buttons") or [])[:3], dm_buttons):
            orig_url = (raw_btn.get("url") or "").strip()
            t_url = tracked_btn.get("url") or ""
            if orig_url and t_url:
                raw_reward = raw_reward.replace(orig_url, t_url).replace(orig_url.rstrip("/"), t_url)
        if dm_buttons:
            reward_text = render_message(raw_reward, username=recipient_username, strip_link=True) or "Here is your link!"
            send_fn = lambda: c.send_button_template_dm(
                recipient_id=recipient_ig_id,
                text=reward_text,
                buttons=dm_buttons,
                comment_id=comment_id if use_comment_id_recipient else None,
                allow_plain_text_fallback=True,
            )
        else:
            reward_text = render_message(raw_reward, username=recipient_username)
            send_fn = lambda: c.send_text_dm(
                recipient_id=recipient_ig_id,
                text=reward_text,
                comment_id=comment_id if use_comment_id_recipient else None,
            )

        outcome, meta = self._send_with_safety(
            account, campaign["id"], comment_id, recipient_ig_id, is_comment_dm=use_comment_dm_flag(use_comment_id_recipient),
            send_fn=send_fn,
        )
        if outcome == "rate_limited":
            return {"status": "hold", "run_after": meta["run_after"], "reason": meta["error"]}

        if outcome == "sent":
            self.store.update_delivery_claim(campaign["id"], comment_id, status="reward_sent")
            # Optional delayed appreciation follow-up DM (0–1440 min)
            if campaign.get("followup_dm_enabled") and (campaign.get("followup_dm_text") or "").strip():
                delay_min = max(0, min(1440, int(campaign.get("followup_dm_delay_minutes") or 0)))
                self.store.enqueue_job(
                    job_type="followup_dm",
                    payload={
                        "campaign_id": campaign["id"],
                        "recipient_ig_id": recipient_ig_id,
                        "recipient_username": recipient_username,
                        "text": campaign["followup_dm_text"].strip(),
                    },
                    user_id=account["user_id"],
                    account_id=account["id"],
                    campaign_id=campaign["id"],
                    run_after=time.time() + (delay_min * 60),
                )
            # Optional GramSetu Smart Non-Clicker Reminder (1..20 hours)
            if campaign.get("non_clicker_reminder_enabled") and dm_buttons:
                hours = max(1, min(20, int(campaign.get("non_clicker_reminder_hours") or 4)))
                self.store.enqueue_job(
                    job_type="non_clicker_reminder",
                    payload={
                        "campaign_id": campaign["id"],
                        "recipient_ig_id": recipient_ig_id,
                        "recipient_username": recipient_username,
                    },
                    user_id=account["user_id"],
                    account_id=account["id"],
                    campaign_id=campaign["id"],
                    run_after=time.time() + (hours * 3600),
                )
        return {"status": outcome, "step": "reward_dm"}

    def handle_followup_dm(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        recipient_ig_id = str(payload.get("recipient_ig_id") or "")
        recipient_username = str(payload.get("recipient_username") or "")
        text = render_message(str(payload.get("text") or "").strip(), username=recipient_username, strip_link=True)
        if not recipient_ig_id or not text:
            return {"status": "ignored"}
        allowed, hold_until, reason = self.check_rate_limit(account["id"], is_comment_dm=False)
        if not allowed:
            return {"status": "hold", "run_after": hold_until, "reason": reason}
        client = self.client_factory(account)
        try:
            client.send_text_dm(recipient_ig_id, text)
            self.store.record_rate_event(account["id"], "dm_sent")
            return {"status": "sent", "step": "followup_dm"}
        except MetaAPIError as exc:
            log.info("Follow-up DM could not be delivered (likely closed window): %s", exc)
            return {"status": "skipped", "reason": str(exc)}

    def handle_non_clicker_reminder(self, account: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
        """GramSetu Smart Non-Clicker Reminder: send link again ONLY if recipient has not clicked."""
        campaign_id = int(payload.get("campaign_id") or 0)
        recipient_ig_id = str(payload.get("recipient_ig_id") or "")
        recipient_username = str(payload.get("recipient_username") or "")
        if not campaign_id or not recipient_ig_id:
            return {"status": "ignored"}

        camp = self.store.get_campaign(campaign_id, user_id=account["user_id"])
        if not camp or not camp.get("non_clicker_reminder_enabled") or not camp.get("buttons"):
            return {"status": "skipped", "reason": "reminder_disabled"}
        if InstagramStore.compute_schedule_badge(camp) != "Active":
            return {"status": "skipped", "reason": "campaign_inactive"}

        r_token = hash_recipient_id(recipient_ig_id)
        if self.store.has_recipient_clicked(campaign_id, r_token):
            return {"status": "skipped", "reason": "already_clicked"}

        allowed, hold_until, reason = self.check_rate_limit(account["id"], is_comment_dm=False)
        if not allowed:
            return {"status": "hold", "run_after": hold_until, "reason": reason}

        client = self.client_factory(account)
        recipient_username = self._resolve_username(client, recipient_ig_id, recipient_username)
        dm_buttons = self._build_tracked_buttons(account["user_id"], camp, recipient_ig_id)
        reminder_text = render_message(
            camp.get("non_clicker_reminder_text") or DEFAULT_NON_CLICKER_MESSAGE,
            username=recipient_username,
            strip_link=True,
        )
        try:
            client.send_button_template_dm(
                recipient_id=recipient_ig_id,
                text=reminder_text,
                buttons=dm_buttons,
                comment_id=None,
                allow_plain_text_fallback=True,
            )
            self.store.record_rate_event(account["id"], "dm_sent")
            return {"status": "sent", "step": "non_clicker_reminder"}
        except MetaAPIError as exc:
            log.info("Non-clicker reminder skipped: %s", exc)
            return {"status": "skipped", "reason": str(exc)}


def use_comment_dm_flag(use_comment_id_recipient: bool) -> bool:
    return bool(use_comment_id_recipient)
