"""Tests for ViralOS Analytics Blueprint, auto-sync, derived metrics, IG Insights sync, and AI exports."""
import io
import json
import os
import secrets
from unittest import mock

os.environ["DISABLE_POLLER"] = "true"

import sys
import types


def _ensure_google_stubs():
    try:
        import google.auth  # noqa: F401
        import googleapiclient.discovery  # noqa: F401
        return
    except Exception:
        pass
    if "googleapiclient.errors" in sys.modules:
        return

    class FakeHttpError(Exception):
        def __init__(self, status_code: int, message: str = "http error"):
            super().__init__(message)
            self.status_code = status_code
            self.resp = types.SimpleNamespace(status=status_code)

    sys.modules.setdefault("google", types.ModuleType("google"))
    sys.modules["google.auth"] = types.ModuleType("google.auth")
    sys.modules["google.auth.transport"] = types.ModuleType("google.auth.transport")
    req_mod = types.ModuleType("google.auth.transport.requests")
    req_mod.Request = object
    sys.modules["google.auth.transport.requests"] = req_mod
    sys.modules["google.oauth2"] = types.ModuleType("google.oauth2")
    creds_mod = types.ModuleType("google.oauth2.credentials")
    creds_mod.Credentials = object
    sys.modules["google.oauth2.credentials"] = creds_mod
    sys.modules["googleapiclient"] = types.ModuleType("googleapiclient")
    disc_mod = types.ModuleType("googleapiclient.discovery")
    disc_mod.build = lambda *a, **kw: None
    sys.modules["googleapiclient.discovery"] = disc_mod
    err_mod = types.ModuleType("googleapiclient.errors")
    err_mod.HttpError = FakeHttpError
    sys.modules["googleapiclient.errors"] = err_mod
    http_mod = types.ModuleType("googleapiclient.http")
    http_mod.MediaFileUpload = object
    http_mod.MediaIoBaseDownload = object
    http_mod.MediaIoBaseUpload = object
    sys.modules["googleapiclient.http"] = http_mod


_ensure_google_stubs()

from ViralOS.server import app as app_mod
from ViralOS.server.analytics.models import CSV_COLUMNS, THEME_CSV_COLUMNS, compute_derived_metrics


def _make_verified_user(prefix: str = "an_user"):
    tag = secrets.token_hex(4)
    uid = app_mod.db.create_user(
        f"Analytics {tag}",
        f"{prefix}_{tag}@example.com",
        "StrongPass123",
        is_verified=True,
    )
    return app_mod.db.get_user_by_id(uid)


def _auth_client(user):
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = user["id"]
    return client


def test_app_routes_and_analytics_dashboard_render():
    user = _make_verified_user("render")
    client = _auth_client(user)

    for path in ("/analytics", "/dashboard", "/connections", "/settings", "/health"):
        resp = client.get(path)
        assert resp.status_code == 200, f"Expected 200 for {path}, got {resp.status_code}"

    an_html = client.get("/analytics").get_data(as_text=True)
    assert "Analytics &amp; Growth Intelligence" in an_html
    assert "Sync IG Insights" in an_html
    assert "Copy Gemini AI Brief" in an_html
    assert "/analytics/export/csv" in an_html


def test_derived_metrics_and_viral_score():
    rec = compute_derived_metrics({
        "views": 10000,
        "likes": 800,
        "comments": 100,
        "shares": 400,
        "saves": 300,
        "duration_sec": 30.0,
        "avg_watch_time_sec": 24.0,
        "skip_rate_3s_pct": 20.0,
    })
    assert rec["share_rate_pct"] == 4.0
    assert rec["save_rate_pct"] == 3.0
    assert rec["comment_rate_pct"] == 1.0
    assert rec["engagement_rate_pct"] == 16.0
    assert rec["retention_pct"] == 80.0
    # 0.35*80 + 0.30*100 + 0.20*75 + 0.15*75 = 28 + 30 + 15 + 11.25 = 84.25 -> 84.2 or 84.3
    assert 80.0 <= rec["viral_score"] <= 90.0


