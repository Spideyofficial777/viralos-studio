"""Tests for separate YouTube Shorts Analytics Blueprint and strict per-user OAuth account isolation."""
import os
import secrets
import sys
import types
from unittest import mock

os.environ["DISABLE_POLLER"] = "true"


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
from ViralOS.server.youtube_analytics.models import (
    YT_CSV_COLUMNS,
    YT_THEME_CSV_COLUMNS,
    compute_yt_derived_metrics,
    extract_yt_video_id,
    parse_iso8601_duration,
)


def _make_user(prefix: str = "yt_user"):
    tag = secrets.token_hex(4)
    uid = app_mod.db.create_user(
        f"Creator {tag}",
        f"{prefix}_{tag}@example.com",
        "StrongPass123",
        is_verified=True,
    )
    return app_mod.db.get_user_by_id(uid)


def _client_for(user):
    c = app_mod.app.test_client()
    with c.session_transaction() as sess:
        sess["user_id"] = user["id"]
    return c


def test_yt_parsers_and_viral_score():
    assert extract_yt_video_id("https://youtube.com/shorts/AbCdEf12345") == "AbCdEf12345"
    assert extract_yt_video_id("https://www.youtube.com/watch?v=XyZ_9876543&t=5s") == "XyZ_9876543"
    assert extract_yt_video_id("https://youtu.be/QwErTy12345") == "QwErTy12345"
    assert parse_iso8601_duration("PT42S") == 42.0
    assert parse_iso8601_duration("PT1M15S") == 75.0

    rec = compute_yt_derived_metrics({
        "views": 10000,
        "likes": 600,
        "comments": 50,
        "shares": 150,
        "subscribers_gained": 80,
        "duration_sec": 30.0,
        "avg_view_duration_sec": 27.0,
        "stayed_to_watch_pct": 76.0,
    })
    assert rec["avg_percentage_viewed"] == 90.0
    assert rec["engagement_rate_pct"] == 8.0
    assert rec["subs_per_1k_views"] == 8.0
    assert 85.0 <= rec["yt_viral_score"] <= 100.0


def test_youtube_route_is_separate_from_ig_route():
    user = _make_user("separate")
    client = _client_for(user)

    r_page = client.get("/youtube-analytics")
    assert r_page.status_code == 200
    html = r_page.get_data(as_text=True)
    assert "YouTube Shorts Analytics" in html
    assert "/youtube-analytics/export/csv" in html

    # Create a YouTube Short via /youtube-analytics/api/videos
    r_create = client.post("/youtube-analytics/api/videos", json={
        "title": "Only On YouTube Short",
        "youtube_url": "https://youtube.com/shorts/AbCdEf12345",
        "views": 5000,
        "likes": 300,
        "subscribers_gained": 25,
    })
    assert r_create.status_code == 201
    vid = r_create.get_json()["video"]["video_id"]

    # Must appear in /youtube-analytics/api/videos, NOT in IG /analytics/api/videos
    yt_list = client.get("/youtube-analytics/api/videos").get_json()["videos"]
    ig_list = client.get("/analytics/api/videos").get_json()["videos"]
    assert any(v["video_id"] == vid for v in yt_list)
    assert not any(v["video_id"] == vid for v in ig_list)


