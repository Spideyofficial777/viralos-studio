"""Tests for Auto-Campaign background comment polling, any_comment_dm toggle, and manual Rewind."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import Flask, g

from ViralOS.server.campaigns import (
    CampaignService,
    CampaignStore,
    create_campaigns_blueprint,
)
from ViralOS.server.campaigns.worker import CampaignFallbackWorker


class FakePollingMetaClient:
    """In-memory MetaGraphClient stub with list_media_comments + DM/reply recording."""

    def __init__(self, comments_by_media: Optional[Dict[str, List[Dict[str, Any]]]] = None):
        self.comments_by_media: Dict[str, List[Dict[str, Any]]] = dict(comments_by_media or {})
        self.public_replies: List[Dict[str, Any]] = []
        self.button_dms: List[Dict[str, Any]] = []
        self.fail_next_dm = False

    def list_media_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self.comments_by_media.get(media_id, []))[:limit]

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
        if self.fail_next_dm:
            self.fail_next_dm = False
            raise RuntimeError("Transient Meta 500 error")
        self.button_dms.append(
            {
                "recipient_id": recipient_id,
                "text": text,
                "buttons": buttons,
                "comment_id": comment_id,
            }
        )
        return {"message_id": f"dm_{len(self.button_dms)}"}

    def check_is_following(self, user_ig_id: str) -> Optional[bool]:
        return True


class FakeIGStore:
    def __init__(self, accounts_by_user: Dict[int, List[Dict[str, Any]]]):
        self.accounts_by_user = accounts_by_user

    def list_accounts(self, user_id: int, include_token: bool = False) -> List[Dict[str, Any]]:
        return list(self.accounts_by_user.get(int(user_id), []))

    def get_active_account(self, user_id: int, include_token: bool = False) -> Optional[Dict[str, Any]]:
        accs = self.accounts_by_user.get(int(user_id), [])
        return next((a for a in accs if a.get("is_active")), accs[0] if accs else None)


def _make_service(tmp_path: Path, client: FakePollingMetaClient):
    store = CampaignStore(tmp_path / "campaigns.db")
    ig_store = FakeIGStore({1: [{"id": 1, "instagram_id": "ig_spidey", "username": "spideyxtech", "is_active": True}]})
    svc = CampaignService(
        store=store,
        ig_store=ig_store,
        client_factory=lambda _u, _a: client,
        pace_delay_sec=0.0,
    )
    return store, ig_store, svc


def _create_live_campaign(store: CampaignStore, *, any_comment_dm: bool = False) -> Dict[str, Any]:
    return store.create_campaign(
        {
            "user_id": 1,
            "ig_account_id": "ig_spidey",
            "ig_username": "spideyxtech",
            "media_id": "18117713285165063",
            "post_title": "Airtel SIM Users: Claim ₹4,000 Adobe Express",
            "comment_keyword": "ADOBE",
            "any_comment_dm": any_comment_dm,
            "source_url": "https://www.airtel.in/adobe",
            "dm_message": "Here is your Adobe Express claim link!",
            "dm_button_title": "Claim Now",
            "public_replies": ["Sent to your DM!", "Check your inbox!"],
            "follow_required": False,
            "opening_dm_enabled": False,
            "auto_live_threshold": 0,
            "status": "LIVE",
        }
    )


def test_any_comment_dm_toggle_matches_non_keyword_comments(tmp_path: Path):
    client = FakePollingMetaClient()
    store, _ig, svc = _make_service(tmp_path, client)
    camp = _create_live_campaign(store, any_comment_dm=False)

    # Keyword mode: "Yyyy" is ignored
    res_skip = svc.handle_comment_event("ig_spidey", camp["media_id"], "c_1", "u_1", "1k_shariful_6_7", "Yyyy")
    assert res_skip["handled"] is False
    assert res_skip["reason"] == "keyword_mismatch"
    assert len(client.button_dms) == 0

    # Turn ON any_comment_dm via update_campaign
    updated = store.update_campaign(camp["id"], 1, {"any_comment_dm": True})
    assert updated is not None and updated["any_comment_dm"] is True

    # Now "Yyyy" triggers DM + public reply
    res_hit = svc.handle_comment_event("ig_spidey", camp["media_id"], "c_1", "u_1", "1k_shariful_6_7", "Yyyy")
    assert res_hit["handled"] is True
    assert len(client.button_dms) == 1
    assert client.button_dms[0]["recipient_id"] == "u_1"
    assert len(client.public_replies) == 1


def test_background_polling_picks_up_missed_comments_without_duplicates(tmp_path: Path):
    # Reverse chronological order (newest first, as returned by Meta Graph API)
    comments = [
        {"id": "c_4", "text": "Adobe", "from": {"id": "u_saalim", "username": "__saalim_.lx"}, "replies": {"data": []}},
        {"id": "c_3", "text": "Yyyy", "from": {"id": "u_shariful", "username": "1k_shariful_6_7"}, "replies": {"data": []}},
        {"id": "c_2", "text": "Adobe", "from": {"id": "u_hasmi", "username": "ll_hasmi_ll"}, "replies": {"data": []}},
        {"id": "c_owner", "text": "Adobe", "from": {"id": "ig_spidey", "username": "spideyxtech"}, "replies": {"data": []}},
        {
            "id": "c_already_replied",
            "text": "Adobe",
            "from": {"id": "u_old", "username": "old_user"},
            "replies": {"data": [{"from": {"id": "ig_spidey", "username": "spideyxtech"}}]},
        },
    ]
    client = FakePollingMetaClient({"18117713285165063": comments})
    store, _ig, svc = _make_service(tmp_path, client)
    _create_live_campaign(store, any_comment_dm=False)

    # First poll should DM u_hasmi (oldest) then u_saalim, skipping owner, already_replied, and "Yyyy"
    first = svc.poll_active_campaigns(max_sends_per_campaign=10)
    assert first["campaigns"] == 1
    assert first["sent"] == 2
    assert [d["recipient_id"] for d in client.button_dms] == ["u_hasmi", "u_saalim"]

    # Second poll must send 0 duplicates
    second = svc.poll_active_campaigns(max_sends_per_campaign=10)
    assert second["sent"] == 0
    assert len(client.button_dms) == 2


def test_rewind_sends_previous_users_and_retries_failed_states(tmp_path: Path):
    comments = [
        {"id": "c_2", "text": "Adobe", "from": {"id": "u_nithin", "username": "its_me_nithin248"}, "replies": {"data": []}},
        {"id": "c_1", "text": "Adobe", "from": {"id": "u_hasmi", "username": "ll_hasmi_ll"}, "replies": {"data": []}},
    ]
    client = FakePollingMetaClient({"18117713285165063": comments})
    store, _ig, svc = _make_service(tmp_path, client)
    camp = _create_live_campaign(store, any_comment_dm=False)

    # Simulate a previous transient failure for u_hasmi
    client.fail_next_dm = True
    svc.handle_comment_event("ig_spidey", camp["media_id"], "c_1", "u_hasmi", "ll_hasmi_ll", "Adobe")
    st_failed = store.get_dm_state(camp["id"], "u_hasmi")
    assert st_failed is not None and st_failed["status"] == "FAILED"

    # Rewind should retry u_hasmi AND send to u_nithin
    res = svc.rewind_campaign(user_id=1, campaign_id=camp["id"])
    assert res is not None
    assert res["rewind"]["retried"] == 1
    assert res["rewind"]["sent"] == 1
    assert res["rewind"]["failed"] == 0
    assert {d["recipient_id"] for d in client.button_dms} == {"u_hasmi", "u_nithin"}

    # Second Rewind sends 0 duplicates and skips both
    res2 = svc.rewind_campaign(user_id=1, campaign_id=camp["id"])
    assert res2 is not None
    assert res2["rewind"]["sent"] == 0
    assert res2["rewind"]["retried"] == 0
    assert res2["rewind"]["skipped_already_sent"] == 2


def test_api_routes_any_comment_dm_and_rewind(tmp_path: Path):
    comments = [
        {"id": "c_1", "text": "Random comment!", "from": {"id": "u_1", "username": "fan_one"}, "replies": {"data": []}},
    ]
    client = FakePollingMetaClient({"18117713285165063": comments})
    store, ig_store, svc = _make_service(tmp_path, client)

    app = Flask(__name__)
    app.secret_key = "test-secret"

    def require_user(fn):
        def wrapper(*args, **kwargs):
            g.api_user = {"id": 1, "email": "test@example.com"}
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper

    bp = create_campaigns_blueprint(
        store=store,
        service=svc,
        ig_store=ig_store,
        require_login=require_user,
        require_api_user=require_user,
        get_public_base_url=lambda _u: "https://example.com",
    )
    app.register_blueprint(bp)
    test_client = app.test_client()

    # Create campaign with any_comment_dm=True and empty keyword
    resp = test_client.post(
        "/campaigns/api/create",
        json={
            "media_id": "18117713285165063",
            "comment_keyword": "",
            "any_comment_dm": True,
            "source_url": "https://www.airtel.in/adobe",
            "auto_live_threshold": 0,
            "follow_required": False,
            "opening_dm_enabled": False,
        },
    )
    assert resp.status_code == 201
    camp = resp.get_json()["campaign"]
    assert camp["any_comment_dm"] is True
    assert camp["comment_keyword"] == "*"

    # Trigger Rewind via API
    rw = test_client.post(f"/campaigns/api/{camp['id']}/rewind", json={})
    assert rw.status_code == 200
    data = rw.get_json()
    assert data["rewind"]["sent"] == 1
    assert len(client.button_dms) == 1

    # Pause campaign -> Rewind returns 400
    test_client.post(f"/campaigns/api/{camp['id']}/pause")
    rw_paused = test_client.post(f"/campaigns/api/{camp['id']}/rewind", json={})
    assert rw_paused.status_code == 400

    # Worker initializes cleanly with comment_poll_interval_sec
    worker = CampaignFallbackWorker(svc, poll_interval_sec=30.0, comment_poll_interval_sec=60.0)
    assert worker.comment_poll_interval_sec == 60.0


def test_rewind_handles_instagram_login_comments_without_from_id(tmp_path: Path):
    """Instagram Login GET /{media_id}/comments frequently omits from.id and only returns top-level username."""
    comments = [
        {"id": "c_103", "text": "Adobe", "username": "__saalim_.lx", "replies": {"data": []}},
        {"id": "c_102", "text": "Yyyy", "username": "1k_shariful_6_7", "replies": {"data": []}},
        {"id": "c_101", "text": "Adobe", "username": "spideyxtech", "replies": {"data": []}},
        {
            "id": "c_100",
            "text": "Adobe",
            "username": "already_answered",
            "replies": {"data": [{"id": "r_1", "username": "spideyxtech"}]},
        },
    ]
    client = FakePollingMetaClient({"18117713285165063": comments})
    store, _ig, svc = _make_service(tmp_path, client)
    camp = _create_live_campaign(store, any_comment_dm=True)

    res = svc.rewind_campaign(user_id=1, campaign_id=camp["id"])
    assert res is not None
    rw = res["rewind"]
    assert rw["raw_api_count"] == 4
    assert rw["scanned"] == 3  # skips owner's own comment c_101
    assert rw["skipped_already_sent"] == 1  # skips c_100 where owner already replied
    assert rw["sent"] == 2
    assert [d["comment_id"] for d in client.button_dms] == ["c_102", "c_103"]

    # Second Rewind sends 0 duplicates
    res2 = svc.rewind_campaign(user_id=1, campaign_id=camp["id"])
    assert res2 is not None
    assert res2["rewind"]["sent"] == 0
    assert res2["rewind"]["skipped_already_sent"] == 3


def test_meta_api_list_media_comments_falls_back_to_basic_fields():
    from ViralOS.server.instagram.meta_api import MetaGraphClient

    calls: List[Dict[str, Any]] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: Dict[str, Any]):
            self.status_code = status_code
            self.ok = 200 <= status_code < 300
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class FakeHTTP:
        def get(self, url, params=None, timeout=20, **kwargs):
            calls.append({"url": url, "params": dict(params or {})})
            if len(calls) == 1:
                # Primary call with from{id,username} returns empty array
                return FakeResp(200, {"data": []})
            # Fallback call with basic fields returns real comments
            return FakeResp(200, {"data": [{"id": "c_9", "text": "Adobe", "username": "ll_hasmi_ll"}]})

    mc = MetaGraphClient("ig_spidey", "tok_test", meta_login="INSTAGRAM", session_http=FakeHTTP())
    rows = mc.list_media_comments("18117713285165063", limit=50)
    assert len(calls) == 2
    assert "from{id,username}" in calls[0]["params"]["fields"]
    assert "from" not in calls[1]["params"]["fields"]
    assert len(rows) == 1 and rows[0]["username"] == "ll_hasmi_ll"
    # Synthetic fallback IDs safely return None in check_is_following
    assert mc.check_is_following("user:ll_hasmi_ll") is None


def test_api_media_picker_and_change_campaign_reel(tmp_path: Path):
    client = FakePollingMetaClient()
    client.list_recent_media = lambda limit=30: [
        {
            "id": "18117713285165063",
            "caption": "Airtel SIM Users: Claim Adobe Express",
            "media_type": "VIDEO",
            "media_product_type": "REELS",
            "thumbnail_url": "https://cdn.example.com/r1.jpg",
            "permalink": "https://www.instagram.com/reel/abc/",
            "timestamp": "2026-12-19T12:00:00+0000",
            "like_count": 42,
            "comments_count": 5,
        },
        {
            "id": "18999999999999999",
            "caption": "New Viral AI Reel",
            "media_type": "VIDEO",
            "media_product_type": "REELS",
            "thumbnail_url": "https://cdn.example.com/r2.jpg",
            "permalink": "https://www.instagram.com/reel/xyz/",
            "timestamp": "2026-12-20T01:00:00+0000",
            "like_count": 120,
            "comments_count": 14,
        },
    ]
    store, ig_store, svc = _make_service(tmp_path, client)
    camp1 = _create_live_campaign(store, any_comment_dm=True)

    app = Flask(__name__)
    app.secret_key = "test-secret"

    def require_user(fn):
        def wrapper(*args, **kwargs):
            g.api_user = {"id": 1, "email": "test@example.com"}
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper

    bp = create_campaigns_blueprint(
        store=store,
        service=svc,
        ig_store=ig_store,
        require_login=require_user,
        require_api_user=require_user,
        get_public_base_url=lambda _u: "https://example.com",
    )
    app.register_blueprint(bp)
    tc = app.test_client()

    # 1. Browse Reels endpoint returns normalized items with comments_count
    mresp = tc.get("/campaigns/api/media")
    assert mresp.status_code == 200
    mdata = mresp.get_json()
    assert len(mdata["media"]) == 2
    assert mdata["media"][1]["id"] == "18999999999999999"
    assert mdata["media"][1]["comments_count"] == 14

    # 2. Change Reel (media_id) on existing campaign via PUT
    uresp = tc.put(f"/campaigns/api/{camp1['id']}", json={"media_id": "18999999999999999"})
    assert uresp.status_code == 200
    assert uresp.get_json()["campaign"]["media_id"] == "18999999999999999"

    # 3. Token-prefix host auto-detection in MetaGraphClient
    from ViralOS.server.instagram.meta_api import MetaGraphClient
    c_fb = MetaGraphClient("17841441880953555", "EAAtesttoken123", meta_login="INSTAGRAM")
    assert "graph.facebook.com" in c_fb.base_url
    c_ig = MetaGraphClient("1383674534839502", "IGAtesttoken123", meta_login="UNIFIED")
    assert "graph.instagram.com" in c_ig.base_url
