"""Comprehensive tests for Zero-Touch Instagram Comment-to-DM Auto-Campaigns (campaigns/)."""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from flask import Flask, g

from ViralOS.server.campaigns import (
    CampaignService,
    CampaignStore,
    clean_url,
    create_campaigns_blueprint,
    strip_raw_urls,
)
from ViralOS.server.campaigns.webhook import (
    process_instagram_webhook_payload,
    verify_meta_post_signature,
    verify_meta_webhook_challenge,
)


class FakeMetaClient:
    """In-memory MetaGraphClient stub recording all replies, DMs, and follow-gate checks."""

    def __init__(self, follow_map: Optional[Dict[str, Optional[bool]]] = None):
        self.follow_map: Dict[str, Optional[bool]] = dict(follow_map or {})
        self.public_replies: List[Dict[str, Any]] = []
        self.button_dms: List[Dict[str, Any]] = []
        self.text_dms: List[Dict[str, Any]] = []

    def reply_to_comment(self, comment_id: str, message: str) -> Dict[str, Any]:
        self.public_replies.append({"comment_id": comment_id, "message": message})
        return {"id": f"rep_{len(self.public_replies)}"}

    def send_button_template_dm(
        self,
        recipient_id: str,
        text: str,
        buttons: List[Dict[str, str]],
        comment_id: Optional[str] = None,
        allow_plain_text_fallback: bool = True,
    ) -> Dict[str, Any]:
        self.button_dms.append(
            {
                "recipient_id": recipient_id,
                "text": text,
                "buttons": buttons,
                "comment_id": comment_id,
                "allow_plain_text_fallback": allow_plain_text_fallback,
            }
        )
        return {"message_id": f"dm_{len(self.button_dms)}"}

    def send_text_dm(self, recipient_id: str, text: str, comment_id: Optional[str] = None) -> Dict[str, Any]:
        self.text_dms.append({"recipient_id": recipient_id, "text": text, "comment_id": comment_id})
        return {"message_id": f"txt_{len(self.text_dms)}"}

    def check_is_following(self, user_ig_id: str) -> Optional[bool]:
        return self.follow_map.get(user_ig_id, True)


class FakeIGStore:
    """Per-user fake IG account registry to test multi-user & multi-account isolation."""

    def __init__(self, accounts_by_user: Dict[int, List[Dict[str, Any]]]):
        self.accounts_by_user = accounts_by_user

    def list_accounts(self, user_id: int, include_token: bool = False) -> List[Dict[str, Any]]:
        return list(self.accounts_by_user.get(int(user_id), []))

    def get_active_account(self, user_id: int, include_token: bool = False) -> Optional[Dict[str, Any]]:
        accs = self.accounts_by_user.get(int(user_id), [])
        return next((a for a in accs if a.get("is_active")), accs[0] if accs else None)


# ----------------------------------------------------------------------
# 1. Drive .json Sidecar Ingestion
# ----------------------------------------------------------------------
def test_drive_json_sidecar_ingestion_and_defaults(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    ig_store = FakeIGStore({1: [{"id": 1, "instagram_id": "ig_spidey", "username": "spideyxtech", "is_active": True}]})
    svc = CampaignService(store=store, ig_store=ig_store, pace_delay_sec=0.0)

    sidecar = {
        "comment_keyword": "AGENT",
        "source_url": "[https://example.com/tool](https://example.com/tool)",
        "dm_message": "Hey! Here is the free AI tool from today's reel. Tap the button below to access it instantly.",
        "dm_button_title": "Get Free Access Now Please Truncate Me",
        "public_replies": [
            "Sent to your DM! Check your inbox 🚀",
            "Just dropped the link in your DMs! 🔥",
        ],
        "follow_required": True,
        "opening_dm_enabled": True,
        "opening_dm_text": "Hey! Tap the button below so I can send you the link right away 👇",
        "opening_dm_button": "Send me the link",
        "opening_dm_fallback_minutes": 5,
    }
    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="media_101",
        post_title="AI Agent Reel",
        sidecar_meta=sidecar,
    )
    assert camp is not None
    assert camp["media_id"] == "media_101"
    assert camp["ig_account_id"] == "ig_spidey"
    assert camp["ig_username"] == "spideyxtech"
    assert camp["source_url"] == "https://example.com/tool"
    assert camp["status"] == "WAITING_THRESHOLD"
    assert camp["auto_live_threshold"] == 10
    assert len(camp["dm_button_title"]) <= 20
    assert camp["public_replies"] == sidecar["public_replies"]

    # Fallback to single public_reply when public_replies is omitted, and threshold=0 -> LIVE immediately
    camp2 = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="media_102",
        post_title="Instant Live Reel",
        sidecar_meta={
            "comment_keyword": "LINK",
            "source_url": "https://example.com/instant",
            "public_reply": "Only one reply!",
            "auto_live_threshold": 0,
        },
    )
    assert camp2 is not None
    assert camp2["status"] == "LIVE"
    assert camp2["public_replies"] == ["Only one reply!"]