def test_auto_sync_on_api_trigger_and_upload_file():
    user = _make_verified_user("autosync")
    client = _auth_client(user)

    # 1) /api/trigger with analytics metadata
    r1 = client.post(
        "/api/trigger",
        json={
            "video_url": f"https://example.com/{secrets.token_hex(4)}.mp4",
            "yt_title": "Claude Code Hidden Trick",
            "scheduled_for": 4102444800,  # future scheduled so worker doesn't run live HTTP
            "channel_handle": "@spideyxtech",
            "episode_number": "EP 19",
            "content_pillar": "Core Tech Repo",
            "category": "AI Tool",
            "visual_theme": "Cyber Terminal",
            "hook_type": "Shock",
            "cover_style": "Nano Banana",
            "comment_keyword": "CLAUDE",
            "pdf_guide_used": "Yes",
        },
    )
    assert r1.status_code == 200
    job_id = r1.get_json()["job_id"]

    rec = app_mod.analytics_service.get_video(user["id"], job_id)
    assert rec is not None
    assert rec["title"] == "Claude Code Hidden Trick"
    assert rec["channel_handle"] == "@spideyxtech"
    assert rec["episode_number"] == "EP 19"
    assert rec["visual_theme"] == "Cyber Terminal"
    assert rec["hook_type"] == "Shock"
    assert rec["cover_style"] == "Nano Banana"
    assert rec["comment_keyword"] == "CLAUDE"
    assert rec["pdf_guide_used"] == "Yes"

    # 2) /api/upload-file with form metadata
    r2 = client.post(
        "/api/upload-file",
        data={
            "file": (io.BytesIO(b"fake-mp4-bytes-" + secrets.token_bytes(8)), "bgmi_news.mp4"),
            "yt_title": "BGMI 3.8 Update Leak",
            "scheduled_for_iso": "2099-01-01T12:30:00Z",
            "channel_handle": "@spidey_official_777",
            "content_pillar": "BGMI News",
            "visual_theme": "Esports Red",
            "hook_type": "Breaking",
        },
        content_type="multipart/form-data",
    )
    assert r2.status_code == 200
    job_id_2 = r2.get_json()["job_id"]
    rec2 = app_mod.analytics_service.get_video(user["id"], job_id_2)
    assert rec2 is not None
    assert rec2["channel_handle"] == "@spidey_official_777"
    assert rec2["content_pillar"] == "BGMI News"
    assert rec2["visual_theme"] == "Esports Red"


def test_drive_ingest_reads_optional_analytics_json():
    user = _make_verified_user("drivean")
    uid = user["id"]
    app_mod.db.set_setting(uid, "drive_folder_id", "folder-an-1")
    app_mod.db.set_setting(uid, "require_approval_before_post", "true")
    app_mod.db.set_setting(uid, "auto_delete_drive_after_upload", "false")

    sidecar = {
        "yt_title": "Open-Source Voice AI Repo",
        "channel_handle": "@spideyxtech",
        "episode_number": "EP 44",
        "content_pillar": "Core Tech Repo",
        "category": "GitHub Repo",
        "visual_theme": "Neon Grid",
        "hook_type": "Question",
        "cover_style": "Code Render",
        "comment_keyword": "VOICE",
        "pdf_guide_used": True,
        "source_url": "https://github.com/example/voice-ai",
    }

    fake_up = mock.MagicMock()
    fake_up.drive_ready = True
    fake_up.youtube_ready = True
    fake_up.instagram_ready = False
    fake_up.list_drive_files.return_value = [
        {"id": f"mp4-{secrets.token_hex(4)}", "name": "voice_ai.mp4"},
        {"id": f"json-{secrets.token_hex(4)}", "name": "voice_ai.json"},
    ]

    def _dl(fid, dest):
        dest.write_text(json.dumps(sidecar), encoding="utf-8")
        return dest

    fake_up.download_from_drive.side_effect = _dl

    with mock.patch.object(app_mod, "get_user_uploaders", return_value=fake_up), \
         mock.patch.object(app_mod, "get_global_mailsetu"):
        queued = app_mod.scan_drive_folder_for_user(uid)

    assert len(queued) == 1
    rec = app_mod.analytics_service.get_video(uid, queued[0])
    assert rec is not None
    assert rec["status"] == "Ready to Post"
    assert rec["episode_number"] == "EP 44"
    assert rec["visual_theme"] == "Neon Grid"
    assert rec["hook_type"] == "Question"
    assert rec["cover_style"] == "Code Render"
    assert rec["pdf_guide_used"] == "Yes"
    assert rec["source_url"] == "https://github.com/example/voice-ai"


