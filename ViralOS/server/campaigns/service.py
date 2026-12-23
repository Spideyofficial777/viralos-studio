"""Core automation engine for Zero-Touch Instagram Comment-to-DM Campaigns."""
from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional

from ViralOS.server.campaigns.models import CampaignStore, DEFAULT_PUBLIC_REPLIES
from ViralOS.server.instagram.meta_api import MetaGraphClient

log = logging.getLogger("viralos.campaigns.service")

URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
MD_LINK_RE = re.compile(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$")

MAX_FOLLOW_RETRIES = 3
COMPLETED_RE_TAP_COOLDOWN_SEC = 15.0
FOLLOW_CONFIRM_PHRASES = (
    "i've followed",
    "ive followed",
    "i'm following",
    "im following",
    "followed",
    "following",
    "done",
    "verified",
    "check",
)


def _normalize_dm_text(text: str) -> str:
    """Normalize whitespace, case, and curly apostrophes for button-tap text matching."""
    s = str(text or "").replace("\u2019", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", s.strip()).lower()


def clean_url(raw_url: str) -> str:
    """Normalize a URL, unwrapping accidental Markdown [label](url) syntax."""
    s = str(raw_url or "").strip()
    if not s:
        return ""
    m = MD_LINK_RE.match(s)
    if m:
        s = m.group(2).strip()
    return s


def strip_raw_urls(text: str) -> str:
    """Strictly remove any raw http(s):// or www. URLs from DM body text."""
    cleaned = URL_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def keyword_matches(comment_text: str, keyword: str) -> bool:
    """Case-insensitive keyword matching (supports '*' wildcard or whole-word/token match)."""
    kw = str(keyword or "").strip()
    if not kw:
        return False
    if kw == "*":
        return True
    text = str(comment_text or "").strip()
    if not text:
        return False
    # Support comma-separated keywords if provided
    parts = [p.strip() for p in kw.split(",") if p.strip()]
    for part in parts:
        pat = r"(?i)(?:^|[\s\W])" + re.escape(part) + r"(?:$|[\s\W])"
        if re.search(pat, text):
            return True
    return False


class CampaignService:
    """Orchestrates Drive-sidecar auto-creation, 10-comment threshold + backfill, Opening DM + 5-min read fallback, Follow-Gate, Button-Only DM links, and /c/ Click Tracking."""

    def __init__(
        self,
        store: CampaignStore,
        ig_store: Any = None,
        client_factory: Optional[Callable[[int, str], Optional[MetaGraphClient]]] = None,
        get_public_base_url: Optional[Callable[[int], str]] = None,
        pace_delay_sec: float = 0.35,
        rng: Optional[random.Random] = None,
    ):
        self.store = store
        self.ig_store = ig_store
        self._client_factory = client_factory
        self._get_public_base_url = get_public_base_url
        self.pace_delay_sec = max(0.0, float(pace_delay_sec))
        self.rng = rng or random.Random()
        self._last_completed_reply_ts: Dict[tuple, float] = {}

    # ------------------------------------------------------------------
    # Account & Graph Client Resolution (Strictly Per-User & Per-Account)
    # ------------------------------------------------------------------
    def _resolve_active_ig_account(self, user_id: int, ig_account_id: str = "") -> Dict[str, str]:
        """Resolve the user's own IG account metadata strictly scoped to user_id."""
        if self.ig_store is not None:
            try:
                if ig_account_id:
                    accs = self.ig_store.list_accounts(int(user_id))
                    for a in accs:
                        if str(a.get("instagram_id") or "") == str(ig_account_id):
                            return {
                                "ig_account_id": str(a.get("instagram_id") or ""),
                                "ig_username": str(a.get("username") or "").lstrip("@"),
                            }
                active = self.ig_store.get_active_account(int(user_id), include_token=False)
                if active:
                    return {
                        "ig_account_id": str(active.get("instagram_id") or ""),
                        "ig_username": str(active.get("username") or "").lstrip("@"),
                    }
            except Exception as exc:
                log.warning("Could not resolve active IG account for user %s: %s", user_id, exc)
        return {"ig_account_id": str(ig_account_id or "").strip(), "ig_username": ""}

    def _get_client(self, user_id: int, ig_account_id: str) -> Optional[MetaGraphClient]:
        if self._client_factory is not None:
            return self._client_factory(int(user_id), str(ig_account_id or ""))
        if self.ig_store is None:
            return None
        try:
            accs = self.ig_store.list_accounts(int(user_id), include_token=True)
            for a in accs:
                if str(a.get("instagram_id") or "") == str(ig_account_id):
                    tok = a.get("access_token") or ""
                    if tok:
                        return MetaGraphClient(
                            instagram_id=str(a["instagram_id"]),
                            access_token=tok,
                            meta_login=a.get("meta_login") or "INSTAGRAM",
                        )
            active = self.ig_store.get_active_account(int(user_id), include_token=True)
            if active and (not ig_account_id or str(active.get("instagram_id") or "") == str(ig_account_id)):
                tok = active.get("access_token") or ""
                if tok:
                    return MetaGraphClient(
                        instagram_id=str(active["instagram_id"]),
                        access_token=tok,
                        meta_login=active.get("meta_login") or "INSTAGRAM",
                    )
        except Exception as exc:
            log.warning("Could not build MetaGraphClient for user=%s acct=%s: %s", user_id, ig_account_id, exc)
        return None

    def _get_client_for_account(self, ig_account_id: str) -> Optional[MetaGraphClient]:
        """Resolve a MetaGraphClient when only ig_account_id is known (e.g. inbound DM webhook)."""
        acct = str(ig_account_id or "").strip()
        if not acct:
            return None
        # Try to find any campaign for this account to get user_id for client_factory
        try:
            active = self.store.list_active_campaigns_all(limit=100)
            for c in active:
                if str(c.get("ig_account_id") or "").strip() == acct:
                    cli = self._get_client(int(c["user_id"]), acct)
                    if cli is not None:
                        return cli
        except Exception:
            pass
        if self.ig_store is not None and hasattr(self.ig_store, "get_accounts_by_instagram_id"):
            try:
                accs = self.ig_store.get_accounts_by_instagram_id(acct, include_token=True)
                for a in accs or []:
                    tok = a.get("access_token") or ""
                    if tok:
                        return MetaGraphClient(
                            instagram_id=str(a["instagram_id"]),
                            access_token=tok,
                            meta_login=a.get("meta_login") or "INSTAGRAM",
                        )
            except Exception:
                pass
        return None

    # ------------------------------------------------------------------
    # 1. Drive .json Sidecar Auto-Creation on Publish
    # ------------------------------------------------------------------
    def auto_create_from_drive_publish(
        self,
        user_id: int,
        media_id: str,
        post_title: str,
        sidecar_meta: Optional[Dict[str, Any]],
        ig_account_id: str = "",
        ig_username: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Parse Drive .json sidecar fields merged with the user+account's campaign_settings and create a campaign."""
        meta = sidecar_meta if isinstance(sidecar_meta, dict) else {}
        keyword = str(meta.get("comment_keyword") or "").strip()
        source_url = clean_url(meta.get("source_url") or "")
        if not keyword and not source_url:
            return None

        acct_info = self._resolve_active_ig_account(user_id, ig_account_id=ig_account_id)
        resolved_acct_id = ig_account_id or acct_info["ig_account_id"]
        resolved_username = ig_username or acct_info["ig_username"]

        settings = self.store.get_settings(user_id, resolved_acct_id)

        # Resolve public_replies with fallback to single public_reply -> account settings defaults
        raw_replies = meta.get("public_replies")
        replies: List[str] = []
        if isinstance(raw_replies, list):
            replies = [str(x).strip() for x in raw_replies if str(x).strip()]
        if not replies and meta.get("public_reply"):
            single = str(meta.get("public_reply") or "").strip()
            if single:
                replies = [single]
        if not replies:
            replies = list(settings.get("default_public_replies") or DEFAULT_PUBLIC_REPLIES)

        dm_message = strip_raw_urls(
            str(meta.get("dm_message") or "Hey! Here is the link from today's reel. Tap the button below to access it instantly.")
        )
        dm_button_title = str(meta.get("dm_button_title") or settings.get("dm_button_title") or "Get Link").strip()[:20]

        follow_required = (
            bool(meta["follow_required"])
            if "follow_required" in meta and meta["follow_required"] is not None
            else bool(settings["follow_required"])
        )
        opening_dm_enabled = (
            bool(meta["opening_dm_enabled"])
            if "opening_dm_enabled" in meta and meta["opening_dm_enabled"] is not None
            else bool(settings["opening_dm_enabled"])
        )
        opening_dm_text = str(meta.get("opening_dm_text") or settings["opening_dm_text"]).strip()
        opening_dm_button = str(meta.get("opening_dm_button") or settings["opening_dm_button"]).strip()[:20]
        opening_dm_fallback_minutes = int(
            meta["opening_dm_fallback_minutes"]
            if "opening_dm_fallback_minutes" in meta and meta["opening_dm_fallback_minutes"] is not None
            else settings["opening_dm_fallback_minutes"]
        )
        threshold = int(
            meta["auto_live_threshold"]
            if "auto_live_threshold" in meta and meta["auto_live_threshold"] is not None
            else settings["auto_live_threshold"]
        )
        threshold = max(0, threshold)

        click_tracking_enabled = (
            bool(meta["click_tracking_enabled"])
            if "click_tracking_enabled" in meta and meta["click_tracking_enabled"] is not None
            else bool(settings.get("click_tracking_enabled", True))
        )
        revenue_per_click = float(
            meta["revenue_per_click"]
            if "revenue_per_click" in meta and meta["revenue_per_click"] is not None
            else settings.get("default_revenue_per_click", 0.0)
        )

        camp = self.store.create_campaign(
            {
                "user_id": int(user_id),
                "ig_account_id": resolved_acct_id,
                "ig_username": resolved_username,
                "media_id": str(media_id).strip(),
                "post_title": str(post_title or "").strip(),
                "comment_keyword": keyword or "LINK",
                "any_comment_dm": bool(meta.get("any_comment_dm", False)),
                "source_url": source_url,
                "dm_message": dm_message,
                "dm_button_title": dm_button_title,
                "public_replies": replies,
                "follow_required": follow_required,
                "opening_dm_enabled": opening_dm_enabled,
                "opening_dm_text": opening_dm_text,
                "opening_dm_button": opening_dm_button,
                "opening_dm_fallback_minutes": max(1, opening_dm_fallback_minutes),
                "auto_live_threshold": threshold,
                "click_tracking_enabled": click_tracking_enabled,
                "revenue_per_click": max(0.0, revenue_per_click),
                "status": "LIVE" if threshold == 0 else "WAITING_THRESHOLD",
            }
        )
        self.sync_preexisting_comments_on_create(camp)
        camp = self.store.get_campaign(camp["id"], user_id=int(user_id)) or camp
        log.info(
            "Auto-created Zero-Touch campaign #%s for user=%s acct=%s media=%s status=%s (threshold=%s, comments=%s)",
            camp["id"], user_id, resolved_acct_id, media_id, camp["status"], threshold, camp.get("current_comment_count", 0),
        )
        return camp

    # ------------------------------------------------------------------
    # 2. Randomized Anti-Spam Public Replies (No Consecutive Repeats)
    # ------------------------------------------------------------------
    def pick_public_reply(self, campaign: Dict[str, Any]) -> str:
        replies = campaign.get("public_replies") or []
        if not replies:
            replies = list(DEFAULT_PUBLIC_REPLIES)
        if len(replies) == 1:
            self.store.set_last_reply_index(campaign["id"], 0)
            campaign["last_reply_index"] = 0
            return replies[0]

        last_idx = int(campaign.get("last_reply_index") if campaign.get("last_reply_index") is not None else -1)
        candidates = [i for i in range(len(replies)) if i != last_idx]
        chosen_idx = self.rng.choice(candidates)
        self.store.set_last_reply_index(campaign["id"], chosen_idx)
        campaign["last_reply_index"] = chosen_idx
        return replies[chosen_idx]

    # ------------------------------------------------------------------
    # 3. Comment Webhook Handling + 10-Comment Auto-Live Threshold
    # ------------------------------------------------------------------
    def handle_comment_event(
        self,
        entry_ig_id: str,
        media_id: str,
        comment_id: str,
        ig_user_id: str,
        ig_username: str,
        comment_text: str,
    ) -> Dict[str, Any]:
        acct_id = str(entry_ig_id or "").strip()
        mid = str(media_id or "").strip()
        commenter_id = str(ig_user_id or "").strip()

        if not acct_id or not mid or not commenter_id or commenter_id == acct_id:
            return {"handled": False, "reason": "ignored_self_or_invalid"}

        campaign = self.store.get_campaign_by_media(acct_id, mid)
        if not campaign:
            return {"handled": False, "reason": "no_campaign"}

        if campaign["status"] == "PAUSED":
            return {"handled": False, "reason": "paused", "campaign_id": campaign["id"]}

        # Track live comment count on the Reel (deduplicated by comment_id)
        new_count = self.store.increment_comment_count(campaign["id"], comment_id=comment_id)
        campaign["current_comment_count"] = new_count

        matched = bool(campaign.get("any_comment_dm")) or keyword_matches(comment_text, campaign["comment_keyword"])
        state = None
        if matched:
            state = self.store.create_dm_state_if_new(
                campaign_id=campaign["id"],
                user_id=campaign["user_id"],
                ig_account_id=acct_id,
                ig_user_id=commenter_id,
                ig_username=ig_username,
                comment_id=comment_id,
                comment_text=comment_text,
                status="BUFFERED",
            )

        # Threshold state machine
        if campaign["status"] == "WAITING_THRESHOLD":
            if new_count >= int(campaign["auto_live_threshold"]):
                self.store.set_campaign_status(campaign["id"], "LIVE")
                campaign["status"] = "LIVE"
                backfilled = self.backfill_buffered_comments(campaign["id"])
                return {
                    "handled": True,
                    "action": "threshold_reached_and_backfilled",
                    "campaign_id": campaign["id"],
                    "comment_count": new_count,
                    "backfilled": backfilled,
                }
            return {
                "handled": True,
                "action": "buffered" if state else ("duplicate" if matched else "counted_non_matching"),
                "campaign_id": campaign["id"],
                "comment_count": new_count,
                "threshold": campaign["auto_live_threshold"],
            }

        # LIVE campaign
        if not matched:
            return {"handled": False, "reason": "keyword_mismatch", "campaign_id": campaign["id"]}
        if state is None:
            return {"handled": False, "reason": "duplicate_user", "campaign_id": campaign["id"]}

        result = self._process_eligible_state(campaign, state)
        return {"handled": True, "action": result.get("status"), "campaign_id": campaign["id"], "state": result}

    def backfill_buffered_comments(self, campaign_id: int) -> int:
        """Retroactively process all BUFFERED comments #1..#N with gentle pacing."""
        campaign = self.store.get_campaign(campaign_id)
        if not campaign or campaign["status"] != "LIVE":
            return 0
        buffered = self.store.list_buffered_states(campaign_id)
        processed = 0
        for idx, st in enumerate(buffered):
            if idx > 0 and self.pace_delay_sec > 0:
                time.sleep(self.pace_delay_sec)
            # Re-fetch campaign to preserve updated last_reply_index & pause checks
            fresh = self.store.get_campaign(campaign_id)
            if not fresh or fresh["status"] != "LIVE":
                break
            self._process_eligible_state(fresh, st)
            processed += 1
        return processed

    def go_live_now(self, user_id: int, campaign_id: int) -> Optional[Dict[str, Any]]:
        """Manual Go Live Now action scoped strictly to user_id, triggering backfill of buffered comments."""
        camp = self.store.get_campaign(campaign_id, user_id=user_id)
        if not camp:
            return None
        self.store.set_campaign_status(camp["id"], "LIVE")
        backfilled = self.backfill_buffered_comments(camp["id"])
        fresh_live = self.store.get_campaign(camp["id"], user_id=user_id)
        if fresh_live:
            client = self._get_client(fresh_live["user_id"], fresh_live["ig_account_id"])
            if client is not None and hasattr(client, "list_media_comments"):
                try:
                    sync_res = self.sync_campaign_comments(fresh_live, limit=100, max_sends=50, include_failed=False)
                    backfilled += int(sync_res.get("sent") or 0)
                except Exception as exc:
                    log.debug("go_live_now comment sync skipped for campaign #%s: %s", camp["id"], exc)
        updated = self.store.get_campaign(camp["id"], user_id=user_id)
        if updated:
            updated["backfilled"] = backfilled
            updated["stats"] = self.store.get_campaign_stats(camp["id"], campaign=updated)
        return updated

    # ------------------------------------------------------------------
    # 4. Opening DM / Follow-Gate / Button-Only Final DM Pipeline
    # ------------------------------------------------------------------
    def _process_eligible_state(self, campaign: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
        if client is None:
            return self.store.update_dm_state(
                state["id"], status="FAILED", last_error="Instagram OAuth account not connected."
            ) or state

        # Step 1: Randomized public reply to comment (if not already sent)
        comment_id = state.get("comment_id") or ""
        if comment_id and not state.get("public_reply_sent"):
            try:
                reply_msg = self.pick_public_reply(campaign)
                client.reply_to_comment(comment_id, reply_msg)
                state = self.store.update_dm_state(state["id"], public_reply_sent=1) or state
            except Exception as exc:
                log.warning("Public reply failed for comment %s: %s", comment_id, exc)

        # Step 2: Opening DM (if enabled) OR direct Follow-Gate / Final Link DM
        if campaign.get("opening_dm_enabled"):
            try:
                btn_label = (campaign.get("opening_dm_button") or "Send me the link").strip()[:20]
                payload_str = f"OPEN_DM:{campaign['id']}:{state['ig_user_id']}"
                client.send_button_template_dm(
                    recipient_id=state["ig_user_id"],
                    text=campaign.get("opening_dm_text") or "Hey! Tap the button below so I can send you the link right away 👇",
                    buttons=[{"type": "postback", "title": btn_label, "payload": payload_str}],
                    comment_id=comment_id or None,
                    allow_plain_text_fallback=False,
                )
                return self.store.update_dm_state(
                    state["id"],
                    status="OPENING_SENT",
                    opening_sent_at=time.time(),
                    opening_read_at=None,
                    last_error="",
                ) or state
            except Exception as exc:
                log.warning("Opening DM failed for campaign %s user %s: %s", campaign["id"], state["ig_user_id"], exc)
                return self.store.update_dm_state(state["id"], status="FAILED", last_error=str(exc)[:500]) or state

        # Opening DM disabled -> proceed directly to Follow-Gate / Final Link DM
        return self._advance_to_follow_or_final(campaign, state, client, use_comment_id=bool(comment_id))

    def _advance_to_follow_or_final(
        self,
        campaign: Dict[str, Any],
        state: Dict[str, Any],
        client: MetaGraphClient,
        use_comment_id: bool = False,
        is_reverify: bool = False,
    ) -> Dict[str, Any]:
        comment_ref = (state.get("comment_id") or None) if use_comment_id else None

        if campaign.get("follow_required"):
            is_following = client.check_is_following(state["ig_user_id"])
            if is_following is False:
                retries = int(state.get("follow_retry_count") or 0)
                if is_reverify:
                    retries += 1
                    if retries > MAX_FOLLOW_RETRIES:
                        if retries == MAX_FOLLOW_RETRIES + 1:
                            handle = f"@{campaign['ig_username']}" if campaign.get("ig_username") else "our account"
                            try:
                                client.send_text_dm(
                                    recipient_id=state["ig_user_id"],
                                    text=(
                                        f"Looks like Instagram still hasn't updated your follow for {handle}. "
                                        "Wait a moment after following and tap the button again 👇"
                                    ),
                                )
                            except Exception as exc:
                                log.debug("Final follow-gate reminder DM failed: %s", exc)
                        return self.store.update_dm_state(
                            state["id"],
                            status="WAITING_FOLLOW",
                            follow_retry_count=retries,
                            last_error="Max follow-gate retries reached.",
                        ) or state

                handle = f"@{campaign['ig_username']}" if campaign.get("ig_username") else "our account"
                if is_reverify:
                    prompt = (
                        f"Looks like you haven't followed {handle} yet! "
                        "Tap Follow on our profile and hit the button below once done 👇"
                    )
                else:
                    prompt = (
                        f"Please follow {handle} first so I can unlock the link for you! "
                        "Once done, tap the button below 👇"
                    )
                verify_payload = f"VERIFY_FOLLOW:{campaign['id']}:{state['ig_user_id']}"
                fg_buttons: List[Dict[str, str]] = [
                    {"type": "postback", "title": "I've Followed ✅", "payload": verify_payload}
                ]
                owner_uname = str(campaign.get("ig_username") or "").strip().lstrip("@")
                if owner_uname:
                    fg_buttons.append({
                        "type": "web_url",
                        "title": "Visit Profile",
                        "url": f"https://instagram.com/{owner_uname}",
                    })
                try:
                    client.send_button_template_dm(
                        recipient_id=state["ig_user_id"],
                        text=prompt,
                        buttons=fg_buttons,
                        comment_id=comment_ref,
                        allow_plain_text_fallback=False,
                    )
                    return self.store.update_dm_state(
                        state["id"],
                        status="WAITING_FOLLOW",
                        follow_retry_count=retries,
                        last_error="",
                    ) or state
                except Exception as exc:
                    return self.store.update_dm_state(state["id"], status="FAILED", last_error=str(exc)[:500]) or state
            else:
                # True (confirmed following) or None (Graph API field unavailable -> safe fail-open)
                if is_following is True:
                    state = self.store.update_dm_state(state["id"], follow_verified=1) or state

        return self._send_final_button_only_dm(campaign, state, client, comment_ref=comment_ref)

    def _build_button_target_url(self, campaign: Dict[str, Any], state: Dict[str, Any], raw_target_url: str) -> str:
        """Wrap destination URL in a per-user /c/<click_token> tracked redirect when click tracking is enabled and base URL is configured."""
        if not campaign.get("click_tracking_enabled", True) or self._get_public_base_url is None:
            return raw_target_url
        try:
            base = str(self._get_public_base_url(int(campaign["user_id"])) or "").strip().rstrip("/")
        except Exception:
            base = ""
        if not base.startswith(("http://", "https://")):
            return raw_target_url
        token = self.store.ensure_click_token(state["id"])
        return f"{base}/c/{token}"

    def _send_final_button_only_dm(
        self,
        campaign: Dict[str, Any],
        state: Dict[str, Any],
        client: MetaGraphClient,
        comment_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deliver link EXCLUSIVELY via Button Template — strictly ZERO raw URLs in body text."""
        clean_body = strip_raw_urls(campaign.get("dm_message") or "")
        if not clean_body:
            clean_body = "Here is the link you requested! Tap the button below to access it."
        btn_title = (campaign.get("dm_button_title") or "Get Link").strip()[:20]
        raw_target_url = clean_url(campaign.get("source_url") or "")
        if not raw_target_url:
            return self.store.update_dm_state(
                state["id"], status="FAILED", last_error="Campaign source_url is missing."
            ) or state

        button_url = self._build_button_target_url(campaign, state, raw_target_url)

        try:
            client.send_button_template_dm(
                recipient_id=state["ig_user_id"],
                text=clean_body,
                buttons=[{"type": "web_url", "title": btn_title, "url": button_url}],
                comment_id=comment_ref,
                allow_plain_text_fallback=False,
            )
            return self.store.update_dm_state(
                state["id"],
                status="COMPLETED",
                completed_at=time.time(),
                last_error="",
            ) or state
        except Exception as exc:
            log.warning("Final link DM failed for campaign %s user %s: %s", campaign["id"], state["ig_user_id"], exc)
            return self.store.update_dm_state(state["id"], status="FAILED", last_error=str(exc)[:500]) or state

    # ------------------------------------------------------------------
    # 5. Tracked Shortlink Click Resolution (/c/<click_token>)
    # ------------------------------------------------------------------
    def record_tracked_click(
        self,
        click_token: str,
        referrer: str = "",
        user_agent: str = "",
        remote_addr: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Record a tracked DM button click and return safe http(s) destination URL."""
        res = self.store.record_click_by_token(
            click_token=click_token,
            referrer=referrer,
            user_agent=user_agent,
            remote_addr=remote_addr,
        )
        if not res:
            return None
        dest = clean_url(res.get("destination_url") or "")
        if not dest.startswith(("http://", "https://")):
            return None
        res["destination_url"] = dest
        return res

    # ------------------------------------------------------------------
    # 6. Postback / Quick-Reply & Read-Receipt Webhook Handlers
    # ------------------------------------------------------------------
    def _resolve_and_rebind_dm_state(
        self,
        campaign: Dict[str, Any],
        sender_id: str,
        target_ig_uid: str = "",
        client: Optional[MetaGraphClient] = None,
    ) -> Optional[Dict[str, Any]]:
        """Look up DM state by real sender_id OR synthetic target_ig_uid (user:... / comment:...) OR username, then rebind to real sender_id."""
        campaign_id = int(campaign["id"])
        sid = str(sender_id or "").strip()
        tid = str(target_ig_uid or "").strip()

        state = self.store.get_dm_state(campaign_id, sid) if sid else None
        if not state and tid and tid != sid:
            state = self.store.get_dm_state(campaign_id, tid)
        if not state and tid.lower().startswith("comment:"):
            cid_part = tid.split(":", 1)[1].strip()
            if cid_part:
                state = self.store.get_dm_state_by_comment_id(campaign_id, cid_part)
        if not state and tid.lower().startswith("user:"):
            uname_part = tid.split(":", 1)[1].strip()
            if uname_part:
                state = self.store.get_dm_state_by_username(campaign_id, uname_part)

        resolved_uname = ""
        if not state and sid and client is not None and hasattr(client, "get_user_username"):
            try:
                resolved_uname = str(client.get_user_username(sid) or "").strip().lstrip("@")
            except Exception:
                resolved_uname = ""
            if resolved_uname:
                state = self.store.get_dm_state_by_username(campaign_id, resolved_uname)

        if state and sid and str(state.get("ig_user_id") or "").strip() != sid:
            state = self.store.rebind_dm_state_user_id(state["id"], sid, ig_username=resolved_uname) or state
        return state

    def handle_postback_or_quick_reply(self, entry_ig_id: str, sender_id: str, payload: str) -> Dict[str, Any]:
        raw = str(payload or "").strip()
        # Use maxsplit=2 so synthetic IDs containing colons (e.g. "user:vighnya_777" or "comment:123") are NOT truncated!
        parts = raw.split(":", 2)
        if len(parts) < 3:
            return {"handled": False, "reason": "unrecognized_payload"}
        action, camp_id_str, target_ig_uid = parts[0].upper(), parts[1], parts[2]
        if action not in ("OPEN_DM", "VERIFY_FOLLOW"):
            return {"handled": False, "reason": "not_campaign_action"}
        try:
            campaign_id = int(camp_id_str)
        except ValueError:
            return {"handled": False, "reason": "invalid_campaign_id"}

        campaign = self.store.get_campaign(campaign_id)
        if not campaign:
            return {"handled": False, "reason": "campaign_not_found"}
        # Strict account isolation check: webhook entry_ig_id must own this campaign
        if entry_ig_id and campaign["ig_account_id"] and str(entry_ig_id) != str(campaign["ig_account_id"]):
            return {"handled": False, "reason": "account_mismatch"}

        client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
        state = self._resolve_and_rebind_dm_state(
            campaign,
            sender_id=str(sender_id or "").strip(),
            target_ig_uid=target_ig_uid,
            client=client,
        )
        if not state:
            return {"handled": False, "reason": "state_not_found"}
        if state["status"] == "COMPLETED":
            if client is None:
                return {"handled": True, "action": "already_completed", "state": state}
            return self._send_already_completed_reply(campaign, state, client)

        if client is None:
            return {"handled": False, "reason": "no_client"}

        if action == "OPEN_DM":
            updated = self._advance_to_follow_or_final(campaign, state, client, use_comment_id=False, is_reverify=False)
            return {"handled": True, "action": "open_dm_advanced", "state": updated}

        # VERIFY_FOLLOW
        updated = self._advance_to_follow_or_final(campaign, state, client, use_comment_id=False, is_reverify=True)
        return {"handled": True, "action": "verify_follow_checked", "state": updated}

    def _send_already_completed_reply(
        self,
        campaign: Dict[str, Any],
        state: Dict[str, Any],
        client: MetaGraphClient,
    ) -> Dict[str, Any]:
        """Reply when user re-taps 'I've Followed ✅' after COMPLETED; re-check follow status if follow_required."""
        key = (int(campaign["id"]), str(state.get("ig_user_id") or ""))
        now = time.time()
        last_ts = self._last_completed_reply_ts.get(key, 0.0)
        if now - last_ts < COMPLETED_RE_TAP_COOLDOWN_SEC:
            return {"handled": True, "action": "already_completed_cooldown", "state": state}
        self._last_completed_reply_ts[key] = now

        # Re-verify live follow status so unfollowed users do NOT keep getting the link
        if campaign.get("follow_required"):
            is_following = client.check_is_following(state["ig_user_id"])
            if is_following is False:
                handle = f"@{campaign['ig_username']}" if campaign.get("ig_username") else "our account"
                prompt = (
                    f"Looks like you unfollowed {handle}! "
                    f"Please follow {handle} again and tap the button below to unlock the link 👇"
                )
                verify_payload = f"VERIFY_FOLLOW:{campaign['id']}:{state['ig_user_id']}"
                fg_buttons: List[Dict[str, str]] = [
                    {"type": "postback", "title": "I've Followed ✅", "payload": verify_payload}
                ]
                owner_uname = str(campaign.get("ig_username") or "").strip().lstrip("@")
                if owner_uname:
                    fg_buttons.append({
                        "type": "web_url",
                        "title": "Visit Profile",
                        "url": f"https://instagram.com/{owner_uname}",
                    })
                try:
                    client.send_button_template_dm(
                        recipient_id=state["ig_user_id"],
                        text=prompt,
                        buttons=fg_buttons,
                        comment_id=None,
                        allow_plain_text_fallback=False,
                    )
                    updated = self.store.update_dm_state(
                        state["id"],
                        status="WAITING_FOLLOW",
                        follow_verified=0,
                        follow_retry_count=0,
                        last_error="",
                    ) or state
                    return {"handled": True, "action": "unfollowed_follow_gate_resent", "state": updated}
                except Exception as exc:
                    self._last_completed_reply_ts.pop(key, None)
                    log.warning("Failed unfollow follow-gate reply for campaign %s user %s: %s", campaign["id"], state["ig_user_id"], exc)
                    return {"handled": True, "action": "unfollowed_reply_failed", "error": str(exc), "state": state}

        raw_target_url = clean_url(campaign.get("source_url") or "")
        btn_title = (campaign.get("dm_button_title") or "Get Link").strip()[:20]
        reply_text = "You've already unlocked this link! Tap the button below to open it again 👇"
        try:
            if raw_target_url:
                button_url = self._build_button_target_url(campaign, state, raw_target_url)
                client.send_button_template_dm(
                    recipient_id=state["ig_user_id"],
                    text=reply_text,
                    buttons=[{"type": "web_url", "title": btn_title, "url": button_url}],
                    comment_id=None,
                    allow_plain_text_fallback=False,
                )
            else:
                client.send_text_dm(
                    recipient_id=state["ig_user_id"],
                    text="You've already unlocked the link above! Check the message just above in this chat ✅",
                )
            return {"handled": True, "action": "already_completed_resent", "state": state}
        except Exception as exc:
            self._last_completed_reply_ts.pop(key, None)
            log.warning("Failed to send already-completed reply for campaign %s user %s: %s", campaign["id"], state["ig_user_id"], exc)
            return {"handled": True, "action": "already_completed_reply_failed", "error": str(exc), "state": state}

    def handle_inbound_dm_text(self, entry_ig_id: str, sender_id: str, text: str) -> Dict[str, Any]:
        """Handle button taps delivered as plain DM text (e.g. 'Get New Year Notes' or 'I've Followed ✅') or user replies."""
        acct_id = str(entry_ig_id or "").strip()
        sid = str(sender_id or "").strip()
        msg_norm = _normalize_dm_text(text)
        if not acct_id or not sid or not msg_norm:
            return {"handled": False, "reason": "empty_dm_text"}

        pending = self.store.find_pending_dm_states_for_account(acct_id, ig_user_id=sid)
        resolved_uname = ""
        if not pending:
            acct_client = self._get_client_for_account(acct_id)
            if acct_client is not None and hasattr(acct_client, "get_user_username"):
                try:
                    resolved_uname = str(acct_client.get_user_username(sid) or "").strip().lstrip("@")
                except Exception:
                    resolved_uname = ""
                if resolved_uname:
                    pending = self.store.find_pending_dm_states_for_account(
                        acct_id, ig_user_id=sid, ig_username=resolved_uname
                    )

        for st in pending:
            campaign = self.store.get_campaign(int(st["campaign_id"]))
            if not campaign or campaign.get("status") != "LIVE":
                continue
            status = str(st.get("status") or "").upper()
            open_btn = _normalize_dm_text(campaign.get("opening_dm_button") or "Send me the link")

            matched_action = None
            if status == "OPENING_SENT":
                if msg_norm == open_btn or (open_btn and open_btn in msg_norm) or (len(msg_norm) >= 4 and msg_norm in open_btn):
                    matched_action = "OPEN_DM"
            elif status == "WAITING_FOLLOW":
                if any(ph in msg_norm for ph in FOLLOW_CONFIRM_PHRASES) or (open_btn and msg_norm == open_btn):
                    matched_action = "VERIFY_FOLLOW"

            if not matched_action:
                continue

            if str(st.get("ig_user_id") or "").strip() != sid:
                st = self.store.rebind_dm_state_user_id(st["id"], sid, ig_username=resolved_uname) or st

            client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
            if client is None:
                return {"handled": False, "reason": "no_client"}

            if matched_action == "OPEN_DM":
                updated = self._advance_to_follow_or_final(campaign, st, client, use_comment_id=False, is_reverify=False)
                return {"handled": True, "action": "open_dm_text_advanced", "state": updated}

            updated = self._advance_to_follow_or_final(campaign, st, client, use_comment_id=False, is_reverify=True)
            return {"handled": True, "action": "verify_follow_text_checked", "state": updated}

        # Fallback: user tapped "I've Followed ✅" (or opening button) again AFTER final link was already sent
        if hasattr(self.store, "find_recent_completed_dm_state_for_account"):
            completed_st = self.store.find_recent_completed_dm_state_for_account(
                acct_id, ig_user_id=sid, ig_username=resolved_uname
            )
            if completed_st:
                campaign = self.store.get_campaign(int(completed_st["campaign_id"]))
                if campaign and campaign.get("status") == "LIVE":
                    open_btn = _normalize_dm_text(campaign.get("opening_dm_button") or "Send me the link")
                    is_repeat_tap = (
                        any(ph in msg_norm for ph in FOLLOW_CONFIRM_PHRASES)
                        or (open_btn and (msg_norm == open_btn or open_btn in msg_norm))
                    )
                    if is_repeat_tap:
                        if str(completed_st.get("ig_user_id") or "").strip() != sid:
                            completed_st = self.store.rebind_dm_state_user_id(completed_st["id"], sid, ig_username=resolved_uname) or completed_st
                        client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
                        if client is None:
                            return {"handled": False, "reason": "no_client"}
                        return self._send_already_completed_reply(campaign, completed_st, client)

        if not pending:
            return {"handled": False, "reason": "no_pending_dm_state"}
        return {"handled": False, "reason": "dm_text_did_not_match_button"}

    def handle_read_receipt(self, entry_ig_id: str, sender_id: str, watermark: Any, read_at: Optional[float] = None) -> int:
        if not entry_ig_id or not sender_id or watermark is None:
            return 0
        try:
            wm = float(watermark)
        except (TypeError, ValueError):
            return 0
        updated = self.store.record_opening_read_receipt(str(entry_ig_id), str(sender_id), wm, read_at=read_at)
        if updated == 0:
            # If Opening DM was stored under a synthetic user:<username> ID, resolve & rebind so 5-min fallback still works
            acct_client = self._get_client_for_account(str(entry_ig_id))
            if acct_client is not None and hasattr(acct_client, "get_user_username"):
                try:
                    uname = str(acct_client.get_user_username(str(sender_id)) or "").strip().lstrip("@")
                except Exception:
                    uname = ""
                if uname:
                    pending = self.store.find_pending_dm_states_for_account(
                        str(entry_ig_id), ig_username=uname
                    )
                    for st in pending:
                        if st.get("status") == "OPENING_SENT":
                            self.store.rebind_dm_state_user_id(st["id"], str(sender_id), ig_username=uname)
                    updated = self.store.record_opening_read_receipt(str(entry_ig_id), str(sender_id), wm, read_at=read_at)
        return updated

    # ------------------------------------------------------------------
    # 7. 5-Minute Read Auto-Fallback Worker Tick
    # ------------------------------------------------------------------
    def process_due_opening_fallbacks(self, now_ts: Optional[float] = None) -> int:
        """Advance all OPENING_SENT rows where user read the Opening DM >= fallback minutes ago without tapping the button."""
        due_rows = self.store.find_due_opening_fallbacks(now_ts=now_ts)
        processed = 0
        for row in due_rows:
            campaign = self.store.get_campaign(row["campaign_id"])
            if not campaign or campaign["status"] != "LIVE":
                continue
            client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
            if client is None:
                continue
            state = self.store.update_dm_state(row["id"], fallback_triggered=1) or row
            self._advance_to_follow_or_final(campaign, state, client, use_comment_id=False, is_reverify=False)
            processed += 1
        return processed

    # ------------------------------------------------------------------
    # 8. Background Comment Polling & Manual Rewind (Missed/Previous Comments)
    # ------------------------------------------------------------------
    def sync_campaign_comments(
        self,
        campaign: Dict[str, Any],
        *,
        limit: int = 50,
        max_sends: int = 25,
        include_failed: bool = False,
    ) -> Dict[str, Any]:
        """Fetch comments from Instagram Graph API and trigger DMs for any missed/previous matching commenters."""
        summary: Dict[str, Any] = {
            "raw_api_count": 0,
            "scanned": 0,
            "matched": 0,
            "sent": 0,
            "buffered": 0,
            "retried": 0,
            "skipped_already_sent": 0,
            "failed": 0,
            "error": "",
        }
        if not campaign:
            summary["error"] = "Campaign not found."
            return summary
        if campaign.get("status") == "PAUSED":
            summary["error"] = "Campaign is paused."
            return summary

        client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
        if client is None or not hasattr(client, "list_media_comments"):
            summary["error"] = "Instagram OAuth account not connected."
            return summary

        try:
            comments = client.list_media_comments(
                campaign["media_id"],
                limit=max(1, min(int(limit), 200)),
            )
        except Exception as exc:
            log.warning("Failed to list comments for campaign #%s media=%s: %s", campaign["id"], campaign["media_id"], exc)
            summary["error"] = f"Instagram API error: {exc}"
            return summary

        comments_list = list(comments or [])
        summary["raw_api_count"] = len(comments_list)
        summary["api_host"] = getattr(client, "base_url", "")
        if not comments_list:
            media_cc = None
            if hasattr(client, "get_media_summary"):
                try:
                    ms = client.get_media_summary(campaign["media_id"])
                    if "comments_count" in ms:
                        media_cc = int(ms.get("comments_count") or 0)
                except Exception as exc:
                    log.debug("get_media_summary failed for media=%s: %s", campaign["media_id"], exc)
            summary["media_comments_count"] = media_cc
            log.info(
                "sync_campaign_comments: Meta API returned 0 comments for campaign #%s media=%s (comments_count=%s host=%s)",
                campaign["id"],
                campaign["media_id"],
                media_cc,
                summary["api_host"],
            )

        acct_id = str(campaign.get("ig_account_id") or "").strip()
        acct_user = str(campaign.get("ig_username") or "").strip().lower()
        sends_done = 0

        # Process oldest-first so earliest commenters receive DMs first
        for c in reversed(comments_list):
            cid = str(c.get("id") or "").strip()
            text = str(c.get("text") or "").strip()
            frm = c.get("from") if isinstance(c.get("from"), dict) else {}
            commenter_user = str(frm.get("username") or c.get("username") or "").strip()
            commenter_id = str(frm.get("id") or "").strip()

            if not cid:
                continue
            # Instagram Login often omits from.id on GET /{media_id}/comments; Private Replies only need comment_id.
            if not commenter_id:
                commenter_id = f"user:{commenter_user.lower()}" if commenter_user else f"comment:{cid}"

            if commenter_id == acct_id or (acct_user and commenter_user.lower() == acct_user):
                continue

            summary["scanned"] += 1

            # Always count every non-owner comment on the Reel (including pre-live, non-matching, and already-replied),
            # deduplicated by comment_id so repeated polls never double-count.
            new_count = self.store.increment_comment_count(campaign["id"], comment_id=cid)
            campaign["current_comment_count"] = new_count

            existing = self.store.get_dm_state(campaign["id"], commenter_id)
            if not existing and commenter_user:
                existing = self.store.get_dm_state_by_username(campaign["id"], commenter_user)

            # Skip comments the account owner already replied to manually/previously
            replies = ((c.get("replies") or {}).get("data")) or []
            already_replied = False
            for r in replies:
                rf = r.get("from") if isinstance(r.get("from"), dict) else {}
                rid = str(rf.get("id") or "").strip()
                ruser = str(rf.get("username") or r.get("username") or "").strip().lower()
                if (acct_id and rid == acct_id) or (acct_user and ruser == acct_user):
                    already_replied = True
                    break

            is_match = bool(campaign.get("any_comment_dm")) or keyword_matches(text, campaign["comment_keyword"])

            # If this comment pushed WAITING_THRESHOLD -> LIVE (even if non-matching or already_replied), flip & backfill now!
            if (
                campaign.get("status") == "WAITING_THRESHOLD"
                and new_count >= int(campaign.get("auto_live_threshold") or 0)
                and (existing or already_replied or not is_match)
            ):
                self.store.set_campaign_status(campaign["id"], "LIVE")
                campaign["status"] = "LIVE"
                bf = self.backfill_buffered_comments(campaign["id"])
                summary["sent"] += bf
                fresh = self.store.get_campaign(campaign["id"])
                if not fresh or fresh.get("status") == "PAUSED":
                    break
                campaign = fresh

            if existing:
                if include_failed and existing.get("status") == "FAILED" and campaign.get("status") == "LIVE":
                    if sends_done >= max_sends:
                        continue
                    summary["matched"] += 1
                    if sends_done > 0 and self.pace_delay_sec > 0:
                        time.sleep(self.pace_delay_sec)
                    fresh = self.store.get_campaign(campaign["id"])
                    if not fresh or fresh.get("status") != "LIVE":
                        break
                    res = self._process_eligible_state(fresh, existing)
                    sends_done += 1
                    if res.get("status") == "FAILED":
                        summary["failed"] += 1
                    else:
                        summary["retried"] += 1
                else:
                    summary["skipped_already_sent"] += 1
                continue

            if already_replied:
                summary["skipped_already_sent"] += 1
                continue

            if not is_match:
                continue

            if sends_done >= max_sends:
                continue

            summary["matched"] += 1
            if sends_done > 0 and self.pace_delay_sec > 0:
                time.sleep(self.pace_delay_sec)

            ev = self.handle_comment_event(
                entry_ig_id=acct_id,
                media_id=campaign["media_id"],
                comment_id=cid,
                ig_user_id=commenter_id,
                ig_username=commenter_user,
                comment_text=text,
            )
            action = str(ev.get("action") or "")
            if action == "buffered":
                summary["buffered"] += 1
            elif action == "threshold_reached_and_backfilled":
                bf_cnt = int(ev.get("backfilled") or 0)
                summary["sent"] += bf_cnt
                sends_done += bf_cnt
            elif action == "FAILED":
                summary["failed"] += 1
                sends_done += 1
            elif ev.get("handled"):
                summary["sent"] += 1
                sends_done += 1

            # Refresh campaign state (e.g., if threshold transitioned WAITING_THRESHOLD -> LIVE or paused)
            fresh = self.store.get_campaign(campaign["id"])
            if not fresh or fresh.get("status") == "PAUSED":
                break
            campaign = fresh

        return summary

    def poll_active_campaigns(self, max_sends_per_campaign: int = 10) -> Dict[str, int]:
        """Background polling fallback for active campaigns when Meta webhooks are delayed or unsubscribed."""
        totals = {"campaigns": 0, "scanned": 0, "sent": 0, "buffered": 0, "failed": 0}
        active = self.store.list_active_campaigns_all(limit=100)
        totals["campaigns"] = len(active)
        for camp in active:
            try:
                res = self.sync_campaign_comments(
                    camp,
                    limit=50,
                    max_sends=max_sends_per_campaign,
                    include_failed=False,
                )
                totals["scanned"] += int(res.get("scanned") or 0)
                totals["sent"] += int(res.get("sent") or 0)
                totals["buffered"] += int(res.get("buffered") or 0)
                totals["failed"] += int(res.get("failed") or 0)
            except Exception as exc:
                log.warning("poll_active_campaigns error for campaign #%s: %s", camp.get("id"), exc)
        return totals

    def rewind_campaign(
        self,
        user_id: int,
        campaign_id: int,
        *,
        limit: int = 100,
        max_sends: int = 50,
    ) -> Optional[Dict[str, Any]]:
        """Manual Rewind: fetch previous comments on this Reel and automatically send DMs to all un-DM'd matching users."""
        camp = self.store.get_campaign(campaign_id, user_id=user_id)
        if not camp:
            return None
        if camp.get("status") == "PAUSED":
            return {"error": "Resume this campaign before running Rewind.", "campaign": camp}

        summary = self.sync_campaign_comments(
            camp,
            limit=limit,
            max_sends=max_sends,
            include_failed=True,
        )
        if summary.get("error"):
            return {"error": summary["error"], "campaign": camp, "rewind": summary}

        updated = self.store.get_campaign(camp["id"], user_id=user_id) or camp
        updated["stats"] = self.store.get_campaign_stats(updated["id"], campaign=updated)
        return {"campaign": updated, "rewind": summary}

    def list_account_media(self, user_id: int, ig_account_id: str, limit: int = 30) -> Dict[str, Any]:
        """List recent Instagram Reels/Posts for the connected account so users can pick or change a campaign's Reel."""
        client = self._get_client(user_id, ig_account_id)
        if client is None or not hasattr(client, "list_recent_media"):
            return {"error": "Instagram OAuth account not connected.", "media": []}
        try:
            items = client.list_recent_media(limit=max(1, min(int(limit), 50)))
        except Exception as exc:
            log.warning("list_account_media failed for user=%s acct=%s: %s", user_id, ig_account_id, exc)
            return {"error": f"Could not load Instagram Reels: {exc}", "media": []}
        normalized = []
        for m in items or []:
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            normalized.append({
                "id": mid,
                "caption": str(m.get("caption") or "").strip(),
                "media_type": str(m.get("media_type") or "").upper(),
                "media_product_type": str(m.get("media_product_type") or "").upper(),
                "thumbnail_url": str(m.get("thumbnail_url") or m.get("media_url") or "").strip(),
                "permalink": str(m.get("permalink") or "").strip(),
                "timestamp": str(m.get("timestamp") or "").strip(),
                "like_count": int(m.get("like_count") or 0),
                "comments_count": int(m.get("comments_count") or 0),
            })
        return {"media": normalized, "api_host": getattr(client, "base_url", "")}

    def sync_preexisting_comments_on_create(self, campaign: Dict[str, Any], limit: int = 100) -> Dict[str, Any]:
        """Count (and buffer if WAITING_THRESHOLD) comments already posted on the Reel before campaign creation."""
        if not campaign or campaign.get("status") == "PAUSED":
            return {"counted": 0, "buffered": 0, "went_live": False}
        client = self._get_client(campaign["user_id"], campaign["ig_account_id"])
        if client is None or not hasattr(client, "list_media_comments"):
            return {"counted": 0, "buffered": 0, "went_live": False}
        try:
            comments = client.list_media_comments(campaign["media_id"], limit=max(1, min(int(limit), 200)))
        except Exception as exc:
            log.debug("sync_preexisting_comments_on_create skipped for campaign #%s: %s", campaign.get("id"), exc)
            return {"counted": 0, "buffered": 0, "went_live": False}

        acct_id = str(campaign.get("ig_account_id") or "").strip()
        acct_user = str(campaign.get("ig_username") or "").strip().lower()
        counted = 0
        buffered = 0

        for c in reversed(list(comments or [])):
            cid = str(c.get("id") or "").strip()
            if not cid:
                continue
            text = str(c.get("text") or "").strip()
            frm = c.get("from") if isinstance(c.get("from"), dict) else {}
            commenter_user = str(frm.get("username") or c.get("username") or "").strip()
            commenter_id = str(frm.get("id") or "").strip()
            if not commenter_id:
                commenter_id = f"user:{commenter_user.lower()}" if commenter_user else f"comment:{cid}"
            if commenter_id == acct_id or (acct_user and commenter_user.lower() == acct_user):
                continue

            new_count = self.store.increment_comment_count(campaign["id"], comment_id=cid)
            campaign["current_comment_count"] = new_count
            counted += 1

            # Buffer matching comments only while WAITING_THRESHOLD; LIVE campaigns deliver via poller/Rewind
            if campaign.get("status") == "WAITING_THRESHOLD":
                replies = ((c.get("replies") or {}).get("data")) or []
                already_replied = False
                for r in replies:
                    rf = r.get("from") if isinstance(r.get("from"), dict) else {}
                    rid = str(rf.get("id") or "").strip()
                    ruser = str(rf.get("username") or r.get("username") or "").strip().lower()
                    if (acct_id and rid == acct_id) or (acct_user and ruser == acct_user):
                        already_replied = True
                        break
                is_match = bool(campaign.get("any_comment_dm")) or keyword_matches(text, campaign["comment_keyword"])
                if not already_replied and is_match:
                    st = self.store.create_dm_state_if_new(
                        campaign_id=campaign["id"],
                        user_id=campaign["user_id"],
                        ig_account_id=acct_id,
                        ig_user_id=commenter_id,
                        ig_username=commenter_user,
                        comment_id=cid,
                        comment_text=text,
                        status="BUFFERED",
                    )
                    if st:
                        buffered += 1

        # If media reports even more comments than the fetched page, honor the floor count
        if hasattr(client, "get_media_summary"):
            try:
                ms = client.get_media_summary(campaign["media_id"])
                if isinstance(ms, dict) and ms.get("comments_count") is not None:
                    floor_cc = int(ms.get("comments_count") or 0)
                    if floor_cc > int(campaign.get("current_comment_count") or 0):
                        campaign["current_comment_count"] = self.store.sync_comment_count_floor(campaign["id"], floor_cc)
            except Exception:
                pass

        went_live = False
        if (
            campaign.get("status") == "WAITING_THRESHOLD"
            and int(campaign.get("current_comment_count") or 0) >= int(campaign.get("auto_live_threshold") or 0)
        ):
            self.store.set_campaign_status(campaign["id"], "LIVE")
            self.backfill_buffered_comments(campaign["id"])
            went_live = True

        return {"counted": counted, "buffered": buffered, "went_live": went_live}