# ----------------------------------------------------------------------
# 2. 10-Comment Auto-Live Threshold + Retroactive Backfill & Deduplication
# ----------------------------------------------------------------------
def test_10_comment_threshold_and_retroactive_backfill(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    client = FakeMetaClient(follow_map={})
    svc = CampaignService(
        store=store,
        client_factory=lambda uid, acct: client,
        pace_delay_sec=0.0,
        rng=random.Random(42),
    )

    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="reel_thr_1",
        post_title="Threshold Test Reel",
        ig_account_id="ig_acct_1",
        ig_username="spideyxtech",
        sidecar_meta={
            "comment_keyword": "AGENT",
            "source_url": "https://example.com/agent",
            "opening_dm_enabled": False,
            "follow_required": False,
            "auto_live_threshold": 10,
        },
    )
    assert camp is not None and camp["status"] == "WAITING_THRESHOLD"

    # Comments 1..8 match keyword (user_1..user_8), comment 9 is non-matching ("nice reel!")
    for i in range(1, 9):
        res = svc.handle_comment_event("ig_acct_1", "reel_thr_1", f"c_{i}", f"user_{i}", f"u{i}", "Send AGENT please!")
        assert res["action"] == "buffered"

    # Duplicate comment from user_1 before threshold still counts toward total Reel comments (9) but won't duplicate DM state
    res9 = svc.handle_comment_event("ig_acct_1", "reel_thr_1", "c_9", "user_1", "u1", "AGENT again!")
    assert res9["comment_count"] == 9
    assert len(client.public_replies) == 0
    assert len(client.button_dms) == 0

    # Comment 10 (user_10, matches) flips status to LIVE and backfills all 9 unique buffered users!
    res10 = svc.handle_comment_event("ig_acct_1", "reel_thr_1", "c_10", "user_10", "u10", "agent")
    assert res10["action"] == "threshold_reached_and_backfilled"
    assert res10["backfilled"] == 9  # user_1..user_8 + user_10 (strictly deduplicated!)

    updated_camp = store.get_campaign(camp["id"])
    assert updated_camp["status"] == "LIVE"
    assert updated_camp["went_live_at"] is not None
    assert len(client.public_replies) == 9
    assert len(client.button_dms) == 9

    # Subsequent duplicate comment from user_1 after LIVE is ignored
    res_dup = svc.handle_comment_event("ig_acct_1", "reel_thr_1", "c_11", "user_1", "u1", "AGENT")
    assert res_dup["handled"] is False
    assert res_dup["reason"] == "duplicate_user"
    assert len(client.button_dms) == 9


