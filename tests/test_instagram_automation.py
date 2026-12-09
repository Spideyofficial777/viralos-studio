"""Comprehensive test suite for ViralOS Instagram OAuth (Part 1) & Comment-to-DM Growth Automation (Part 2)."""
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ViralOS.server.instagram.crypto import (
    decrypt_token,
    encrypt_token,
    sign_oauth_state,
    verify_oauth_state,
    verify_webhook_signature,
)
from ViralOS.server.instagram.funnel import FunnelEngine, campaign_matches_comment, extract_email, extract_phone
from ViralOS.server.instagram.meta_api import (
    MetaAPIError,
    MetaGraphClient,
    build_oauth_authorize_url,
    graph_base_url,
    normalize_instagram_id,
)
from ViralOS.server.instagram.store import InstagramStore
from ViralOS.server.instagram.worker import InstagramAutomationWorker


class FakeMetaClient:
    """In-memory mock of MetaGraphClient for deterministic funnel & reliability tests."""

    def __init__(self, follow_return=True, fail_send_error=None, media=None, comments=None):
        self.follow_return = follow_return
        self.fail_send_error = fail_send_error
        self.media = media or []
        self.comments = comments or {}
        self.replies = []
        self.text_dms = []
        self.button_dms = []
        self.follow_checks = []

    def reply_to_comment(self, comment_id, message):
        self.replies.append((comment_id, message))
        return {"id": f"rep_{comment_id}"}

    def send_text_dm(self, recipient_id, text, comment_id=None):
        if self.fail_send_error:
            raise self.fail_send_error
        self.text_dms.append({"recipient_id": recipient_id, "text": text, "comment_id": comment_id})
        return {"message_id": "mid_text"}

    def send_button_template_dm(self, recipient_id, text, buttons, comment_id=None, allow_plain_text_fallback=True):
        if self.fail_send_error:
            raise self.fail_send_error
        self.button_dms.append({
            "recipient_id": recipient_id,
            "text": text,
            "buttons": buttons,
            "comment_id": comment_id,
        })
        return {"message_id": "mid_btn"}

    def check_is_following(self, user_ig_id):
        self.follow_checks.append(user_ig_id)
        return self.follow_return

    def list_recent_media(self, limit=25):
        return self.media[:limit]

    def list_media_comments(self, media_id, limit=50):
        return self.comments.get(str(media_id), [])[:limit]


# ======================== PART 1 TESTS ========================
def test_aes256_gcm_token_encryption_and_tamper_detection():
    key = secrets.token_hex(32)
    raw_token = "EAABsbCS1iHgBO1234567890_secret_meta_token"
    enc = encrypt_token(raw_token, key_hex=key)
    assert enc.startswith("v1:")
    parts = enc.split(":")
    assert len(parts) == 4
    assert len(bytes.fromhex(parts[1])) == 16  # 16-byte IV
    assert len(bytes.fromhex(parts[2])) == 16  # 16-byte auth tag
    assert decrypt_token(enc, key_hex=key) == raw_token

    # Tampered ciphertext must fail authentication
    tampered = f"{parts[0]}:{parts[1]}:{parts[2]}:{'00' * len(bytes.fromhex(parts[3]))}"
    with pytest.raises(Exception):
        decrypt_token(tampered, key_hex=key)

    # Wrong key length must fail
    with pytest.raises(ValueError):
        encrypt_token(raw_token, key_hex="shortkey")


def test_oauth_csrf_state_signing_expiry_and_future_rejection():
    secret = "super-secret-hmac-key"
    now = 1_700_000_000.0
    st = sign_oauth_state(42, secret, now=now)
    payload = verify_oauth_state(st, secret, max_age_seconds=600, now=now + 120)
    assert payload["user_id"] == 42

    # Expired (>10 min)
    with pytest.raises(ValueError, match="expired"):
        verify_oauth_state(st, secret, max_age_seconds=600, now=now + 601)

    # Future timestamp
    future_st = sign_oauth_state(42, secret, now=now + 60)
    with pytest.raises(ValueError, match="future"):
        verify_oauth_state(future_st, secret, max_age_seconds=600, now=now)

    # Tampered signature
    with pytest.raises(ValueError, match="signature"):
        verify_oauth_state(st[:-4] + "dead", secret, now=now + 5)


def test_dual_secret_webhook_signature_verification():
    body = b'{"object":"instagram","entry":[]}'
    fb_secret = "fb_app_secret_123"
    ig_secret = "ig_app_secret_456"

    fb_sig = "sha256=" + hmac.new(fb_secret.encode(), body, hashlib.sha256).hexdigest()
    ig_sig = "sha256=" + hmac.new(ig_secret.encode(), body, hashlib.sha256).hexdigest()
    bad_sig = "sha256=" + "0" * 64

    assert verify_webhook_signature(body, fb_sig, [fb_secret, ig_secret]) is True
    assert verify_webhook_signature(body, ig_sig, [fb_secret, ig_secret]) is True
    assert verify_webhook_signature(body, bad_sig, [fb_secret, ig_secret]) is False
    assert verify_webhook_signature(body, "", [fb_secret, ig_secret]) is False