def test_per_user_oauth_ig_account_isolation_no_hardcoded_handles():
    user_a = _make_user("alice")
    user_b = _make_user("bob")

    # Connect OAuth Instagram account ONLY for User A
    app_mod.ig_store.upsert_account(
        user_id=user_a["id"],
        instagram_id="178414000011111",
        username="alice_creates",
        name="Alice",
        access_token="EAAG_ALICE_TOKEN",
    )
    # Connect a different OAuth Instagram account for User B
    app_mod.ig_store.upsert_account(
        user_id=user_b["id"],
        instagram_id="178414000022222",
        username="bob_builds",
        name="Bob",
        access_token="EAAG_BOB_TOKEN",
    )

    client_a = _client_for(user_a)
    client_b = _client_for(user_b)

    opts_a = client_a.get("/analytics/api/videos").get_json()["filter_options"]
    opts_b = client_b.get("/analytics/api/videos").get_json()["filter_options"]

    # User A sees ONLY @alice_creates, NEVER hardcoded @spideyxtech or User B's account
    assert "@alice_creates" in opts_a["channels"]
    assert "@bob_builds" not in opts_a["channels"]
    assert "@spideyxtech" not in opts_a["channels"]
    assert "@spidey_official_777" not in opts_a["channels"]
    assert opts_a["default_channel"] == "@alice_creates"

    # User B sees ONLY @bob_builds
    assert "@bob_builds" in opts_b["channels"]
    assert "@alice_creates" not in opts_b["channels"]
    assert "@spideyxtech" not in opts_b["channels"]
    assert opts_b["default_channel"] == "@bob_builds"

    # Brand new User C with no OAuth IG connected sees zero hardcoded handles + Connect prompt
    user_c = _make_user("charlie")
    client_c = _client_for(user_c)
    opts_c = client_c.get("/analytics/api/videos").get_json()["filter_options"]
    assert opts_c["channels"] == []
    assert opts_c["connected_accounts"] == []
    html_c = client_c.get("/analytics").get_data(as_text=True)
    assert "Connect Instagram Account" in html_c
    assert "@spideyxtech" not in html_c


def test_sync_youtube_stats_preserves_manual_metrics_and_exports():
    user = _make_user("ytsync")
    client = _client_for(user)

    rec = app_mod.youtube_analytics_service.create_manual_video(user["id"], {
        "title": "Python 3.13 Speed Test",
        "youtube_url": "https://youtube.com/shorts/YtSync12345",
        "status": "Posted",
        "visual_theme": "Code Split",
        "hook_type": "Comparison",
        "stayed_to_watch_pct": 78.5,
        "avg_view_duration_sec": 24.0,
        "subscribers_gained": 42,
    })

    fake_up = mock.MagicMock()
    fake_up.youtube_ready = True
    fake_up._youtube_creds.return_value = object()

    fake_yt_client = mock.MagicMock()
    fake_yt_client.videos.return_value.list.return_value.execute.return_value = {
        "items": [
            {
                "id": "YtSync12345",
                "statistics": {"viewCount": "14200", "likeCount": "980", "commentCount": "55"},
                "contentDetails": {"duration": "PT32S"},
            }
        ]
    }

    with mock.patch("ViralOS.server.youtube_analytics.service.build", return_value=fake_yt_client):
        res = app_mod.youtube_analytics_service.sync_youtube_stats(user["id"], fake_up)

    assert res["ok"] is True
    assert res["synced"] == 1

    updated = app_mod.youtube_analytics_service.get_video(user["id"], rec["video_id"])
    assert updated["views"] == 14200
    assert updated["likes"] == 980
    assert updated["comments"] == 55
    assert updated["duration_sec"] == 32.0
    # Manual YouTube Studio metrics must NOT be overwritten
    assert updated["stayed_to_watch_pct"] == 78.5
    assert updated["avg_view_duration_sec"] == 24.0
    assert updated["subscribers_gained"] == 42

    # Exports (UTF-8 BOM)
    r_csv = client.get("/youtube-analytics/export/csv")
    assert r_csv.status_code == 200 and r_csv.data.startswith(b"\xef\xbb\xbf")
    assert r_csv.data.decode("utf-8-sig").splitlines()[0].split(",") == YT_CSV_COLUMNS

    r_tcsv = client.get("/youtube-analytics/export/themes-csv")
    assert r_tcsv.status_code == 200 and r_tcsv.data.startswith(b"\xef\xbb\xbf")
    assert r_tcsv.data.decode("utf-8-sig").splitlines()[0].split(",") == YT_THEME_CSV_COLUMNS

    r_brief = client.get("/youtube-analytics/export/ai-brief")
    assert r_brief.status_code == 200
    assert "ViralOS YouTube Shorts AI Brief" in r_brief.get_data(as_text=True)