def test_sync_instagram_insights_preserves_manual_skip_and_non_follower():
    user = _make_verified_user("igsync")
    client = _auth_client(user)

    # Create a posted video with manual skip_rate_3s_pct & non_follower_reach_pct
    created = app_mod.analytics_service.create_manual_video(user["id"], {
        "title": "AI Agent Workflow",
        "ig_media_id": "180999888777",
        "channel_handle": "@spideyxtech",
        "status": "Posted",
        "duration_sec": 40.0,
        "skip_rate_3s_pct": 18.5,
        "non_follower_reach_pct": 82.0,
    })

    fake_up = mock.MagicMock()
    fake_up.instagram_ready = True
    fake_up.meta_token = "EAAG_FAKE_TOKEN"
    fake_up._ig_graph_base = "https://graph.facebook.com/v22.0"

    basic_resp = mock.MagicMock(ok=True, status_code=200)
    basic_resp.json.return_value = {"id": "180999888777", "like_count": 950, "comments_count": 64}

    insights_resp = mock.MagicMock(ok=True, status_code=200)
    insights_resp.json.return_value = {
        "data": [
            {"name": "views", "values": [{"value": 15200}]},
            {"name": "reach", "values": [{"value": 12400}]},
            {"name": "shares", "values": [{"value": 510}]},
            {"name": "saved", "values": [{"value": 420}]},
            {"name": "ig_reels_avg_watch_time", "values": [{"value": 28400}]},  # 28.4s in ms
        ]
    }

    with mock.patch("ViralOS.server.analytics.service.requests.get", side_effect=[basic_resp, insights_resp]), \
         mock.patch("ViralOS.server.services.runtime.get_user_uploaders", return_value=fake_up):
        res = app_mod.analytics_service.sync_instagram_insights(user["id"], fake_up)

    assert res["ok"] is True
    assert res["synced"] == 1
    assert res["failed"] == 0

    updated = app_mod.analytics_service.get_video(user["id"], created["video_id"])
    assert updated["views"] == 15200
    assert updated["unique_viewers"] == 12400
    assert updated["likes"] == 950
    assert updated["comments"] == 64
    assert updated["shares"] == 510
    assert updated["saves"] == 420
    assert updated["avg_watch_time_sec"] == 28.4
    # CRITICAL: Manual metrics must NOT be overwritten
    assert updated["skip_rate_3s_pct"] == 18.5
    assert updated["non_follower_reach_pct"] == 82.0
    assert updated["last_synced_at"] != ""

    # Verify HTTP endpoint POST /analytics/sync-instagram fails gracefully when IG is not connected
    resp = client.post("/analytics/sync-instagram", json={})
    assert resp.status_code in (200, 400)