def test_dual_meta_login_url_and_graph_routing(monkeypatch):
    monkeypatch.setenv("META_GRAPH_API_VERSION", "v25.0")

    # Unified mode when META_LOGIN_CONFIG_ID is set
    monkeypatch.setenv("META_LOGIN_CONFIG_ID", "9988776655")
    monkeypatch.setenv("META_APP_ID", "11223344")
    u = build_oauth_authorize_url("https://app.example.com/api/instagram/callback", "state123")
    assert u["meta_login"] == "UNIFIED"
    assert "https://www.facebook.com/dialog/oauth?" in u["url"]
    assert "config_id=9988776655" in u["url"]
    assert "prompt=login" in u["url"]
    assert graph_base_url("UNIFIED") == "https://graph.facebook.com/v25.0"

    # Legacy mode when META_LOGIN_CONFIG_ID is unset
    monkeypatch.delenv("META_LOGIN_CONFIG_ID", raising=False)
    monkeypatch.setenv("INSTAGRAM_APP_ID", "55667788")
    l = build_oauth_authorize_url("https://app.example.com/api/instagram/callback", "state123")
    assert l["meta_login"] == "INSTAGRAM"
    assert "https://www.instagram.com/oauth/authorize?" in l["url"]
    assert "instagram_business_manage_comments" in l["url"]
    assert graph_base_url("INSTAGRAM") == "https://graph.instagram.com/v25.0"

    # userInfo.user_id ?? userInfo.id normalization
    assert normalize_instagram_id({"id": "app_scoped_1", "user_id": "17841400999"}) == "17841400999"
    assert normalize_instagram_id({"id": "17841400888"}) == "17841400888"


def test_button_template_code_100_plain_text_fallback():
    mock_http = MagicMock()
    err_resp = MagicMock(ok=False, status_code=400)
    err_resp.json.return_value = {"error": {"message": "Template unsupported", "code": 100}}
    ok_resp = MagicMock(ok=True, status_code=200)
    ok_resp.json.return_value = {"message_id": "mid_fallback"}
    mock_http.post.side_effect = [err_resp, ok_resp]

    client = MetaGraphClient("178414001", "tok", meta_login="UNIFIED", session_http=mock_http)
    res = client.send_button_template_dm(
        recipient_id="user_1",
        text="Here is your guide!",
        buttons=[{"type": "web_url", "title": "Get Guide", "url": "https://viralos.in/r/abc"}],
    )
    assert res["message_id"] == "mid_fallback"
    assert mock_http.post.call_count == 2
    fallback_body = mock_http.post.call_args_list[1].kwargs["json"]
    assert "https://viralos.in/r/abc" in fallback_body["message"]["text"]


# ======================== PART 2 TESTS ========================
@pytest.fixture
def ig_env(tmp_path):
    key = secrets.token_hex(32)
    store = InstagramStore(tmp_path / "test_viralos.db", encryption_key_hex=key)
    acc = store.upsert_account(
        user_id=1,
        instagram_id="17841400123",
        access_token="EAA_test_token_secret",
        meta_login="UNIFIED",
        username="viralos_creator",
        webhook_subscribed=True,
    )
    acc_full = store.get_account(acc["id"], include_token=True)
    return store, acc_full


def test_self_comment_filter_and_whole_word_vs_partial_and_next_reel(ig_env):
    store, acc = ig_env
    fake = FakeMetaClient()
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)

    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Next Reel Funnel",
        "trigger_type": "next_reel",
        "keyword_mode": "specific",
        "keywords": ["link"],
        "match_mode": "whole_word",
        "public_reply_enabled": True,
        "public_replies": ["Sent! Check DMs", "On its way!"],
        "reward_dm_text": "Here is your reward!",
        "buttons": [{"label": "Open Now", "url": "https://example.com/guide"}],
    })

    # Before reel publishes, next_reel does not match
    assert campaign_matches_comment(camp, "reel_999", "send me the link") is False

    # Auto-attach when ViralOS publishes a new reel
    attached = store.attach_next_reel_campaigns(1, "reel_999", caption="New GTA 6 Reel")
    assert attached == 1

    # Self-comment must be ignored
    res_self = funnel.handle_comment_event(acc, {
        "comment_id": "c_self", "media_id": "reel_999", "text": "link", "from_id": acc["instagram_id"]
    })
    assert res_self["status"] == "ignored"

    # Whole-word must NOT match "blinking"
    res_partial = funnel.handle_comment_event(acc, {
        "comment_id": "c_part", "media_id": "reel_999", "text": "blinking lights", "from_id": "fan_1"
    })
    assert res_partial["status"] == "ignored"

    # Exact whole word matches, replies publicly, sends tracked link DM
    res_ok = funnel.handle_comment_event(acc, {
        "comment_id": "c_1", "media_id": "reel_999", "text": "Please send LINK!", "from_id": "fan_1"
    })
    assert res_ok["status"] == "processed"
    assert len(fake.replies) == 1
    assert len(fake.button_dms) == 1
    assert "/r/" in fake.button_dms[0]["buttons"][0]["url"]

    # Idempotent duplicate claim prevents double DM for same comment_id
    res_dup = funnel.handle_comment_event(acc, {
        "comment_id": "c_1", "media_id": "reel_999", "text": "Please send LINK!", "from_id": "fan_1"
    })
    assert res_dup["results"][0]["status"] == "duplicate_skipped"
    assert len(fake.button_dms) == 1