def test_stale_legacy_handle_never_leaks_and_cleanup_rewrites_it():
    user = _make_user("stale_fix")
    # Connect user's real OAuth IG account
    app_mod.ig_store.upsert_account(
        user_id=user["id"],
        instagram_id="178414000099999",
        username="real_creator_handle",
        name="Real Creator",
        access_token="EAAG_REAL",
    )
    # Simulate an old v1 migrated row carrying legacy hardcoded @spideyxtech
    old_rec = app_mod.analytics_service.create_manual_video(user["id"], {
        "title": "Legacy Migrated Reel",
        "channel_handle": "@spideyxtech",
        "status": "Posted",
    })

    client = _client_for(user)
    # Even BEFORE cleanup, filter_options['channels'] must show ONLY the user's OAuth account
    opts = client.get("/analytics/api/videos").get_json()["filter_options"]
    assert opts["channels"] == ["@real_creator_handle"]
    assert "@spideyxtech" not in opts["channels"]

    # Cleanup rewrites the stale legacy row to @real_creator_handle
    cleaned = app_mod.analytics_service.cleanup_stale_channel_handles(user["id"])
    assert cleaned >= 1
    refreshed = app_mod.analytics_service.get_video(user["id"], old_rec["video_id"])
    assert refreshed["channel_handle"] == "@real_creator_handle"


def test_admin_analytics_control_center_permissions_and_actions():
    import time
    regular = _make_user("reg_user")
    reg_client = _client_for(regular)
    assert reg_client.get("/admin/api/analytics/overview").status_code == 403

    # OTP-verified admin session
    admin_client = app_mod.app.test_client()
    with admin_client.session_transaction() as sess:
        sess["user_id"] = app_mod.default_admin["id"]
        sess["admin_otp_verified_at"] = time.time()

    r_ov = admin_client.get("/admin/api/analytics/overview")
    assert r_ov.status_code == 200
    data = r_ov.get_json()
    assert data["ok"] is True
    assert "totals" in data and "flags" in data and "users" in data

    r_cfg = admin_client.post("/admin/api/analytics/settings", json={"feature_ig_analytics": True, "feature_yt_analytics": True})
    assert r_cfg.status_code == 200 and r_cfg.get_json()["ok"] is True

    r_clean = admin_client.post("/admin/api/analytics/cleanup-handles")
    assert r_clean.status_code == 200 and r_clean.get_json()["ok"] is True


def test_sync_youtube_stats_falls_back_on_403_insufficient_permissions(tmp_path, monkeypatch):
    """If YouTube Data API returns 403 insufficientPermissions (youtube.upload-only token), fallback still populates views."""
    from ViralOS.server.youtube_analytics.service import YouTubeAnalyticsService

    svc = YouTubeAnalyticsService(tmp_path / "yt_fallback.db")
    rec = svc.create_manual_video(1, {
        "title": "Fallback Test Short",
        "status": "Posted",
        "youtube_url": "https://youtube.com/shorts/abc123XYZ99",
    })

    class FailingVideos:
        def list(self, **kwargs):
            return self
        def execute(self):
            raise RuntimeError('HttpError 403 "insufficientPermissions"')

    class FailingYT:
        def videos(self):
            return FailingVideos()

    monkeypatch.setattr("ViralOS.server.youtube_analytics.service.build", lambda *a, **kw: FailingYT())
    monkeypatch.setattr(
        YouTubeAnalyticsService,
        "_fetch_public_yt_stats",
        staticmethod(lambda yid: {
            "id": yid,
            "statistics": {"viewCount": 5432, "likeCount": 210, "commentCount": 14},
            "contentDetails": {"duration": "PT42S"},
        }),
    )

    class FakeUploader:
        youtube_ready = True
        def _youtube_creds(self):
            return object()

    res = svc.sync_youtube_stats(1, FakeUploader())
    assert res["ok"] is True
    assert res["synced"] == 1
    updated = svc.get_video(1, rec["video_id"])
    assert updated["views"] == 5432
    assert updated["likes"] == 210
    assert updated["duration_sec"] == 42.0