# ----------------------------------------------------------------------
# 3. Randomized Non-Repeating Anti-Spam Public Replies
# ----------------------------------------------------------------------
def test_randomized_non_repeating_public_replies(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    svc = CampaignService(store=store, pace_delay_sec=0.0, rng=random.Random(7))
    camp = store.create_campaign(
        {
            "user_id": 1,
            "ig_account_id": "ig_1",
            "media_id": "m_rep",
            "comment_keyword": "GO",
            "source_url": "https://example.com",
            "public_replies": ["Reply A", "Reply B", "Reply C"],
            "auto_live_threshold": 0,
        }
    )
    picks = [svc.pick_public_reply(camp) for _ in range(30)]
    for prev, curr in zip(picks, picks[1:]):
        assert prev != curr, f"Consecutive duplicate reply detected: {prev}"


# ----------------------------------------------------------------------
# 4. Opening DM + 5-Minute Read Auto-Fallback
# ----------------------------------------------------------------------
def test_opening_dm_and_5min_read_auto_fallback(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    client = FakeMetaClient(follow_map={"u_read": True, "u_tap": True})
    svc = CampaignService(store=store, client_factory=lambda u, a: client, pace_delay_sec=0.0)

    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="m_open",
        post_title="Opening DM Reel",
        ig_account_id="ig_1",
        ig_username="spideyxtech",
        sidecar_meta={
            "comment_keyword": "AGENT",
            "source_url": "https://example.com/tool",
            "dm_message": "Here is your tool!",
            "dm_button_title": "Get Free Access",
            "opening_dm_enabled": True,
            "opening_dm_fallback_minutes": 5,
            "follow_required": True,
            "auto_live_threshold": 0,
        },
    )

    # Path A: User taps Opening DM button -> immediately receives Final Button-Only DM
    svc.handle_comment_event("ig_1", "m_open", "c_tap", "u_tap", "tapper", "AGENT")
    st_tap = store.get_dm_state(camp["id"], "u_tap")
    assert st_tap["status"] == "OPENING_SENT"
    assert client.button_dms[-1]["buttons"][0]["payload"] == f"OPEN_DM:{camp['id']}:u_tap"

    pb_res = svc.handle_postback_or_quick_reply("ig_1", "u_tap", f"OPEN_DM:{camp['id']}:u_tap")
    assert pb_res["handled"] is True
    assert store.get_dm_state(camp["id"], "u_tap")["status"] == "COMPLETED"

    # Path B: User reads Opening DM but does NOT tap button -> 5-min fallback triggers automatically
    svc.handle_comment_event("ig_1", "m_open", "c_read", "u_read", "reader", "AGENT")
    st_read = store.get_dm_state(camp["id"], "u_read")
    assert st_read["status"] == "OPENING_SENT"
    assert st_read["opening_read_at"] is None

    read_time = st_read["opening_sent_at"] + 10.0
    updated_cnt = svc.handle_read_receipt("ig_1", "u_read", watermark=int((read_time + 1) * 1000), read_at=read_time)
    assert updated_cnt == 1

    # At +4 minutes: should NOT trigger fallback yet
    assert svc.process_due_opening_fallbacks(now_ts=read_time + 240.0) == 0
    assert store.get_dm_state(camp["id"], "u_read")["status"] == "OPENING_SENT"

    # At +5 minutes + 1s: MUST trigger fallback and deliver final DM
    assert svc.process_due_opening_fallbacks(now_ts=read_time + 301.0) == 1
    st_after = store.get_dm_state(camp["id"], "u_read")
    assert st_after["status"] == "COMPLETED"
    assert st_after["fallback_triggered"] == 1


# ----------------------------------------------------------------------
# 5. Follow-Gate Pass / Fail / Re-Verify + Retry Cap
# ----------------------------------------------------------------------
def test_follow_gate_pass_fail_reverify(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    client = FakeMetaClient(follow_map={"u_nonfollower": False, "u_follower": True})
    svc = CampaignService(store=store, client_factory=lambda u, a: client, pace_delay_sec=0.0)

    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="m_fg",
        post_title="Follow Gate Reel",
        ig_account_id="ig_1",
        ig_username="spideyxtech",
        sidecar_meta={
            "comment_keyword": "TOOL",
            "source_url": "https://example.com/tool",
            "opening_dm_enabled": False,
            "follow_required": True,
            "auto_live_threshold": 0,
        },
    )

    # Follower -> immediate final link DM
    svc.handle_comment_event("ig_1", "m_fg", "c_f", "u_follower", "f1", "TOOL")
    assert store.get_dm_state(camp["id"], "u_follower")["status"] == "COMPLETED"
    assert client.button_dms[-1]["buttons"][0]["type"] == "web_url"

    # Non-follower -> gets Follow-Gate prompt with VERIFY_FOLLOW postback
    svc.handle_comment_event("ig_1", "m_fg", "c_nf", "u_nonfollower", "nf1", "TOOL")
    assert store.get_dm_state(camp["id"], "u_nonfollower")["status"] == "WAITING_FOLLOW"
    fg_dm = client.button_dms[-1]
    assert "@spideyxtech" in fg_dm["text"]
    assert fg_dm["buttons"][0]["payload"] == f"VERIFY_FOLLOW:{camp['id']}:u_nonfollower"

    # Clicks "I've Followed" while STILL not following -> polite retry prompt
    svc.handle_postback_or_quick_reply("ig_1", "u_nonfollower", f"VERIFY_FOLLOW:{camp['id']}:u_nonfollower")
    st_retry = store.get_dm_state(camp["id"], "u_nonfollower")
    assert st_retry["status"] == "WAITING_FOLLOW"
    assert st_retry["follow_retry_count"] == 1

    # Now follows and taps "I've Followed" -> receives Final Button-Only DM!
    client.follow_map["u_nonfollower"] = True
    svc.handle_postback_or_quick_reply("ig_1", "u_nonfollower", f"VERIFY_FOLLOW:{camp['id']}:u_nonfollower")
    st_done = store.get_dm_state(camp["id"], "u_nonfollower")
    assert st_done["status"] == "COMPLETED"
    assert st_done["follow_verified"] == 1
    assert client.button_dms[-1]["buttons"][0]["url"] == "https://example.com/tool"


# ----------------------------------------------------------------------
# 6. Button-Only Final DM (Strictly ZERO Raw URLs in dm_message Text)
# ----------------------------------------------------------------------
def test_button_only_final_dm_strips_raw_urls(tmp_path: Path):
    store = CampaignStore(tmp_path / "campaigns.db")
    client = FakeMetaClient(follow_map={"u_1": True})
    svc = CampaignService(store=store, client_factory=lambda u, a: client, pace_delay_sec=0.0)

    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="m_btn",
        post_title="Button Only Test",
        ig_account_id="ig_1",
        sidecar_meta={
            "comment_keyword": "URL",
            "source_url": "https://example.com/secret-ai-tool",
            "dm_message": "Grab it at https://example.com/secret-ai-tool or www.spam.com right now!",
            "dm_button_title": "Get Free Access To This Very Long Title",
            "opening_dm_enabled": False,
            "follow_required": False,
            "auto_live_threshold": 0,
        },
    )
    svc.handle_comment_event("ig_1", "m_btn", "c_1", "u_1", "u1", "URL")

    assert len(client.button_dms) == 1
    assert len(client.text_dms) == 0
    sent = client.button_dms[0]
    assert "http://" not in sent["text"].lower()
    assert "https://" not in sent["text"].lower()
    assert "www." not in sent["text"].lower()
    assert sent["allow_plain_text_fallback"] is False
    assert len(sent["buttons"]) == 1
    assert sent["buttons"][0]["type"] == "web_url"
    assert len(sent["buttons"][0]["title"]) <= 20
    assert sent["buttons"][0]["url"] == "https://example.com/secret-ai-tool"