def test_follow_gate_visit_profile_and_fail_open_and_lead_capture_early_return(ig_env):
    store, acc = ig_env
    fake = FakeMetaClient(follow_return=False)
    fake_ms = MagicMock(configured=True)
    fake_ms.send.return_value = {"ok": True}
    funnel = FunnelEngine(
        store,
        lambda uid: "https://viralos.in",
        get_mailsetu_client=lambda uid: fake_ms,
        client_factory=lambda a: fake,
    )

    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Full Multi-Step Funnel",
        "trigger_type": "any_post",
        "keyword_mode": "specific",
        "keywords": ["pdf"],
        "dm_trigger_enabled": True,
        "follow_gate_enabled": True,
        "follow_gate_visit_profile": True,
        "lead_capture_enabled": True,
        "lead_capture_type": "email",
        "lead_capture_send_welcome_email": True,
        "reward_dm_text": "Unlocked!",
        "buttons": [{"label": "Download PDF", "url": "https://example.com/file.pdf"}],
    })

    # Another DM campaign that must NOT fire when user sends invalid lead reply
    store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Other DM Campaign",
        "trigger_type": "specific_post",
        "target_media_id": "different_post_999",
        "keyword_mode": "any",
        "dm_trigger_enabled": True,
        "reward_dm_text": "Should not fire during pending lead!",
    })

    # 1. Comment triggers Follow Gate (not following -> Visit profile + I'm following)
    funnel.handle_comment_event(acc, {"comment_id": "c_fg", "media_id": "m1", "text": "pdf", "from_id": "u_99"})
    assert len(fake.button_dms) == 1
    btns = fake.button_dms[0]["buttons"]
    assert btns[0]["type"] == "web_url" and btns[0]["url"] == "https://instagram.com/viralos_creator"
    assert btns[1]["type"] == "postback" and btns[1]["payload"].startswith(f"followretry:{camp['id']}:")

    # 2. User taps "I'm following" and Meta returns None (unverifiable -> fail-open -> Lead Capture prompt)
    fake.follow_return = None
    funnel.handle_postback_event(acc, {"sender_id": "u_99", "payload": btns[1]["payload"]})
    assert len(fake.text_dms) == 1  # Lead capture prompt sent

    # 3. User replies with invalid email -> early return! Other DM campaign must NOT fire
    res_inv = funnel.handle_dm_event(acc, {"sender_id": "u_99", "text": "not an email", "message_id": "m_inv"})
    assert res_inv["status"] == "lead_invalid_early_return"
    assert len(fake.text_dms) == 2
    assert len(fake.button_dms) == 1  # Reward not yet sent

    # 4. User replies with valid email -> lead saved, MailSetu welcome email sent, reward DM delivered!
    res_val = funnel.handle_dm_event(acc, {"sender_id": "u_99", "text": "My email is gamer@example.com", "message_id": "m_ok"})
    assert res_val["status"] == "sent"
    assert len(fake.button_dms) == 2
    leads = store.list_leads(1, campaign_id=camp["id"])
    assert len(leads) == 1 and leads[0]["email"] == "gamer@example.com" and leads[0]["welcome_email_sent"] == 1
    assert fake_ms.send.called


def test_account_block_detector_and_code_1_unconfirmed_and_scheduler_validation(ig_env):
    store, acc = ig_env

    # Scheduler validation: end <= start must fail
    with pytest.raises(ValueError, match="strictly after"):
        store.create_campaign(1, {
            "account_id": acc["id"],
            "name": "Bad Schedule",
            "scheduled_start_at": "2026-12-10T10:00:00Z",
            "scheduled_end_at": "2026-12-10T09:00:00Z",
        })

    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Reliability Campaign",
        "trigger_type": "any_post",
        "keyword_mode": "any",
        "reward_dm_text": "Hi!",
    })

    # Ambiguous Meta code=1 marks dm_delivery_unconfirmed=True without raising/duplicating
    fake_c1 = FakeMetaClient(fail_send_error=MetaAPIError("Unknown error", status_code=500, code=1))
    funnel_c1 = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake_c1)
    r_c1 = funnel_c1.handle_comment_event(acc, {"comment_id": "c_ambig", "media_id": "m1", "text": "hi", "from_id": "u1"})
    assert r_c1["results"][0]["status"] == "unconfirmed"
    claim = store.get_delivery_claim(camp["id"], "c_ambig")
    assert claim["dm_delivery_unconfirmed"] is True

    # 3 consecutive code=100, subcode=2534001 across distinct commenters pauses account 30 min
    fake_blk = FakeMetaClient(fail_send_error=MetaAPIError("Blocked", status_code=400, code=100, subcode=2534001))
    funnel_blk = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake_blk)
    for i in range(1, 4):
        funnel_blk.handle_comment_event(acc, {"comment_id": f"cb_{i}", "media_id": "m1", "text": "hi", "from_id": f"distinct_user_{i}"})

    acc_after = store.get_account(acc["id"], include_token=False)
    assert acc_after["is_dm_blocked"] is True
    # 4th comment is held cleanly instead of hammering Meta
    r_hold = funnel_blk.handle_comment_event(acc, {"comment_id": "cb_4", "media_id": "m1", "text": "hi", "from_id": "distinct_user_4"})
    assert r_hold["status"] == "hold"


