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
