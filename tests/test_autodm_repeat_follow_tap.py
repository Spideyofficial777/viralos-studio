"""Regression tests for repeated 'I've Followed ✅' taps after final link delivery and Auto-DM fixes."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ViralOS.server.campaigns import CampaignService, CampaignStore
from ViralOS.server.campaigns.webhook import process_instagram_webhook_payload
from ViralOS.server.instagram.funnel import FunnelEngine
from ViralOS.server.instagram.store import InstagramStore


class StubMetaClient:
    def __init__(self, follow_map: Optional[Dict[str, Optional[bool]]] = None):
        self.follow_map = dict(follow_map or {})
        self.button_dms: List[Dict[str, Any]] = []
        self.text_dms: List[Dict[str, Any]] = []
        self.public_replies: List[Dict[str, Any]] = []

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
        })
        return {"message_id": f"dm_{len(self.button_dms)}"}

    def send_text_dm(self, recipient_id: str, text: str, comment_id: Optional[str] = None) -> Dict[str, Any]:
        self.text_dms.append({"recipient_id": recipient_id, "text": text, "comment_id": comment_id})
        return {"message_id": f"txt_{len(self.text_dms)}"}

    def check_is_following(self, user_ig_id: str) -> Optional[bool]:
        return self.follow_map.get(str(user_ig_id), True)

    def get_user_username(self, user_ig_id: str) -> Optional[str]:
        return None


def _make_campaign_service(tmp_path: Path, client: StubMetaClient):
    store = CampaignStore(tmp_path / "campaigns.db")
    svc = CampaignService(
        store=store,
        client_factory=lambda _u, _a: client,
        get_public_base_url=lambda _u: "https://viralos.example.com",
        pace_delay_sec=0.0,
    )
    camp = store.create_campaign({
        "user_id": 1,
        "ig_account_id": "ig_spidey",
        "ig_username": "spideyxtech",
        "media_id": "reel_repo",
        "comment_keyword": "REPO",
        "source_url": "https://github.com/example/api-client",
        "dm_message": "Here is the trending open-source GitHub repo!",
        "dm_button_title": "Get GitHub Repo ⚡",
        "opening_dm_enabled": False,
        "follow_required": True,
        "auto_live_threshold": 0,
        "status": "LIVE",
    })
    return store, svc, camp


def test_campaigns_repeat_follow_tap_postback_after_completed_replies_with_cooldown(tmp_path: Path):
    uid = "1784140099990001"
    client = StubMetaClient(follow_map={uid: False})
    store, svc, camp = _make_campaign_service(tmp_path, client)

    # Comment triggers Follow Gate
    res1 = svc.handle_comment_event("ig_spidey", "reel_repo", "c_1", uid, "fan_one", "REPO")
    assert res1["handled"] is True
    assert len(client.button_dms) == 1
    assert store.get_dm_state(camp["id"], uid)["status"] == "WAITING_FOLLOW"

    # First tap on "I've Followed ✅" after following -> delivers final reward link DM
    client.follow_map[uid] = True
    pb_payload = f"VERIFY_FOLLOW:{camp['id']}:{uid}"
    res2 = svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert res2["handled"] is True
    assert store.get_dm_state(camp["id"], uid)["status"] == "COMPLETED"
    assert len(client.button_dms) == 2
    assert client.button_dms[-1]["buttons"][0]["type"] == "web_url"
    tracked_url = client.button_dms[-1]["buttons"][0]["url"]
    assert "/c/" in tracked_url

    # User taps "I've Followed ✅" again 6 times rapidly -> FIRST re-tap replies with button, next 5 are cooled down
    res_retap_1 = svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert res_retap_1["handled"] is True
    assert res_retap_1["action"] == "already_completed_resent"
    assert len(client.button_dms) == 3
    assert "already unlocked" in client.button_dms[-1]["text"].lower()
    assert client.button_dms[-1]["buttons"][0]["url"] == tracked_url

    for _ in range(5):
        res_spam = svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
        assert res_spam["action"] == "already_completed_cooldown"
    assert len(client.button_dms) == 3

    # After cooldown expires, re-tap replies again
    svc._last_completed_reply_ts[(camp["id"], uid)] = time.time() - 20.0
    res_after = svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert res_after["action"] == "already_completed_resent"
    assert len(client.button_dms) == 4


def test_campaigns_repeat_follow_tap_plain_text_and_curly_apostrophe_after_completed(tmp_path: Path):
    uid = "1784140099990002"
    client = StubMetaClient(follow_map={uid: True})
    store, svc, camp = _make_campaign_service(tmp_path, client)

    svc.handle_comment_event("ig_spidey", "reel_repo", "c_2", uid, "fan_two", "REPO")
    assert store.get_dm_state(camp["id"], uid)["status"] == "COMPLETED"
    assert len(client.button_dms) == 1

    # Webhook delivers plain-text "I’ve Followed ✅" (curly apostrophe)
    wh = {
        "object": "instagram",
        "entry": [{
            "id": "ig_spidey",
            "messaging": [{
                "sender": {"id": uid},
                "recipient": {"id": "ig_spidey"},
                "message": {"mid": "m_retap_1", "text": "I\u2019ve Followed \u2705"},
            }],
        }],
    }
    out = process_instagram_webhook_payload(svc, wh)
    assert out["processed"] == 1
    assert len(client.button_dms) == 2
    assert "already unlocked" in client.button_dms[-1]["text"].lower()
    assert client.button_dms[-1]["buttons"][0]["type"] == "web_url"

    # Next immediate plain-text taps are cooled down (no spam)
    out2 = process_instagram_webhook_payload(svc, wh)
    assert out2["processed"] == 1
    assert len(client.button_dms) == 2


def test_campaigns_max_follow_retries_sends_single_final_reminder(tmp_path: Path):
    uid = "1784140099990003"
    client = StubMetaClient(follow_map={uid: False})
    store, svc, camp = _make_campaign_service(tmp_path, client)

    svc.handle_comment_event("ig_spidey", "reel_repo", "c_3", uid, "fan_three", "REPO")
    pb_payload = f"VERIFY_FOLLOW:{camp['id']}:{uid}"

    # Retries 1, 2, 3 send follow-gate button prompt
    for _ in range(3):
        svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert len(client.button_dms) == 4
    assert len(client.text_dms) == 0

    # Retry 4 hits MAX_FOLLOW_RETRIES + 1 -> sends ONE polite final reminder text DM
    svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert len(client.button_dms) == 4
    assert len(client.text_dms) == 1
    assert "@spideyxtech" in client.text_dms[0]["text"]

    # Retry 5 stays silent (anti-spam)
    svc.handle_postback_or_quick_reply("ig_spidey", uid, pb_payload)
    assert len(client.text_dms) == 1


def test_instagram_funnel_repeat_follow_tap_postback_and_text_after_reward_sent(tmp_path: Path):
    ig_store = InstagramStore(tmp_path / "ig.db")
    acc = ig_store.upsert_account(
        user_id=1,
        instagram_id="ig_spidey",
        username="spideyxtech",
        access_token="IGA_test_token",
        meta_login="INSTAGRAM",
    )
    acc_full = ig_store.get_account(acc["id"], include_token=True)
    camp = ig_store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Repo Funnel",
        "trigger_type": "any_post",
        "keyword_mode": "specific",
        "keywords": ["REPO"],
        "follow_gate_enabled": True,
        "follow_gate_button_label": "I've Followed ✅",
        "reward_dm_text": "Here is your GitHub repo!",
        "buttons": [{"label": "Get GitHub Repo ⚡", "url": "https://github.com/example/api-client"}],
        "followup_dm_enabled": True,
        "followup_dm_text": "Hope you liked it!",
        "followup_dm_delay_minutes": 10,
        "status": "active",
    })
    uid = "1784140099990004"
    client = StubMetaClient(follow_map={uid: True})
    funnel = FunnelEngine(
        store=ig_store,
        get_public_base_url=lambda _u: "https://viralos.example.com",
        client_factory=lambda _a: client,
    )

    res1 = funnel.handle_comment_event(acc_full, {
        "comment_id": "c_ig_10",
        "media_id": "m_1",
        "text": "REPO",
        "from_id": uid,
        "from_username": "fan_four",
    })
    assert res1["status"] == "processed"
    assert ig_store.get_delivery_claim(camp["id"], "c_ig_10")["status"] == "reward_sent"
    assert len(client.button_dms) == 1
    assert ig_store.queue_backlog_stats()["queued"] == 1  # exactly 1 followup_dm queued

    # Postback re-tap on followretry -> replies with tracked link button WITHOUT queueing duplicate followup_dm
    pb_res = funnel.handle_postback_event(acc_full, {
        "sender_id": uid,
        "sender_username": "fan_four",
        "payload": f"followretry:{camp['id']}:c_ig_10",
    })
    assert pb_res["status"] == "already_rewarded_resent"
    assert len(client.button_dms) == 2
    assert "already unlocked" in client.button_dms[-1]["text"].lower()
    assert ig_store.queue_backlog_stats()["queued"] == 1

    # Immediate plain-text re-tap hits cooldown
    dm_cool = funnel.handle_dm_event(acc_full, {
        "sender_id": uid,
        "sender_username": "fan_four",
        "text": "I've Followed ✅",
        "message_id": "mid_cool",
    })
    assert dm_cool["status"] == "already_rewarded_cooldown"
    assert len(client.button_dms) == 2

    # After cooldown expires, plain-text re-tap replies with button again
    funnel._last_rewarded_reply_ts[(camp["id"], uid)] = time.time() - 20.0
    dm_res = funnel.handle_dm_event(acc_full, {
        "sender_id": uid,
        "sender_username": "fan_four",
        "text": "I've Followed ✅",
        "message_id": "mid_after",
    })
    assert dm_res["status"] == "already_rewarded_resent"
    assert len(client.button_dms) == 3
    assert ig_store.queue_backlog_stats()["queued"] == 1


def test_instagram_routes_imports_refresh_long_lived_token():
    from ViralOS.server.instagram import routes as ig_routes
    assert callable(ig_routes.refresh_long_lived_token)


def test_campaigns_unfollowed_user_after_completed_gets_follow_gate_not_link(tmp_path: Path):
    uid = "1784140099990005"
    client = StubMetaClient(follow_map={uid: True})
    store, svc, camp = _make_campaign_service(tmp_path, client)

    # User follows initially -> gets final link DM
    svc.handle_comment_event("ig_spidey", "reel_repo", "c_u1", uid, "fan_five", "REPO")
    assert store.get_dm_state(camp["id"], uid)["status"] == "COMPLETED"
    assert len(client.button_dms) == 1

    # User UNFOLLOWS and taps "I've Followed ✅" again (plain text or postback)
    client.follow_map[uid] = False
    res = svc.handle_inbound_dm_text("ig_spidey", uid, "I've Followed ✅")
    assert res["handled"] is True
    assert res["action"] == "unfollowed_follow_gate_resent"
    assert len(client.button_dms) == 2
    assert "unfollowed" in client.button_dms[-1]["text"].lower()
    assert "@spideyxtech" in client.button_dms[-1]["text"]
    assert all("/c/" not in str(b.get("url") or "") for b in client.button_dms[-1]["buttons"])
    assert any(b["type"] == "postback" for b in client.button_dms[-1]["buttons"])
    st_after = store.get_dm_state(camp["id"], uid)
    assert st_after["status"] == "WAITING_FOLLOW"
    assert st_after["follow_verified"] == 0


def test_instagram_funnel_unfollowed_user_after_reward_sent_gets_follow_gate_not_link(tmp_path: Path):
    ig_store = InstagramStore(tmp_path / "ig.db")
    acc = ig_store.upsert_account(
        user_id=1,
        instagram_id="ig_spidey",
        username="spideyxtech",
        access_token="IGA_test_token",
        meta_login="INSTAGRAM",
    )
    acc_full = ig_store.get_account(acc["id"], include_token=True)
    camp = ig_store.create_campaign(1, {
        "account_id": acc["id"],
        "name": "Repo Funnel Unfollow Test",
        "trigger_type": "any_post",
        "keyword_mode": "specific",
        "keywords": ["REPO"],
        "follow_gate_enabled": True,
        "follow_gate_button_label": "I've Followed ✅",
        "reward_dm_text": "Here is your GitHub repo!",
        "buttons": [{"label": "Get GitHub Repo ⚡", "url": "https://github.com/example/api-client"}],
        "status": "active",
    })
    uid = "1784140099990006"
    client = StubMetaClient(follow_map={uid: True})
    funnel = FunnelEngine(
        store=ig_store,
        get_public_base_url=lambda _u: "https://viralos.example.com",
        client_factory=lambda _a: client,
    )

    funnel.handle_comment_event(acc_full, {
        "comment_id": "c_ig_u1",
        "media_id": "m_1",
        "text": "REPO",
        "from_id": uid,
        "from_username": "fan_six",
    })
    assert ig_store.get_delivery_claim(camp["id"], "c_ig_u1")["status"] == "reward_sent"
    assert len(client.button_dms) == 1

    # User UNFOLLOWS and taps "I've Followed ✅" again
    client.follow_map[uid] = False
    res = funnel.handle_dm_event(acc_full, {
        "sender_id": uid,
        "sender_username": "fan_six",
        "text": "I've Followed ✅",
        "message_id": "mid_u1",
    })
    assert res["status"] == "unfollowed_follow_gate_resent"
    assert len(client.button_dms) == 2
    assert "unfollowed" in client.button_dms[-1]["text"].lower()
    assert all("/r/" not in str(b.get("url") or "") for b in client.button_dms[-1]["buttons"])
    assert ig_store.get_delivery_claim(camp["id"], "c_ig_u1")["status"] == "follow_gate_sent"
