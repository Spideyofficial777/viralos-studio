"""Regression tests for ViralOS Follow-Gate/Opening-DM postbacks, webhook bridging, and pre-live comment counting."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, g

from ViralOS.server.campaigns import CampaignService, CampaignStore, create_campaigns_blueprint
from ViralOS.server.campaigns.webhook import process_instagram_webhook_payload
from ViralOS.server.instagram.funnel import FunnelEngine
from ViralOS.server.instagram.routes import create_instagram_blueprint
from ViralOS.server.instagram.store import InstagramStore
from ViralOS.server.instagram.worker import InstagramAutomationWorker


class FakeMetaClientFull:
    """Stub MetaGraphClient supporting comments, username resolution, follow checks, and DMs."""

    def __init__(
        self,
        comments_by_media: Optional[Dict[str, List[Dict[str, Any]]]] = None,
        follow_map: Optional[Dict[str, Optional[bool]]] = None,
        username_map: Optional[Dict[str, str]] = None,
    ):
        self.comments_by_media: Dict[str, List[Dict[str, Any]]] = dict(comments_by_media or {})
        self.follow_map: Dict[str, Optional[bool]] = dict(follow_map or {})
        self.username_map: Dict[str, str] = dict(username_map or {})
        self.public_replies: List[Dict[str, Any]] = []
        self.button_dms: List[Dict[str, Any]] = []
        self.text_dms: List[Dict[str, Any]] = []
        self.follow_checks: List[str] = []

    def list_media_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self.comments_by_media.get(str(media_id), []))[:limit]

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
        self.button_dms.append({
            "recipient_id": recipient_id,
            "text": text,
            "buttons": buttons,
            "comment_id": comment_id,
            "allow_plain_text_fallback": allow_plain_text_fallback,
        })
        return {"message_id": f"dm_{len(self.button_dms)}"}

    def send_text_dm(self, recipient_id: str, text: str, comment_id: Optional[str] = None) -> Dict[str, Any]:
        self.text_dms.append({"recipient_id": recipient_id, "text": text, "comment_id": comment_id})
        return {"message_id": f"txt_{len(self.text_dms)}"}

    def check_is_following(self, user_ig_id: str) -> Optional[bool]:
        self.follow_checks.append(str(user_ig_id))
        if not str(user_ig_id).isdigit():
            return None
        return self.follow_map.get(str(user_ig_id), True)

    def get_user_username(self, user_ig_id: str) -> Optional[str]:
        return self.username_map.get(str(user_ig_id))


class FakeIGStore:
    def __init__(self, accounts_by_user: Dict[int, List[Dict[str, Any]]]):
        self.accounts_by_user = accounts_by_user

    def list_accounts(self, user_id: int, include_token: bool = False) -> List[Dict[str, Any]]:
        return list(self.accounts_by_user.get(int(user_id), []))

    def get_active_account(self, user_id: int, include_token: bool = False) -> Optional[Dict[str, Any]]:
        accs = self.accounts_by_user.get(int(user_id), [])
        return next((a for a in accs if a.get("is_active")), accs[0] if accs else None)


def test_postback_with_synthetic_user_id_rebinds_and_sends_follow_gate_then_link(tmp_path: Path):
    """Exact reproduction: polled comment without from.id -> OPEN_DM:<id>:user:vighnya_777 -> tap -> not following -> follows -> final link."""
    real_igsid = "1784140099887766"
    comments = [
        {"id": "c_vighnya", "text": "NOTES", "username": "vighnya_777", "replies": {"data": []}},
    ]
    client = FakeMetaClientFull(
        comments_by_media={"reel_ny": comments},
        follow_map={real_igsid: False},
        username_map={real_igsid: "vighnya_777"},
    )
    store = CampaignStore(tmp_path / "campaigns.db")
    ig_store = FakeIGStore({1: [{"id": 1, "instagram_id": "ig_spidey", "username": "spidey_official_777", "is_active": True}]})
    svc = CampaignService(store=store, ig_store=ig_store, client_factory=lambda _u, _a: client, pace_delay_sec=0.0)

    camp = store.create_campaign({
        "user_id": 1,
        "ig_account_id": "ig_spidey",
        "ig_username": "spidey_official_777",
        "media_id": "reel_ny",
        "comment_keyword": "NOTES",
        "source_url": "https://battlegroundsmobileindia.com/en/news/11408",
        "dm_message": "Here are the official BGMI 4.7 New Year notes!",
        "dm_button_title": "Open Notes",
        "opening_dm_enabled": True,
        "opening_dm_text": "Hey! Tap below and I will send the official BGMI 4.7 New Year Fireworks & Erangel Music Fountain notes right away!",
        "opening_dm_button": "Get New Year Notes",
        "follow_required": True,
        "auto_live_threshold": 0,
        "status": "LIVE",
    })

    # Step 1: Background poll picks up vighnya_777 (no from.id -> synthetic user:vighnya_777) and sends Opening DM
    poll = svc.poll_active_campaigns(max_sends_per_campaign=10)
    assert poll["sent"] == 1
    assert len(client.button_dms) == 1
    open_payload = client.button_dms[0]["buttons"][0]["payload"]
    assert open_payload == f"OPEN_DM:{camp['id']}:user:vighnya_777"

    # Step 2: vighnya_777 taps "Get New Year Notes" -> Meta sends postback with REAL numeric sender.id
    wh_postback = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": real_igsid},
                "recipient": {"id": "ig_spidey"},
                "postback": {
                    "title": "Get New Year Notes",
                    "payload": open_payload,
                },
            }],
        }],
    }
    res_pb = process_instagram_webhook_payload(svc, wh_postback)
    assert res_pb["processed"] == 1
    assert client.follow_checks[-1] == real_igsid

    # Must have sent the "not following" Follow-Gate DM to the REAL numeric IGSID!
    assert len(client.button_dms) == 2
    fg_dm = client.button_dms[-1]
    assert fg_dm["recipient_id"] == real_igsid
    assert "@spidey_official_777" in fg_dm["text"]
    assert fg_dm["buttons"][0]["payload"] == f"VERIFY_FOLLOW:{camp['id']}:{real_igsid}"
    assert any(b["type"] == "web_url" and "instagram.com/spidey_official_777" in b["url"] for b in fg_dm["buttons"])

    st_waiting = store.get_dm_state(camp["id"], real_igsid)
    assert st_waiting is not None and st_waiting["status"] == "WAITING_FOLLOW"

    # Step 3: User follows and taps "I've Followed ✅" -> receives final link DM
    client.follow_map[real_igsid] = True
    wh_verify = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": real_igsid},
                "recipient": {"id": "ig_spidey"},
                "postback": {
                    "title": "I've Followed ✅",
                    "payload": f"VERIFY_FOLLOW:{camp['id']}:{real_igsid}",
                },
            }],
        }],
    }
    res_v = process_instagram_webhook_payload(svc, wh_verify)
    assert res_v["processed"] == 1
    assert len(client.button_dms) == 3
    final_dm = client.button_dms[-1]
    assert final_dm["recipient_id"] == real_igsid
    assert final_dm["buttons"][0]["type"] == "web_url"
    assert final_dm["buttons"][0]["url"] == "https://battlegroundsmobileindia.com/en/news/11408"
    st_done = store.get_dm_state(camp["id"], real_igsid)
    assert st_done is not None and st_done["status"] == "COMPLETED" and st_done["follow_verified"] == 1


def test_plain_text_button_tap_fallback_sends_follow_gate_and_final_dm(tmp_path: Path):
    """When Meta delivers a button tap as plain message.text ('Get New Year Notes') instead of postback payload."""
    real_igsid = "1784140011223344"
    comments = [
        {"id": "c_v2", "text": "NOTES", "username": "vighnya_777", "replies": {"data": []}},
    ]
    client = FakeMetaClientFull(
        comments_by_media={"reel_ny2": comments},
        follow_map={real_igsid: False},
        username_map={real_igsid: "vighnya_777"},
    )
    store = CampaignStore(tmp_path / "campaigns.db")
    svc = CampaignService(store=store, client_factory=lambda _u, _a: client, pace_delay_sec=0.0)

    camp = store.create_campaign({
        "user_id": 1,
        "ig_account_id": "ig_spidey",
        "ig_username": "spidey_official_777",
        "media_id": "reel_ny2",
        "comment_keyword": "NOTES",
        "source_url": "https://battlegroundsmobileindia.com/en/news/11408",
        "dm_message": "Here are your BGMI notes!",
        "opening_dm_enabled": True,
        "opening_dm_button": "Get New Year Notes",
        "follow_required": True,
        "auto_live_threshold": 0,
        "status": "LIVE",
    })
    svc.poll_active_campaigns(max_sends_per_campaign=10)
    assert len(client.button_dms) == 1

    # Meta delivers plain text message "Get New Year Notes" without postback/quick_reply
    wh_text = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": real_igsid},
                "recipient": {"id": "ig_spidey"},
                "message": {"mid": "m_1", "text": "Get New Year Notes"},
            }],
        }],
    }
    res = process_instagram_webhook_payload(svc, wh_text)
    assert res["processed"] == 1
    assert len(client.button_dms) == 2
    assert client.button_dms[-1]["recipient_id"] == real_igsid
    assert store.get_dm_state(camp["id"], real_igsid)["status"] == "WAITING_FOLLOW"

    # Now user follows and replies "I've Followed ✅" as plain text
    client.follow_map[real_igsid] = True
    wh_follow_txt = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": real_igsid},
                "recipient": {"id": "ig_spidey"},
                "message": {"mid": "m_2", "text": "I've Followed ✅"},
            }],
        }],
    }
    res2 = process_instagram_webhook_payload(svc, wh_follow_txt)
    assert res2["processed"] == 1
    assert len(client.button_dms) == 3
    assert store.get_dm_state(camp["id"], real_igsid)["status"] == "COMPLETED"


def test_api_webhook_bridges_to_zero_touch_campaigns(tmp_path: Path, monkeypatch):
    """POST /api/webhook (Instagram blueprint) must also process Zero-Touch Auto-Campaign postbacks."""
    real_igsid = "1784140055667788"
    client = FakeMetaClientFull(follow_map={real_igsid: True})
    camp_store = CampaignStore(tmp_path / "campaigns.db")
    camp_svc = CampaignService(store=camp_store, client_factory=lambda _u, _a: client, pace_delay_sec=0.0)
    camp = camp_store.create_campaign({
        "user_id": 1,
        "ig_account_id": "ig_spidey",
        "ig_username": "spidey_official_777",
        "media_id": "reel_bridge",
        "comment_keyword": "LINK",
        "source_url": "https://example.com/notes",
        "dm_message": "Enjoy!",
        "opening_dm_enabled": True,
        "opening_dm_button": "Get Link",
        "follow_required": True,
        "auto_live_threshold": 0,
        "status": "LIVE",
    })
    camp_svc.handle_comment_event("ig_spidey", "reel_bridge", "c_b1", "user:vighnya_777", "vighnya_777", "LINK")
    assert len(client.button_dms) == 1

    ig_store = InstagramStore(tmp_path / "ig.db")
    ig_store.upsert_account(
        user_id=1,
        instagram_id="ig_spidey",
        username="spidey_official_777",
        access_token="IGA_tok",
        meta_login="INSTAGRAM",
    )

    monkeypatch.setenv("FACEBOOK_APP_SECRET", "fb_sec")
    monkeypatch.setenv("INSTAGRAM_APP_SECRET", "ig_sec")

    app = Flask(__name__)
    app.secret_key = "test-sec"

    def noop_auth(fn):
        return fn

    class DummyDB:
        def log_event(self, *a, **k):
            pass

    app.register_blueprint(
        create_instagram_blueprint(
            store=ig_store,
            db=DummyDB(),
            require_login=noop_auth,
            require_api_user=noop_auth,
            get_public_base_url=lambda _u: "https://example.com",
            get_state_secret=lambda: "state-sec",
            worker=None,
            campaign_service=camp_svc,
        )
    )
    tc = app.test_client()
    body = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": real_igsid},
                "recipient": {"id": "ig_spidey"},
                "postback": {"payload": f"OPEN_DM:{camp['id']}:user:vighnya_777"},
            }],
        }],
    }
    raw = json.dumps(body).encode("utf-8")
    sig = "sha256=" + hmac.new(b"ig_sec", raw, hashlib.sha256).hexdigest()
    resp = tc.post("/api/webhook", data=raw, content_type="application/json", headers={"X-Hub-Signature-256": sig})
    assert resp.status_code == 200
    assert resp.get_json()["campaigns_processed"] == 1
    assert len(client.button_dms) == 2
    assert camp_store.get_dm_state(camp["id"], real_igsid)["status"] == "COMPLETED"


def test_prelive_comments_counted_before_campaign_goes_live_without_double_counting(tmp_path: Path):
    """Comments made BEFORE campaign creation/live (matching, non-matching, and already-replied) MUST be counted accurately."""
    pre_comments = [
        {"id": "c_7", "text": "nice video!", "username": "fan7", "replies": {"data": []}},
        {"id": "c_6", "text": "🔥", "username": "fan6", "replies": {"data": []}},
        {"id": "c_5", "text": "NOTES please", "username": "fan5", "replies": {"data": []}},
        {"id": "c_4", "text": "wow", "username": "fan4", "replies": {"data": []}},
        {"id": "c_3", "text": "NOTES", "username": "fan3", "replies": {"data": []}},
        {"id": "c_2", "text": "op gameplay", "username": "fan2", "replies": {"data": []}},
        {
            "id": "c_1",
            "text": "NOTES",
            "username": "fan1",
            "replies": {"data": [{"id": "r_1", "username": "spidey_official_777"}]},
        },
        # Owner's own comment must NOT be counted
        {"id": "c_owner", "text": "Comment NOTES!", "username": "spidey_official_777", "replies": {"data": []}},
    ]
    client = FakeMetaClientFull(comments_by_media={"reel_pre": pre_comments})
    store = CampaignStore(tmp_path / "campaigns.db")
    ig_store = FakeIGStore({1: [{"id": 1, "instagram_id": "ig_spidey", "username": "spidey_official_777", "is_active": True}]})
    svc = CampaignService(store=store, ig_store=ig_store, client_factory=lambda _u, _a: client, pace_delay_sec=0.0)

    # Create campaign with threshold=10 on a Reel that ALREADY has 7 comments
    camp = svc.auto_create_from_drive_publish(
        user_id=1,
        media_id="reel_pre",
        post_title="Pre-live Count Test",
        ig_account_id="ig_spidey",
        ig_username="spidey_official_777",
        sidecar_meta={
            "comment_keyword": "NOTES",
            "source_url": "https://example.com/notes",
            "opening_dm_enabled": False,
            "follow_required": False,
            "auto_live_threshold": 10,
        },
    )
    assert camp is not None
    assert camp["status"] == "WAITING_THRESHOLD"
    # All 7 pre-live non-owner comments (matching, non-matching, already-replied) MUST be counted immediately!
    assert camp["current_comment_count"] == 7
    # And the 2 un-replied matching users (fan3, fan5) are buffered!
    assert len(store.list_buffered_states(camp["id"])) == 2
    assert len(client.button_dms) == 0

    # Re-polling the same 7 comments MUST NOT double-count them!
    svc.poll_active_campaigns(max_sends_per_campaign=10)
    assert store.get_campaign(camp["id"])["current_comment_count"] == 7

    # 3 new non-matching comments arrive -> total hits 10 -> campaign flips LIVE and backfills fan3 & fan5!
    client.comments_by_media["reel_pre"] = [
        {"id": "c_10", "text": "gg", "username": "fan10", "replies": {"data": []}},
        {"id": "c_9", "text": "bro op", "username": "fan9", "replies": {"data": []}},
        {"id": "c_8", "text": "nice", "username": "fan8", "replies": {"data": []}},
    ] + pre_comments
    poll2 = svc.poll_active_campaigns(max_sends_per_campaign=10)
    fresh = store.get_campaign(camp["id"])
    assert fresh["current_comment_count"] == 10
    assert fresh["status"] == "LIVE"
    assert poll2["sent"] == 2
    assert len(client.button_dms) == 2


def test_instagram_reconciler_without_from_id_and_plain_text_button_fallback(tmp_path: Path):
    """InstagramAutomationWorker reconciler handles comments without from.id, and FunnelEngine handles plain-text button taps."""
    real_igsid = "1784140033445566"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    comments = [
        {"id": "c_ig1", "text": "NOTES", "timestamp": now_iso, "username": "vighnya_777", "replies": {"data": []}},
    ]
    client = FakeMetaClientFull(
        comments_by_media={"reel_ig": comments},
        follow_map={real_igsid: False},
        username_map={real_igsid: "vighnya_777"},
    )
    store = InstagramStore(tmp_path / "ig_fun.db")
    acc = store.upsert_account(
        user_id=1,
        instagram_id="ig_spidey",
        username="spidey_official_777",
        access_token="IGA_tok",
        meta_login="INSTAGRAM",
    )
    camp = store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "BGMI Notes Funnel",
        "trigger_type": "specific_post",
        "target_media_id": "reel_ig",
        "keyword_mode": "specific",
        "keywords": ["notes"],
        "opening_dm_enabled": True,
        "opening_dm_text": "Tap below!",
        "opening_dm_button_label": "Get New Year Notes",
        "follow_gate_enabled": True,
        "follow_gate_text": "Follow us first!",
        "follow_gate_button_label": "I'm following",
        "reward_dm_text": "Here is your link!",
        "buttons": [{"label": "Open Notes", "url": "https://example.com/notes"}],
        "status": "active",
    })
    funnel = FunnelEngine(store, lambda _u: "https://example.com", client_factory=lambda _a: client)
    worker = InstagramAutomationWorker(store, funnel)

    # 1. Reconciler picks up comment even though from.id is missing
    enq = worker.reconcile_missed_comments()
    assert enq == 1
    worker.process_batch(limit=10)
    assert len(client.button_dms) == 1

    # 2. User taps "Get New Year Notes" delivered as plain DM text -> receives Follow-Gate prompt!
    acc_full = store.get_account(acc["id"], include_token=True)
    res_dm = funnel.handle_dm_event(acc_full, {
        "sender_id": real_igsid,
        "message_id": "mid_1",
        "text": "Get New Year Notes",
    })
    assert res_dm["step"] == "follow_gate"
    assert res_dm["status"] == "sent"
    assert len(client.button_dms) == 2
    assert client.button_dms[-1]["recipient_id"] == real_igsid