def test_exports_csv_themes_summary_and_ai_brief():
    user = _make_verified_user("exports")
    client = _auth_client(user)

    app_mod.analytics_service.create_manual_video(user["id"], {
        "title": "Winner Reel",
        "channel_handle": "@spideyxtech",
        "episode_number": "EP 1",
        "content_pillar": "Core Tech Repo",
        "visual_theme": "Cyber Terminal",
        "hook_type": "Shock",
        "cover_style": "Nano Banana",
        "upload_slot": "6 PM IST",
        "status": "Posted",
        "duration_sec": 30,
        "views": 20000,
        "likes": 1800,
        "comments": 150,
        "shares": 900,
        "saves": 700,
        "avg_watch_time_sec": 25,
        "skip_rate_3s_pct": 15.0,
    })
    app_mod.analytics_service.create_manual_video(user["id"], {
        "title": "Slow Reel",
        "channel_handle": "@spidey_official_777",
        "episode_number": "EP 2",
        "content_pillar": "Gaming Clip",
        "visual_theme": "Minimal Dark",
        "hook_type": "Demo",
        "cover_style": "Auto Frame",
        "upload_slot": "3 AM",
        "status": "Posted",
        "duration_sec": 45,
        "views": 1200,
        "likes": 40,
        "comments": 2,
        "shares": 5,
        "saves": 3,
        "avg_watch_time_sec": 10,
        "skip_rate_3s_pct": 55.0,
    })

    # 1) Full CSV with UTF-8 BOM + channel filter
    r_csv = client.get("/analytics/export/csv?channel_handle=@spideyxtech")
    assert r_csv.status_code == 200
    assert r_csv.data.startswith(b"\xef\xbb\xbf")
    csv_text = r_csv.data.decode("utf-8-sig")
    header = csv_text.splitlines()[0].split(",")
    assert header == CSV_COLUMNS
    assert "Winner Reel" in csv_text
    assert "Slow Reel" not in csv_text

    # 2) Themes CSV with UTF-8 BOM
    r_tcsv = client.get("/analytics/export/themes-csv")
    assert r_tcsv.status_code == 200
    assert r_tcsv.data.startswith(b"\xef\xbb\xbf")
    t_header = r_tcsv.data.decode("utf-8-sig").splitlines()[0].split(",")
    assert t_header == THEME_CSV_COLUMNS

    # 3) Summary JSON
    r_sum = client.get("/analytics/api/summary.json")
    assert r_sum.status_code == 200
    summary = r_sum.get_json()
    assert "@spideyxtech" in summary["recent_posted_per_channel"]
    assert len(summary["top_3_winning_combos"]) >= 1
    assert summary["top_3_winning_combos"][0]["visual_theme"] == "Cyber Terminal"
    assert summary["best_posting_slot"]["label"] == "6 PM IST"
    assert summary["recommended_next_pillar"]["label"] == "Core Tech Repo"

    # 4) Compact AI Brief Markdown
    r_brief = client.get("/analytics/export/ai-brief")
    assert r_brief.status_code == 200
    brief = r_brief.get_data(as_text=True)
    assert "ViralOS Analytics AI Brief" in brief
    assert "Top 3 Winning Combos" in brief
    assert "Cyber Terminal" in brief