def test_flask_webhook_tracked_link_health_and_csv_export(monkeypatch, tmp_path):
    from flask import Flask, g
    from functools import wraps
    from ViralOS.server.instagram.routes import create_instagram_blueprint

    monkeypatch.setenv("WEBHOOK_VERIFY_TOKEN", "verify_tok_xyz")
    monkeypatch.setenv("FACEBOOK_APP_SECRET", "fb_sec_xyz")
    monkeypatch.setenv("INSTAGRAM_APP_SECRET", "ig_sec_xyz")
    key = secrets.token_hex(32)
    monkeypatch.setenv("ENCRYPTION_KEY", key)

    test_store = InstagramStore(tmp_path / "flask_test.db", encryption_key_hex=key)
    fake_db = MagicMock()

    def fake_auth(fn):
        @wraps(fn)
        def _wrap(*args, **kwargs):
            g.user = {"id": 1, "api_secret": "sec"}
            g.api_user = {"id": 1, "api_secret": "sec"}
            return fn(*args, **kwargs)
        return _wrap

    app = Flask(__name__)
    app.secret_key = "test-flask-secret"
    app.register_blueprint(
        create_instagram_blueprint(
            store=test_store,
            db=fake_db,
            require_login=fake_auth,
            require_api_user=fake_auth,
            get_public_base_url=lambda uid: "https://viralos.in",
            get_state_secret=lambda: app.secret_key,
        )
    )
    client = app.test_client()

    # 1. /api/health returns 200 with db & queue backlog
    h = client.get("/api/health")
    assert h.status_code == 200
    hd = h.get_json()
    assert hd["ok"] is True and hd["db"] == "ok" and "queue_backlog" in hd

    # 2. GET /api/webhook verification
    v = client.get("/api/webhook?hub.mode=subscribe&hub.verify_token=verify_tok_xyz&hub.challenge=CHAL99")
    assert v.status_code == 200 and v.data == b"CHAL99"

    # 3. POST /api/webhook rejects bad sig and accepts valid IG secret sig
    payload_bytes = json.dumps({"object": "instagram", "entry": []}).encode()
    assert client.post("/api/webhook", data=payload_bytes, headers={"X-Hub-Signature-256": "sha256=" + "0" * 64}).status_code == 403
    good_sig = "sha256=" + hmac.new(b"ig_sec_xyz", payload_bytes, hashlib.sha256).hexdigest()
    ok_wh = client.post("/api/webhook", data=payload_bytes, content_type="application/json", headers={"X-Hub-Signature-256": good_sig})
    assert ok_wh.status_code == 200 and ok_wh.get_json()["received"] is True

    # 4. Tracked link /r/<slug> increments clicks & redirects
    acc = test_store.upsert_account(1, "17841400555", "tok", meta_login="INSTAGRAM", username="tester")
    camp = test_store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Click Test",
        "buttons": [{"label": "Docs", "url": "https://example.com/docs"}],
    })
    slug = camp["buttons"][0]["slug"]
    redir = client.get(f"/r/{slug}")
    assert redir.status_code == 302 and redir.headers["Location"] == "https://example.com/docs"
    link_after = test_store.resolve_tracked_link(slug, record_click=False)
    assert link_after["clicks"] == 1

    # 5. 1-click CSV export of captured leads
    test_store.save_lead(1, acc["id"], camp["id"], "ig_u_1", "fan_handle", email="fan@example.com", phone="+15551234567", welcome_email_sent=True)
    csv_resp = client.get("/api/instagram/leads/export.csv")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.content_type
    assert b"fan@example.com" in csv_resp.data


# ======================== GRAMSETU ALIGNMENT TESTS ========================
def test_opening_dm_read_receipt_triggered_fallback_and_strict_follow_gate(ig_env):
    store, acc = ig_env
    fake = FakeMetaClient(follow_return=None)
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)

    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Opening + Follow Gate",
        "trigger_type": "any_post",
        "keyword_mode": "specific",
        "keywords": ["guide"],
        "opening_dm_enabled": True,
        "opening_dm_text": "Hey {username}, tap below!",
        "opening_dm_button_label": "Send it",
        "opening_dm_fallback_minutes": 5,
        "follow_gate_enabled": True,
        "reward_dm_text": "Unlocked for {username}!",
        "buttons": [{"label": "Get Guide", "url": "https://example.com/g"}],
    })

    # 1. Comment sends Opening DM ONLY — must NOT schedule read_receipt_fallback yet!
    res = funnel.handle_comment_event(acc, {
        "comment_id": "c_open_1", "media_id": "m1", "text": "guide", "from_id": "fan_open", "from_username": "rohan"
    })
    assert res["results"][0]["step"] == "opening_dm"
    assert fake.button_dms[0]["text"] == "Hey rohan, tap below!"
    assert fake.button_dms[0]["buttons"][0]["payload"] == f"followcheck:{camp['id']}:open:c_open_1"
    assert store.queue_backlog_stats()["queued"] == 0

    # 2. User reads Opening DM -> messaging[].read schedules fallback ONCE
    rr1 = funnel.handle_read_receipt_event(acc, {"sender_id": "fan_open", "watermark": 12345})
    assert rr1["status"] == "scheduled" and rr1["scheduled"] == 1
    assert store.queue_backlog_stats()["queued"] == 1
    # Duplicate read event must NOT schedule a second fallback
    rr2 = funnel.handle_read_receipt_event(acc, {"sender_id": "fan_open", "watermark": 12346})
    assert rr2["scheduled"] == 0

    # 3. Read fallback with follow_gate_enabled and Meta returning None MUST SKIP (never fail open!)
    fb_res = funnel.handle_read_receipt_fallback(acc, {
        "campaign_id": camp["id"], "comment_id": "c_open_1", "recipient_ig_id": "fan_open", "recipient_username": "rohan"
    })
    assert fb_res["status"] == "skipped" and fb_res["reason"] == "follow_not_confirmed_on_fallback"
    assert len(fake.button_dms) == 1

    # 4. When confirmed follower (True), fallback delivers reward DM
    fake.follow_return = True
    fb_ok = funnel.handle_read_receipt_fallback(acc, {
        "campaign_id": camp["id"], "comment_id": "c_open_1", "recipient_ig_id": "fan_open", "recipient_username": "rohan"
    })
    assert fb_ok["status"] == "sent" and fb_ok["step"] == "reward_dm"
    assert len(fake.button_dms) == 2


