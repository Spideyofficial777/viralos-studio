import secrets
"""Tests for per-user Drive cover image attachment and ON/OFF toggle."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ViralOS.server import app as app_mod
from ViralOS.server.services.uploaders import CloudUploaders


def test_per_user_attach_drive_cover_toggle(monkeypatch):
    client = app_mod.app.test_client()
    db = app_mod.db

    uid_a = db.create_user("User A", f"cover_a_{secrets.token_hex(4)}@example.com", "Pass1234!", is_verified=True)
    uid_b = db.create_user("User B", f"cover_b_{secrets.token_hex(4)}@example.com", "Pass1234!", is_verified=True)
    user_a = db.get_user_by_id(uid_a)
    user_b = db.get_user_by_id(uid_b)

    # Default should be True (ON) for both users
    assert app_mod.user_attach_drive_cover(uid_a) is True
    assert app_mod.user_attach_drive_cover(uid_b) is True

    # User B turns cover attachment OFF via /api/settings
    res = client.post(
        "/api/settings",
        json={"attach_drive_cover": False},
        headers={"X-API-Secret": user_b["api_secret"]},
    )
    assert res.status_code == 200

    # User A remains ON, User B is OFF (strict per-user isolation)
    assert app_mod.user_attach_drive_cover(uid_a) is True
    assert app_mod.user_attach_drive_cover(uid_b) is False

    # Verify /api/settings GET and /api/credentials reflect the toggle
    s_b = client.get("/api/settings", headers={"X-API-Secret": user_b["api_secret"]}).get_json()
    c_b = client.get("/api/credentials", headers={"X-API-Secret": user_b["api_secret"]}).get_json()
    assert s_b["attach_drive_cover"] is False
    assert c_b["attach_drive_cover"] is False

    c_a = client.get("/api/credentials", headers={"X-API-Secret": user_a["api_secret"]}).get_json()
    assert c_a["attach_drive_cover"] is True


def test_serve_temp_media_mimetypes():
    client = app_mod.app.test_client()
    media_dir = app_mod.MEDIA_DIR
    media_dir.mkdir(parents=True, exist_ok=True)

    jpg = media_dir / "_test_cover.jpg"
    png = media_dir / "_test_cover.png"
    mp4 = media_dir / "_test_vid.mp4"
    try:
        jpg.write_bytes(b"\xff\xd8\xff\xe0testjpg")
        png.write_bytes(b"\x89PNG\r\n\x1a\ntestpng")
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42")

        r_jpg = client.get("/media/_test_cover.jpg")
        r_png = client.get("/media/_test_cover.png")
        r_mp4 = client.get("/media/_test_vid.mp4")

        assert r_jpg.status_code == 200 and r_jpg.mimetype == "image/jpeg"
        assert r_png.status_code == 200 and r_png.mimetype == "image/png"
        assert r_mp4.status_code == 200 and r_mp4.mimetype == "video/mp4"
    finally:
        for p in (jpg, png, mp4):
            p.unlink(missing_ok=True)


def test_upload_instagram_reels_passes_cover_url():
    up = CloudUploaders(
        creds={"ig_user_id": "1784140000", "meta_access_token": "tok_test"},
        allow_env_fallback=False,
    )

    calls = []

    def fake_post(url, data=None, timeout=None):
        calls.append((url, data))
        m = MagicMock()
        m.raise_for_status.return_value = None
        if url.endswith("/media"):
            m.json.return_value = {"id": "creation_123"}
        else:
            m.json.return_value = {"id": "reel_999"}
        return m

    def fake_get(url, params=None, timeout=None):
        m = MagicMock()
        m.raise_for_status.return_value = None
        m.json.return_value = {"status_code": "FINISHED"}
        return m

    with patch("ViralOS.server.services.uploaders.requests.post", side_effect=fake_post), \
         patch("ViralOS.server.services.uploaders.requests.get", side_effect=fake_get), \
         patch("ViralOS.server.services.uploaders.time.sleep", return_value=None):
        rid = up.upload_instagram_reels(
            "https://example.com/media/v.mp4",
            "Test caption",
            cover_url="https://example.com/media/v_cover.jpg",
        )
        assert rid == "reel_999"
        assert calls[0][1]["cover_url"] == "https://example.com/media/v_cover.jpg"

        calls.clear()
        rid2 = up.upload_instagram_reels("https://example.com/media/v.mp4", "No cover")
        assert rid2 == "reel_999"
        assert "cover_url" not in calls[0][1]