def test_fetch_ig_media_insights_isolates_views_when_watch_time_fails(tmp_path, monkeypatch):
    """If Meta rejects watch-time or a combined batch, `views` must still be fetched via clean batch or individual probe."""
    from ViralOS.server.analytics.service import AnalyticsService
    svc = AnalyticsService(tmp_path / "analytics.db")

    class DummyResp:
        def __init__(self, ok, payload, status_code=200):
            self.ok = ok
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def fake_get(url, params=None, timeout=20):
        params = params or {}
        if url.endswith("/ig_media_999"):
            return DummyResp(True, {"id": "ig_media_999", "like_count": 42, "comments_count": 5})
        if url.endswith("/ig_media_999/insights"):
            m = params.get("metric", "")
            # Simulate Meta rejecting `ig_reels_avg_watch_time` and combined `views,reach,likes,...`
            if "ig_reels_avg_watch_time" in m:
                return DummyResp(False, {"error": {"message": "Unsupported metric"}}, 400)
            if "views," in m:
                return DummyResp(False, {"error": {"message": "Invalid combination"}}, 400)
            if m == "reach,likes,comments,shares,saved":
                return DummyResp(True, {"data": [
                    {"name": "reach", "values": [{"value": 1200}]},
                    {"name": "shares", "values": [{"value": 18}]},
                    {"name": "saved", "values": [{"value": 24}]},
                ]})
            if m == "views":
                # Meta v22 total_value shape
                return DummyResp(True, {"data": [
                    {"name": "views", "total_value": {"value": 3450}},
                ]})
        return DummyResp(False, {"error": {"message": "Not found"}}, 404)

    monkeypatch.setattr("ViralOS.server.analytics.service.requests.get", fake_get)

    class FakeUploader:
        instagram_ready = True
        meta_token = "IGA_TEST_TOKEN"
        ig_user_id = "178414000000"
        _ig_graph_base = "https://graph.instagram.com/v22.0"

    metrics, warnings = svc.fetch_ig_media_insights(FakeUploader(), "ig_media_999")
    assert metrics["views"] == 3450
    assert metrics["unique_viewers"] == 1200
    assert metrics["shares"] == 18
    assert metrics["saves"] == 24
    assert metrics["likes"] == 42


def test_sync_instagram_insights_uses_oauth_token_and_backfills_missing_media_id(tmp_path, monkeypatch):
    """OAuth-connected ig_accounts work even when manual uploader.instagram_ready is False, and backfill missing ig_media_id."""
    class FakeIgStore:
        def list_accounts(self, user_id=None, active_only=True, include_token=False):
            return [{
                "instagram_id": "178414999999",
                "username": "spideyxofficial777",
                "meta_login": "INSTAGRAM",
                "access_token": "IGA_OAUTH_SECRET" if include_token else "",
            }]

    from ViralOS.server.analytics.service import AnalyticsService
    svc = AnalyticsService(tmp_path / "analytics.db", ig_store=FakeIgStore())
    rec = svc.create_manual_video(1, {
        "title": "Top 5 Open Source AI Agents in 2026",
        "status": "Posted",
        "ig_media_id": "",
    })

    class DummyResp:
        def __init__(self, ok, payload, status_code=200):
            self.ok = ok
            self._payload = payload
            self.status_code = status_code

        def json(self):
            return self._payload

    def fake_get(url, params=None, timeout=20):
        params = params or {}
        if url.endswith("/me/media"):
            return DummyResp(True, {"data": [
                {"id": "18000000000012345", "caption": "Top 5 Open Source AI Agents in 2026 #ai #tech"}
            ]})
        if url.endswith("/18000000000012345"):
            return DummyResp(True, {"id": "18000000000012345", "like_count": 310, "comments_count": 21})
        if url.endswith("/18000000000012345/insights"):
            m = params.get("metric", "")
            if m == "views,reach,likes,comments,shares,saved":
                return DummyResp(True, {"data": [
                    {"name": "views", "values": [{"value": 9876}]},
                    {"name": "reach", "values": [{"value": 6400}]},
                    {"name": "shares", "values": [{"value": 120}]},
                    {"name": "saved", "values": [{"value": 85}]},
                ]})
            if m == "ig_reels_avg_watch_time":
                return DummyResp(True, {"data": [{"name": "ig_reels_avg_watch_time", "values": [{"value": 14500}]}]})
        return DummyResp(False, {"error": {"message": "Not found"}}, 404)

    monkeypatch.setattr("ViralOS.server.analytics.service.requests.get", fake_get)

    class EmptyUploader:
        instagram_ready = False
        meta_token = ""
        ig_user_id = ""

    res = svc.sync_instagram_insights(1, EmptyUploader())
    assert res["ok"] is True
    assert res["linked_media_ids"] == 1
    assert res["synced"] == 1

    updated = svc.get_video(1, rec["video_id"])
    assert updated["ig_media_id"] == "18000000000012345"
    assert updated["views"] == 9876
    assert updated["unique_viewers"] == 6400
    assert updated["avg_watch_time_sec"] == 14.5