def test_follow_gate_strict_at_comment_time_and_delayed_propagation_recheck(ig_env):
    store, acc = ig_env
    # Meta returns None at comment time ("User consent is required" before tap)
    fake = FakeMetaClient(follow_return=None)
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)

    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Strict Comment Follow Gate",
        "trigger_type": "any_post",
        "keyword_mode": "any",
        "follow_gate_enabled": True,
        "reward_dm_text": "Reward!",
    })

    # 1. At comment time, None MUST NOT fail open — user must get the Follow Gate prompt!
    res = funnel.handle_comment_event(acc, {"comment_id": "c_fg_none", "media_id": "m1", "text": "link", "from_id": "u_none"})
    assert res["results"][0]["step"] == "follow_gate"
    assert len(fake.button_dms) == 1
    retry_payload = fake.button_dms[0]["buttons"][-1]["payload"]

    # 2. User taps "I'm following" but Meta still lags (False) -> schedules delayed recheck #1 (20s), then #2 (40s)
    fake.follow_return = False
    r1 = funnel.handle_postback_event(acc, {"sender_id": "u_none", "payload": retry_payload, "follow_recheck_attempt": 0})
    assert r1["status"] == "recheck_scheduled" and r1["attempt"] == 1 and r1["delay_seconds"] == 20
    r2 = funnel.handle_postback_event(acc, {"sender_id": "u_none", "payload": retry_payload, "follow_recheck_attempt": 1})
    assert r2["status"] == "recheck_scheduled" and r2["attempt"] == 2 and r2["delay_seconds"] == 40
    # After both rechecks fail, re-sends follow prompt
    r3 = funnel.handle_postback_event(acc, {"sender_id": "u_none", "payload": retry_payload, "follow_recheck_attempt": 2})
    assert r3["status"] == "sent" and r3["step"] == "follow_gate"
    assert len(fake.button_dms) == 2


def test_cross_campaign_single_private_reply_dedup_and_boosted_ad_original_media_id(ig_env):
    store, acc = ig_env
    fake = FakeMetaClient()
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)

    store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Organic Post Campaign",
        "trigger_type": "specific_post",
        "target_media_id": "organic_post_123",
        "keyword_mode": "specific",
        "keywords": ["code"],
        "reward_dm_text": "First DM!",
    })
    store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Any Post Overlap Campaign",
        "trigger_type": "any_post",
        "keyword_mode": "specific",
        "keywords": ["code"],
        "reward_dm_text": "Second DM should be skipped!",
    })

    # Comment left on a boosted ad copy (media_id != organic_post_123, original_media_id == organic_post_123)
    res = funnel.handle_comment_event(acc, {
        "comment_id": "c_ad_1",
        "media_id": "ad_copy_999",
        "original_media_id": "organic_post_123",
        "text": "send code",
        "from_id": "fan_ad",
    })
    assert len(res["results"]) == 2
    assert res["results"][0]["status"] == "sent"
    assert res["results"][1]["status"] == "skipped_dedup"
    assert len(fake.text_dms) == 1
    assert fake.text_dms[0]["text"] == "First DM!"


def test_template_rejection_guard_and_unified_assigned_accounts_and_subscribe_array():
    from ViralOS.server.instagram.meta_api import get_assigned_instagram_accounts

    # 1. code=100 "outside of allowed window" must NOT fall back to plain text
    mock_http = MagicMock()
    err_resp = MagicMock(ok=False, status_code=400)
    err_resp.json.return_value = {"error": {"message": "This message is sent outside of allowed window", "code": 100}}
    mock_http.post.return_value = err_resp

    client = MetaGraphClient("178414001", "tok", meta_login="UNIFIED", session_http=mock_http)
    with pytest.raises(MetaAPIError):
        client.send_button_template_dm(
            recipient_id="u1",
            text="Hi",
            buttons=[{"type": "web_url", "title": "Go", "url": "https://example.com"}],
        )
    assert mock_http.post.call_count == 1  # No wasteful plain-text retry!

    # 2. subscribe_webhooks sends Bearer header + JSON array subscribed_fields
    sub_http = MagicMock()
    sub_http.post.return_value = MagicMock(ok=True, status_code=200, json=lambda: {"success": True})
    sub_client = MetaGraphClient("178414001", "tok_abc", meta_login="UNIFIED", session_http=sub_http)
    sub_client.subscribe_webhooks(["comments", "messages"])
    call_kwargs = sub_http.post.call_args.kwargs
    assert call_kwargs["headers"]["Authorization"] == "Bearer tok_abc"
    assert call_kwargs["json"]["subscribed_fields"] == ["comments", "messages"]

    # 3. Unified Login calls /me/assigned_instagram_accounts first
    uni_http = MagicMock()
    assigned_resp = MagicMock(ok=True, status_code=200, json=lambda: {"data": [{"id": "17841400777", "username": "spidey"}]})
    profile_resp = MagicMock(ok=True, status_code=200, json=lambda: {"id": "17841400777", "username": "spidey", "name": "Spidey"})
    uni_http.get.side_effect = [assigned_resp, profile_resp]
    accs = get_assigned_instagram_accounts("sys_tok", ver="v25.0", session_http=uni_http)
    assert len(accs) == 1 and accs[0]["instagram_id"] == "17841400777"
    assert "/me/assigned_instagram_accounts" in uni_http.get.call_args_list[0].args[0]