# ----------------------------------------------------------------------
# 7. Strict Per-User & Per-Account Isolation + Webhook Endpoint Tests
# ----------------------------------------------------------------------
def test_strict_per_user_and_per_account_isolation_and_webhook(tmp_path: Path):
    store = CampaignStore(tmp_path / "iso.db")
    ig_store = FakeIGStore(
        {
            1: [
                {"id": 10, "instagram_id": "ig_u1_a", "username": "spideyxtech", "is_active": True},
                {"id": 11, "instagram_id": "ig_u1_b", "username": "spideygaming", "is_active": False},
            ],
            2: [
                {"id": 20, "instagram_id": "ig_u2_a", "username": "othercreator", "is_active": True},
            ],
        }
    )
    clients = {
        (1, "ig_u1_a"): FakeMetaClient({"c_user": True}),
        (2, "ig_u2_a"): FakeMetaClient({"c_user": True}),
    }
    svc = CampaignService(
        store=store,
        ig_store=ig_store,
        client_factory=lambda uid, acct: clients.get((uid, acct)),
        pace_delay_sec=0.0,
    )

    # Build isolated mini Flask app mounting the campaigns Blueprint
    flask_app = Flask(__name__)
    flask_app.secret_key = "test-secret"
    current_uid = {"id": 1}

    def fake_auth(fn):
        def wrapper(*args, **kwargs):
            g.user = {"id": current_uid["id"], "is_verified": True}
            g.api_user = g.user
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper

    bp = create_campaigns_blueprint(
        store=store,
        service=svc,
        ig_store=ig_store,
        require_login=fake_auth,
        require_api_user=fake_auth,
        get_public_base_url=lambda uid: "https://viralos.example.com",
    )
    flask_app.register_blueprint(bp)
    tc = flask_app.test_client()

    # User 1 updates settings for ig_u1_a ONLY
    r = tc.post(
        "/campaigns/api/settings",
        json={"ig_account_id": "ig_u1_a", "auto_live_threshold": 25, "follow_required": False, "webhook_verify_token": "tok_u1_a"},
    )
    assert r.status_code == 200
    assert r.get_json()["settings"]["auto_live_threshold"] == 25
    assert r.get_json()["settings"]["follow_required"] is False

    # User 1's OTHER account ig_u1_b MUST keep untouched default settings (threshold=10, follow_required=True)!
    r_b = tc.get("/campaigns/api/settings?ig_account_id=ig_u1_b")
    assert r_b.status_code == 200
    assert r_b.get_json()["settings"]["auto_live_threshold"] == 10
    assert r_b.get_json()["settings"]["follow_required"] is True

    # User 1 creates a campaign on ig_u1_a
    r_c = tc.post(
        "/campaigns/api/create",
        json={
            "ig_account_id": "ig_u1_a",
            "media_id": "m_u1_1",
            "comment_keyword": "AGENT",
            "source_url": "https://u1.example.com",
            "auto_live_threshold": 0,
            "opening_dm_enabled": False,
        },
    )
    assert r_c.status_code == 201
    camp_u1_id = r_c.get_json()["campaign"]["id"]

    # Switch to User 2: MUST NOT see or touch User 1's account, settings, or campaign!
    current_uid["id"] = 2
    assert tc.get("/campaigns/api/settings?ig_account_id=ig_u1_a").status_code == 403
    assert tc.post("/campaigns/api/settings", json={"ig_account_id": "ig_u1_a", "auto_live_threshold": 99}).status_code == 403
    assert tc.put(f"/campaigns/api/{camp_u1_id}", json={"comment_keyword": "HACKED"}).status_code == 404
    assert tc.post(f"/campaigns/api/{camp_u1_id}/pause").status_code == 404
    assert tc.delete(f"/campaigns/api/{camp_u1_id}").status_code == 404

    # User 2's own settings remain completely independent
    r_u2 = tc.get("/campaigns/api/settings?ig_account_id=ig_u2_a")
    assert r_u2.status_code == 200
    assert r_u2.get_json()["settings"]["auto_live_threshold"] == 10
    assert tc.get("/campaigns/api/list?ig_account_id=ig_u2_a").get_json()["campaigns"] == []

    # Webhook GET verification works with saved per-account verify token
    r_wh_get = tc.get("/webhooks/instagram?hub.mode=subscribe&hub.verify_token=tok_u1_a&hub.challenge=CHAL_999")
    assert r_wh_get.status_code == 200
    assert r_wh_get.data == b"CHAL_999"

    # Webhook POST comment for ig_u1_a triggers ONLY User 1's client, never User 2's
    wh_body = {
        "object": "instagram",
        "entry": [
            {
                "id": "ig_u1_a",
                "changes": [
                    {
                        "field": "comments",
                        "value": {
                            "id": "cm_1",
                            "text": "AGENT",
                            "from": {"id": "c_user", "username": "fan1"},
                            "media": {"id": "m_u1_1"},
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(wh_body).encode("utf-8")
    # Verify signature helper directly
    secret = "test_app_secret"
    sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert verify_meta_post_signature(raw, sig, secrets_list=[secret]) is True
    assert verify_meta_post_signature(raw, "sha256=bad", secrets_list=[secret]) is False

    res_wh = process_instagram_webhook_payload(svc, wh_body)
    assert res_wh["processed"] == 1
    assert len(clients[(1, "ig_u1_a")].button_dms) == 1
    assert len(clients[(2, "ig_u2_a")].button_dms) == 0


# ----------------------------------------------------------------------
# 8. Click Tracking (/c/<token>) + DM-to-Revenue Funnel Analytics
# ----------------------------------------------------------------------
def test_click_tracking_redirect_and_funnel_revenue_analytics(tmp_path: Path):
    store = CampaignStore(tmp_path / "clicks.db")
    ig_store = FakeIGStore(
        {
            1: [{"id": 10, "instagram_id": "ig_1", "username": "spideyxtech", "is_active": True}],
            2: [{"id": 20, "instagram_id": "ig_2", "username": "otheruser", "is_active": True}],
        }
    )
    client = FakeMetaClient({"u_1": True, "u_2": True})
    svc = CampaignService(
        store=store,
        ig_store=ig_store,
        client_factory=lambda u, a: client,
        get_public_base_url=lambda uid: "https://viralos.example.com",
        pace_delay_sec=0.0,
    )

    flask_app = Flask(__name__)
    flask_app.secret_key = "test-secret"
    current_uid = {"id": 1}

    def fake_auth(fn):
        def wrapper(*args, **kwargs):
            g.user = {"id": current_uid["id"], "is_verified": True}
            g.api_user = g.user
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper

    bp = create_campaigns_blueprint(
        store=store,
        service=svc,
        ig_store=ig_store,
        require_login=fake_auth,
        require_api_user=fake_auth,
        get_public_base_url=lambda uid: "https://viralos.example.com",
    )
    flask_app.register_blueprint(bp)
    tc = flask_app.test_client()

    # Auto-create campaign with click tracking + ₹25 estimated value per click
    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="m_rev",
        post_title="AI Agent Affiliate Reel",
        ig_account_id="ig_1",
        ig_username="spideyxtech",
        sidecar_meta={
            "comment_keyword": "AGENT",
            "source_url": "https://partner.example.com/offer?ref=spidey",
            "dm_message": "Tap below for the free AI agent!",
            "opening_dm_enabled": False,
            "follow_required": True,
            "auto_live_threshold": 0,
            "click_tracking_enabled": True,
            "revenue_per_click": 25.0,
        },
    )

    # Two users comment -> both receive Button-Only DM with unique /c/<token> URLs
    svc.handle_comment_event("ig_1", "m_rev", "c_1", "u_1", "alice", "AGENT")
    svc.handle_comment_event("ig_1", "m_rev", "c_2", "u_2", "bob", "AGENT")

    assert len(client.button_dms) == 2
    btn_url_1 = client.button_dms[0]["buttons"][0]["url"]
    btn_url_2 = client.button_dms[1]["buttons"][0]["url"]
    assert btn_url_1.startswith("https://viralos.example.com/c/")
    assert btn_url_2.startswith("https://viralos.example.com/c/")
    assert btn_url_1 != btn_url_2
    assert "http" not in client.button_dms[0]["text"].lower()

    tok_1 = btn_url_1.rsplit("/c/", 1)[1]

    # User 1 clicks twice -> 1 unique click, 2 total clicks, 302 redirect to source_url
    r1 = tc.get(f"/c/{tok_1}", follow_redirects=False)
    assert r1.status_code == 302
    assert r1.headers["Location"] == "https://partner.example.com/offer?ref=spidey"
    assert "no-store" in r1.headers.get("Cache-Control", "")

    r2 = tc.get(f"/c/{tok_1}", follow_redirects=False)
    assert r2.status_code == 302

    # Invalid token -> 404
    assert tc.get("/c/nonexistent999").status_code == 404

    # Log ₹500 manual sponsor/affiliate revenue on this campaign
    r_rev = tc.post(f"/campaigns/api/{camp['id']}/revenue", json={"manual_revenue": 500.0})
    assert r_rev.status_code == 200
    st = r_rev.get_json()["campaign"]["stats"]
    assert st["unique_clicks"] == 1
    assert st["total_clicks"] == 2
    assert st["ctr_pct"] == 50.0  # 1 unique click / 2 delivered DMs
    assert st["click_revenue"] == 25.0
    assert st["manual_revenue"] == 500.0
    assert st["estimated_revenue"] == 525.0

    # Check account-wide Funnel Analytics API for User 1
    r_fun = tc.get("/campaigns/api/funnel?ig_account_id=ig_1")
    assert r_fun.status_code == 200
    fun = r_fun.get_json()["funnel"]
    assert fun["currency"] == "INR"
    assert fun["summary"]["dms_delivered"] == 2
    assert fun["summary"]["unique_clicks"] == 1
    assert fun["summary"]["total_clicks"] == 2
    assert fun["summary"]["ctr_pct"] == 50.0
    assert fun["summary"]["estimated_revenue"] == 525.0
    assert len(fun["recent_clicks"]) == 2
    assert fun["recent_clicks"][0]["is_unique"] is False  # most recent was repeat click
    assert fun["recent_clicks"][1]["is_unique"] is True

    # Strict isolation: User 2 MUST NOT read User 1's funnel or update User 1's revenue
    current_uid["id"] = 2
    assert tc.get("/campaigns/api/funnel?ig_account_id=ig_1").status_code == 403
    assert tc.post(f"/campaigns/api/{camp['id']}/revenue", json={"manual_revenue": 9999}).status_code == 404
    r_fun_u2 = tc.get("/campaigns/api/funnel?ig_account_id=ig_2")
    assert r_fun_u2.status_code == 200
    assert r_fun_u2.get_json()["funnel"]["summary"]["unique_clicks"] == 0
    assert r_fun_u2.get_json()["funnel"]["summary"]["estimated_revenue"] == 0.0