def test_import_ig_account_reels_and_prune_youtube_only_jobs(tmp_path, monkeypatch):
    """Sync IG Insights auto-imports real IG Reels from connected account and prunes YouTube-only jobs from IG Analytics."""
    import sqlite3
    from ViralOS.server.analytics.service import AnalyticsService

    db_path = tmp_path / "prune_import.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE jobs (job_id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, status TEXT, platforms TEXT, youtube_url TEXT, instagram_id TEXT, created_at REAL, updated_at REAL)"
        )
        conn.execute(
            "INSERT INTO jobs VALUES ('yt_only_1', 1, 'GTA 6 Short #shorts', 'done', 'youtube', 'https://youtube.com/shorts/xyz12345678', '', 1700000000, 1700000100)"
        )

    class FakeIgStore:
        def list_accounts(self, user_id=None, active_only=True, include_token=False):
            return [{
                "instagram_id": "178414000777",
                "username": "spideyxofficial777",
                "meta_login": "INSTAGRAM",
                "access_token": "IGA_LIVE_TOKEN" if include_token else "",
            }]

    svc = AnalyticsService(db_path, ig_store=FakeIgStore())
    # Simulate old v1 migration having put the YouTube-only job into video_analytics
    svc.sync_from_job({"job_id": "yt_only_1", "user_id": 1, "title": "GTA 6 Short #shorts", "status": "done", "youtube_url": "https://youtube.com/shorts/xyz12345678", "instagram_id": ""})
    assert len(svc.list_videos(1)) == 1
    assert svc.prune_youtube_only_jobs() == 1
    assert len(svc.list_videos(1)) == 0

    class DummyResp:
        def __init__(self, ok, payload, status_code=200):
            self.ok = ok
            self._payload = payload
            self.status_code = status_code
        def json(self):
            return self._payload

    def fake_get(url, params=None, timeout=20):
        params = params or {}
        if url.endswith("/me/media"):
            return DummyResp(True, {"data": [
                {
                    "id": "180999888777",
                    "caption": "Real Instagram Reel on @spideyxofficial777\n#ai",
                    "media_type": "VIDEO",
                    "media_product_type": "REELS",
                    "timestamp": "2026-12-12T10:00:00+0000",
                    "permalink": "https://www.instagram.com/reel/ABC123/",
                    "like_count": 150,
                    "comments_count": 12,
                }
            ]})
        if url.endswith("/180999888777"):
            return DummyResp(True, {"id": "180999888777", "like_count": 150, "comments_count": 12})
        if url.endswith("/180999888777/insights"):
            m = params.get("metric", "")
            if m == "views,reach,likes,comments,shares,saved":
                return DummyResp(True, {"data": [
                    {"name": "views", "values": [{"value": 12400}]},
                    {"name": "reach", "values": [{"value": 8900}]},
                    {"name": "shares", "values": [{"value": 95}]},
                    {"name": "saved", "values": [{"value": 60}]},
                ]})
            if m == "ig_reels_avg_watch_time":
                return DummyResp(True, {"data": [{"name": "ig_reels_avg_watch_time", "values": [{"value": 11200}]}]})
        return DummyResp(False, {"error": {"message": "Not found"}}, 404)

    monkeypatch.setattr("ViralOS.server.analytics.service.requests.get", fake_get)

    class EmptyUploader:
        instagram_ready = False
        meta_token = ""
        ig_user_id = ""

    res = svc.sync_instagram_insights(1, EmptyUploader())
    assert res["ok"] is True
    assert res["imported_reels"] == 1
    assert res["synced"] == 1
    vids = svc.list_videos(1)
    assert len(vids) == 1
    assert vids[0]["ig_media_id"] == "180999888777"
    assert vids[0]["views"] == 12400
    assert vids[0]["unique_viewers"] == 8900