def test_unicode_diacritic_devanagari_homoglyph_keywords():
    from ViralOS.server.instagram.funnel import matches_keywords

    assert matches_keywords("Qual o PREÇO?", "specific", ["preco"], "whole_word") is True
    assert matches_keywords("Send O8 please", "specific", ["08"], "whole_word") is True
    assert matches_keywords("मला किताब हवी आहे", "specific", ["किताब"], "whole_word") is True
    assert matches_keywords("लिंक पाठवा 🔥", "specific", ["लिंक"], "whole_word") is True
    assert matches_keywords("blinking", "specific", ["link"], "whole_word") is False


def test_reconciler_owner_reply_lookback_and_non_clicker_reminder(ig_env):
    from datetime import datetime, timedelta, timezone
    from ViralOS.server.instagram.funnel import hash_recipient_id

    store, acc = ig_env
    now_dt = datetime.now(timezone.utc)
    recent_ts = (now_dt - timedelta(hours=1)).isoformat()
    old_ts = (now_dt - timedelta(hours=100)).isoformat()

    fake = FakeMetaClient(
        media=[{"id": "post_1"}],
        comments={
            "post_1": [
                {"id": "c_old", "text": "link", "timestamp": old_ts, "from": {"id": "u1", "username": "u1"}},
                {"id": "c_replied", "text": "link", "timestamp": recent_ts, "from": {"id": "u2", "username": "u2"},
                 "replies": {"data": [{"from": {"id": acc["instagram_id"]}}]}},
                {"id": "c_nomatch", "text": "nice video!", "timestamp": recent_ts, "from": {"id": "u3", "username": "u3"}},
                {"id": "c_fresh", "text": "send link", "timestamp": recent_ts, "from": {"id": "u4", "username": "u4"}},
            ]
        },
    )
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)
    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Reconcile + NonClicker",
        "trigger_type": "specific_post",
        "target_media_id": "post_1",
        "keyword_mode": "specific",
        "keywords": ["link"],
        "reward_dm_text": "Here {username}!",
        "buttons": [{"label": "Open", "url": "https://example.com/x"}],
        "non_clicker_reminder_enabled": True,
        "non_clicker_reminder_hours": 4,
    })

    worker = InstagramAutomationWorker(store, funnel)
    enqueued = worker.reconcile_missed_comments()
    assert enqueued == 1  # Only c_fresh should be enqueued!

    # Non-clicker reminder sends when recipient hasn't clicked, skips after click
    r_send = funnel.handle_non_clicker_reminder(acc, {
        "campaign_id": camp["id"], "recipient_ig_id": "u4", "recipient_username": "u4"
    })
    assert r_send["status"] == "sent" and len(fake.button_dms) == 1

    slug = camp["buttons"][0]["slug"]
    store.resolve_tracked_link(slug, record_click=True, recipient_hash=hash_recipient_id("u4"))
    r_skip = funnel.handle_non_clicker_reminder(acc, {
        "campaign_id": camp["id"], "recipient_ig_id": "u4", "recipient_username": "u4"
    })
    assert r_skip["status"] == "skipped" and r_skip["reason"] == "already_clicked"


def test_attach_pending_next_reels_auto_detects_earliest_post_creation_reel(tmp_path):
    """GramSetu-aligned auto-detection: binds next_reel campaigns to the earliest Reel published after creation, ignoring older reels and non-reel posts."""
    from datetime import datetime, timezone

    store = InstagramStore(str(tmp_path / "next_reel.db"))
    acc = store.upsert_account(
        user_id=1,
        instagram_id="ig_acc_1",
        username="spidey_ig",
        access_token="tok_123",
        meta_login="UNIFIED",
    )
    camp = store.create_campaign(
        user_id=1,
        data={
            "account_id": acc["id"],
            "name": "Next Reel Auto",
            "trigger_type": "next_reel",
            "keyword_mode": "any",
            "reward_dm_text": "Here is your link!",
        },
    )
    created_at = float(camp["created_at"])
    iso = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")

    class FakeMediaClient:
        def list_recent_media(self, limit=25):
            return [
                # Newer Reel (should NOT win over earlier post-creation Reel)
                {"id": "reel_later", "media_product_type": "REELS", "caption": "Later reel", "timestamp": iso(created_at + 120)},
                # Photo posted right after creation (must be ignored because not REELS)
                {"id": "photo_after", "media_product_type": "FEED", "caption": "Just a photo", "timestamp": iso(created_at + 10)},
                # Earliest Reel after creation (MUST win!)
                {"id": "reel_first", "media_product_type": "REELS", "caption": "First GTA 6 Reel!", "timestamp": iso(created_at + 45)},
                # Older Reel before creation (must be ignored)
                {"id": "reel_old", "media_product_type": "REELS", "caption": "Old reel", "timestamp": iso(created_at - 300)},
            ]

    funnel = FunnelEngine(store, lambda: "https://viralos.test", client_factory=lambda a: FakeMediaClient())
    worker = InstagramAutomationWorker(store, funnel)
    bound = worker.attach_pending_next_reels()
    assert bound == 1

    updated = store.get_campaign(camp["id"], user_id=1)
    assert updated["trigger_type"] == "specific_post"
    assert updated["target_media_id"] == "reel_first"
    assert updated["target_media_caption"] == "First GTA 6 Reel!"


