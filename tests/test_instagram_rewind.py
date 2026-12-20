"""Tests for manual Rewind on /instagram/campaigns (InstagramAutomationWorker + API route)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from flask import Flask, g

from ViralOS.server.instagram.funnel import FunnelEngine
from ViralOS.server.instagram.routes import create_instagram_blueprint
from ViralOS.server.instagram.store import InstagramStore
from ViralOS.server.instagram.worker import InstagramAutomationWorker


class FakeIGClient:
    def __init__(self, comments_by_media: Dict[str, List[Dict[str, Any]]]):
        self.comments_by_media = comments_by_media

    def list_media_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self.comments_by_media.get(media_id, []))[:limit]


class FakeDB:
    def __init__(self):
        self.events = []

    def log_event(self, kind: str, msg: str, user_id: int = 0):
        self.events.append((kind, msg, user_id))


def test_instagram_campaign_rewind_queues_previous_comments_and_skips_duplicates(tmp_path: Path):
    store = InstagramStore(tmp_path / "viralos.db")
    acc = store.upsert_account(
        user_id=1,
        instagram_id="ig_spidey",
        username="spideyxtech",
        name="Spidey Tech",
        access_token="IGA_test_token",
        meta_login="INSTAGRAM",
    )
    camp = store.create_campaign(
        1,
        {
            "account_id": acc["id"],
            "name": "Airtel Adobe Express",
            "trigger_type": "specific_post",
            "target_media_id": "18117713285165063",
            "keyword_mode": "any",
            "keywords": [],
            "dm_text": "Claim Adobe Express!",
            "status": "active",
        },
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
    comments = [
        {"id": "c_3", "text": "Adobe", "timestamp": now_iso, "from": {"id": "u_3", "username": "__saalim_.lx"}, "replies": {"data": []}},
        {"id": "c_2", "text": "Yyyy", "timestamp": now_iso, "username": "1k_shariful_6_7", "replies": {"data": []}},
        {"id": "c_owner", "text": "Adobe", "timestamp": now_iso, "from": {"id": "ig_spidey", "username": "spideyxtech"}, "replies": {"data": []}},
        {
            "id": "c_replied",
            "text": "Adobe",
            "timestamp": now_iso,
            "from": {"id": "u_old", "username": "already_replied"},
            "replies": {"data": [{"from": {"id": "ig_spidey", "username": "spideyxtech"}}]},
        },
    ]
    fake_client = FakeIGClient({"18117713285165063": comments})
    funnel = FunnelEngine(store=store, get_public_base_url=lambda _u: "https://example.com", client_factory=lambda _a: fake_client)
    worker = InstagramAutomationWorker(store=store, funnel=funnel)

    app = Flask(__name__)
    app.secret_key = "test-secret"
    db = FakeDB()

    def require_user(fn):
        def wrapper(*args, **kwargs):
            g.api_user = {"id": 1}
            g.user = {"id": 1}
            return fn(*args, **kwargs)
        wrapper.__name__ = fn.__name__
        return wrapper

    bp = create_instagram_blueprint(
        store=store,
        db=db,
        require_login=require_user,
        require_api_user=require_user,
        get_public_base_url=lambda _u: "https://example.com",
        get_state_secret=lambda: "state-secret",
        worker=worker,
    )
    app.register_blueprint(bp)
    tc = app.test_client()

    # Run Rewind via API
    r = tc.post(f"/api/instagram/campaigns/{camp['id']}/rewind", json={})
    assert r.status_code == 200
    rw = r.get_json()["rewind"]
    assert rw["raw_api_count"] == 4
    assert rw["scanned"] == 3  # excludes owner comment
    assert rw["skipped_already_sent"] == 1  # excludes c_replied
    assert rw["queued"] == 2

    # Claim c_2 and c_3 as delivered, then re-run Rewind -> 0 queued
    store.try_claim_delivery(camp["id"], acc["id"], "c_2", "user:1k_shariful_6_7", "1k_shariful_6_7")
    store.try_claim_delivery(camp["id"], acc["id"], "c_3", "u_3", "__saalim_.lx")
    r2 = tc.post(f"/api/instagram/campaigns/{camp['id']}/rewind", json={})
    assert r2.status_code == 200
    rw2 = r2.get_json()["rewind"]
    assert rw2["queued"] == 0
    assert rw2["skipped_already_sent"] == 3

    # Pause campaign -> Rewind returns 400
    store.update_campaign(camp["id"], 1, {"status": "paused"})
    r3 = tc.post(f"/api/instagram/campaigns/{camp['id']}/rewind", json={})
    assert r3.status_code == 400