def test_single_active_instagram_account_per_user(tmp_path):
    """Connecting a new Instagram account disconnects previously active accounts for the same ViralOS user login."""
    store = InstagramStore(str(tmp_path / "single_ig.db"))
    acc1 = store.upsert_account(user_id=1, instagram_id="ig_111", username="first_handle", access_token="tok_1", meta_login="UNIFIED")
    acc2 = store.upsert_account(user_id=1, instagram_id="ig_222", username="second_handle", access_token="tok_2", meta_login="UNIFIED")
    # Other user's account must remain untouched
    other = store.upsert_account(user_id=2, instagram_id="ig_999", username="other_user", access_token="tok_3", meta_login="UNIFIED")

    disconnected = store.disconnect_other_accounts(user_id=1, keep_account_id=acc2["id"])
    assert disconnected == 1

    active_u1 = store.list_accounts(user_id=1, active_only=True)
    assert len(active_u1) == 1
    assert active_u1[0]["instagram_id"] == "ig_222"

    active_u2 = store.list_accounts(user_id=2, active_only=True)
    assert len(active_u2) == 1
    assert active_u2[0]["instagram_id"] == "ig_999"


def test_auto_refresh_expiring_instagram_tokens(tmp_path):
    """GramSetu-aligned auto-refresh renews only active INSTAGRAM-login tokens expiring within 10 days."""
    store = InstagramStore(str(tmp_path / "refresh.db"))
    now = time.time()
    acc_exp = store.upsert_account(
        user_id=1, instagram_id="ig_exp", username="expiring_ig",
        access_token="old_tok_1", meta_login="INSTAGRAM", token_expires_at=now + 3 * 86400,
    )
    acc_fresh = store.upsert_account(
        user_id=1, instagram_id="ig_fresh", username="fresh_ig",
        access_token="fresh_tok_2", meta_login="INSTAGRAM", token_expires_at=now + 45 * 86400,
    )
    acc_uni = store.upsert_account(
        user_id=2, instagram_id="ig_uni", username="unified_ig",
        access_token="uni_tok_3", meta_login="UNIFIED", token_expires_at=now + 2 * 86400,
    )

    funnel = FunnelEngine(store, lambda uid: "https://viralos.in")
    worker = InstagramAutomationWorker(store, funnel)

    called = []
    def fake_refresher(tok):
        called.append(tok)
        return {"access_token": "new_refreshed_tok", "expires_in": 5184000, "token_expires_at": now + 60 * 86400}

    count = worker.refresh_expiring_tokens(days_before_expiry=10, token_refresher=fake_refresher)
    assert count == 1
    assert called == ["old_tok_1"]

    refreshed_acc = store.get_account(acc_exp["id"], include_token=True)
    assert refreshed_acc["access_token"] == "new_refreshed_tok"
    assert refreshed_acc["token_expires_at"] > now + 50 * 86400
    assert store.get_account(acc_fresh["id"], include_token=True)["access_token"] == "fresh_tok_2"
    assert store.get_account(acc_uni["id"], include_token=True)["access_token"] == "uni_tok_3"


def test_duplicate_campaign_creates_paused_copy_with_fresh_slugs(ig_env):
    """GramSetu-aligned campaign duplication creates a paused copy with fresh tracked link slugs."""
    store, acc = ig_env
    orig = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "GTA 6 Reel Funnel",
        "status": "active",
        "trigger_type": "specific_post",
        "target_media_id": "media_999",
        "keywords": ["LINK", "GTA"],
        "opening_dm_enabled": True,
        "follow_gate_enabled": True,
        "follow_gate_visit_label": "Follow Page",
        "follow_gate_button_label": "Done! Unlock",
        "reward_dm_text": "Here is your link!",
        "buttons": [{"label": "Watch Now", "url": "https://example.com/gta6"}],
    })
    cloned = store.duplicate_campaign(orig["id"], user_id=1)
    assert cloned is not None
    assert cloned["id"] != orig["id"]
    assert cloned["name"] == "GTA 6 Reel Funnel copy"
    assert cloned["status"] == "paused"
    assert cloned["keywords"] == ["LINK", "GTA"]
    assert cloned["follow_gate_visit_label"] == "Follow Page"
    assert cloned["follow_gate_button_label"] == "Done! Unlock"
    assert len(cloned["buttons"]) == 1
    assert cloned["buttons"][0]["slug"] != orig["buttons"][0]["slug"]


def test_delivery_logs_lists_recent_claims(ig_env):
    """Activity Logs endpoint helper returns recent DM delivery claims joined with campaign names."""
    store, acc = ig_env
    fake = FakeMetaClient()
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)
    store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Logs Test Funnel",
        "trigger_type": "any_post",
        "keyword_mode": "any",
        "reward_dm_text": "Sent!",
    })
    funnel.handle_comment_event(acc, {"comment_id": "c_log_1", "media_id": "m1", "text": "hi", "from_id": "u_log_1", "from_username": "maya"})
    logs = store.list_delivery_logs(user_id=1, limit=20)
    assert len(logs) == 1
    assert logs[0]["campaign_name"] == "Logs Test Funnel"
    assert logs[0]["recipient_username"] == "maya"
    assert logs[0]["status"] == "reward_sent"


def test_custom_follow_gate_button_labels(ig_env):
    """Both Follow Gate button labels (Visit Profile + Confirm Follow) are customizable and sent to Meta."""
    store, acc = ig_env
    fake = FakeMetaClient(follow_return=False)
    funnel = FunnelEngine(store, lambda uid: "https://viralos.in", client_factory=lambda a: fake)
    store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Custom Follow Buttons",
        "trigger_type": "any_post",
        "keyword_mode": "any",
        "follow_gate_enabled": True,
        "follow_gate_visit_profile": True,
        "follow_gate_visit_label": "Follow @spidey",
        "follow_gate_button_label": "Followed! Send it",
        "reward_dm_text": "Unlocked!",
    })
    res = funnel.handle_comment_event(acc, {"comment_id": "c_fg_custom", "media_id": "m1", "text": "link", "from_id": "u_cust", "from_username": "raj"})
    assert res["results"][0]["step"] == "follow_gate"
    assert len(fake.button_dms) == 1
    btns = fake.button_dms[0]["buttons"]
    assert btns[0]["title"] == "Follow @spidey"
    assert btns[1]["title"] == "Followed! Send it"


def test_gramsetu_click_collection_unique_dedup_and_analytics_api(tmp_path):
    """GramSetu Click Collection: repeat taps by same ?r= recipient count as 1 unique click, CTR caps at 100%, /api/instagram/clicks & CSV work."""
    from flask import Flask, g
    from ViralOS.server.instagram.routes import create_instagram_blueprint

    store = InstagramStore(tmp_path / "clicks.db", encryption_key_hex=secrets.token_hex(32))
    acc = store.upsert_account(1, "17841400777", "tok", meta_login="UNIFIED", username="creator")
    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Click Collection Funnel",
        "trigger_type": "any_post",
        "buttons": [{"label": "Get Link", "url": "https://example.com/offer"}],
    })
    slug = camp["buttons"][0]["slug"]

    # Record 1 sent DM claim so CTR denominator = 1
    store.try_claim_delivery(camp["id"], acc["id"], "c_100", "fan_1", "fan_one")
    store.update_delivery_claim(camp["id"], "c_100", status="reward_sent")

    app = Flask(__name__)
    app.secret_key = "test-click-secret"

    def req_login(fn):
        def w(*a, **kw):
            g.user = {"id": 1, "api_secret": "sec", "name": "Creator"}
            return fn(*a, **kw)
        w.__name__ = fn.__name__
        return w

    def req_api(fn):
        def w(*a, **kw):
            g.api_user = {"id": 1, "api_secret": "sec", "name": "Creator"}
            return fn(*a, **kw)
        w.__name__ = fn.__name__
        return w

    dummy_db = MagicMock()
    dummy_db.log_event = MagicMock()
    app.register_blueprint(create_instagram_blueprint(
        db=dummy_db,
        store=store,
        require_login=req_login,
        require_api_user=req_api,
        get_public_base_url=lambda uid: "https://viralos.example.com",
        get_state_secret=lambda: "test-state-secret",
    ))
    client = app.test_client()

    # Same recipient taps 3 times -> should count as 1 unique click, 3 total taps
    r_tok = "AbCdEfGhIjKlMnOpQrStUv"
    for _ in range(3):
        resp = client.get(
            f"/r/{slug}?r={r_tok}",
            headers={"X-Forwarded-For": "203.0.113.10", "User-Agent": "Instagram 300.0 iPhone", "Referer": "https://l.instagram.com/"},
        )
        assert resp.status_code == 302
        assert resp.headers["Location"] == "https://example.com/offer"

    # Second visitor without ?r= from a different IP taps twice -> +1 unique click (2 unique, 5 total)
    for _ in range(2):
        resp = client.get(f"/r/{slug}", headers={"X-Forwarded-For": "198.51.100.22", "User-Agent": "Mozilla/5.0 Android"})
        assert resp.status_code == 302

    # Unknown slug gracefully redirects to /
    assert client.get("/r/doesnotexist").status_code == 302

    # /api/instagram/clicks returns deduplicated summary, per-link breakdown, and recent clicks
    api_resp = client.get("/api/instagram/clicks")
    assert api_resp.status_code == 200
    data = api_resp.get_json()
    assert data["summary"]["unique_clicks"] == 2
    assert data["summary"]["total_clicks"] == 5
    assert data["summary"]["ctr_percent"] == 100.0  # Capped at 100% even though 2 unique > 1 sent
    assert len(data["links"]) == 1
    assert data["links"][0]["unique_clicks"] == 2
    assert data["links"][0]["total_clicks"] == 5
    assert len(data["recent_clicks"]) == 5
    assert any(c["referrer"] == "https://l.instagram.com/" for c in data["recent_clicks"])

    # CSV export works
    csv_resp = client.get("/api/instagram/clicks/export.csv")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.content_type
    assert b"Click Collection Funnel" in csv_resp.data
    assert b"https://example.com/offer" in csv_resp.data


def test_edit_campaign_preserves_tracked_slug_and_clicks(tmp_path):
    """Editing a campaign must preserve existing /r/<slug> URLs and collected clicks, and redirect updated target URLs."""
    store = InstagramStore(tmp_path / "edit_clicks.db", encryption_key_hex=secrets.token_hex(32))
    acc = store.upsert_account(1, "17841400888", "tok", meta_login="UNIFIED", username="spidey")
    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Original Funnel",
        "buttons": [{"label": "Telegram", "url": "https://t.me/spideyofficial"}],
    })
    orig_slug = camp["buttons"][0]["slug"]

    store.resolve_tracked_link(orig_slug, record_click=True, ip_hash="ip1", recipient_hash="rec_aaaaaaaaaaaa")
    store.resolve_tracked_link(orig_slug, record_click=True, ip_hash="ip2", recipient_hash="rec_bbbbbbbbbbbb")

    updated = store.update_campaign(camp["id"], 1, {
        "name": "Updated Funnel",
        "buttons": [{"label": "Join Now", "url": "https://t.me/spideyofficial_new"}],
    })
    assert updated["buttons"][0]["slug"] == orig_slug, "Slug must be preserved across edits!"

    analytics = store.get_click_analytics(1, campaign_id=camp["id"])
    assert analytics["summary"]["unique_clicks"] == 2
    assert analytics["summary"]["total_clicks"] == 2
    assert analytics["links"][0]["slug"] == orig_slug
    assert analytics["links"][0]["target_url"] == "https://t.me/spideyofficial_new"
