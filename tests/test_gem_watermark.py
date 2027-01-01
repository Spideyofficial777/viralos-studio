"""Comprehensive test suite for ViralOS/gem Gemini Watermark Remover integration."""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import requests


def _ensure_google_stubs():
    """Provide minimal google/googleapiclient stubs only when not installed locally."""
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

    google_mod = sys.modules.setdefault("google", types.ModuleType("google"))
    auth_mod = types.ModuleType("google.auth")
    transport_mod = types.ModuleType("google.auth.transport")
    req_mod = types.ModuleType("google.auth.transport.requests")
    req_mod.Request = object
    oauth2_mod = types.ModuleType("google.oauth2")
    creds_mod = types.ModuleType("google.oauth2.credentials")
    creds_mod.Credentials = object

    gapi_mod = types.ModuleType("googleapiclient")
    disc_mod = types.ModuleType("googleapiclient.discovery")
    disc_mod.build = lambda *a, **kw: None
    err_mod = types.ModuleType("googleapiclient.errors")
    err_mod.HttpError = FakeHttpError
    http_mod = types.ModuleType("googleapiclient.http")
    http_mod.MediaFileUpload = lambda *a, **kw: ("MediaFileUpload", a, kw)
    http_mod.MediaIoBaseDownload = object
    http_mod.MediaIoBaseUpload = object

    for name, mod in {
        "google": google_mod,
        "google.auth": auth_mod,
        "google.auth.transport": transport_mod,
        "google.auth.transport.requests": req_mod,
        "google.oauth2": oauth2_mod,
        "google.oauth2.credentials": creds_mod,
        "googleapiclient": gapi_mod,
        "googleapiclient.discovery": disc_mod,
        "googleapiclient.errors": err_mod,
        "googleapiclient.http": http_mod,
    }.items():
        sys.modules[name] = mod


_ensure_google_stubs()

# Isolate test data directory and disable background poller before importing app
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATA_DIR"] = _TMP_DIR.name
os.environ["DISABLE_POLLER"] = "1"
os.environ.setdefault("FLASK_SECRET_KEY", "test-secret-key-viralos-gem-32chars")

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from ViralOS.gem import (
    GemCoverProcessor,
    GemStore,
    GemWatermarkClient,
    GemWatermarkClientError,
    detect_image_format,
    mask_api_key,
)
from ViralOS.server import app as app_mod

# Minimal valid image headers/bytes for PNG, JPEG, WebP
SAMPLE_PNG_ORIG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR_ORIG_WATERMARK_BYTES"
SAMPLE_PNG_CLEAN = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR_CLEAN_NO_WATERMARK"
SAMPLE_JPG_ORIG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01ORIG_JPG_BYTES"
SAMPLE_JPG_CLEAN = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01CLEAN_JPG_BYTES"
SAMPLE_WEBP_ORIG = b"RIFF\x24\x00\x00\x00WEBPVP8 ORIG_WEBP_BYTES"
SAMPLE_WEBP_CLEAN = b"RIFF\x24\x00\x00\x00WEBPVP8 CLEAN_WEBP_BYTES"


class _FakeResponse:
    def __init__(self, status_code=200, content=b"", json_data=None, headers=None, text=""):
        self.status_code = status_code
        self.content = content
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._json_data is None:
            raise ValueError("Not JSON")
        return self._json_data


class _FakeSession:
    def __init__(self, get_fn=None, post_fn=None):
        self._get_fn = get_fn
        self._post_fn = post_fn
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        return self._get_fn(url, **kwargs)

    def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self._post_fn(url, **kwargs)


class _FakeDriveUploaders:
    """In-memory Google Drive + Instagram uploader double for end-to-end tests."""

    def __init__(self, files_map, bytes_map, folder_id="folder-1"):
        self.drive_ready = True
        self.youtube_ready = False
        self.instagram_ready = True
        self.folder_id = folder_id
        self.files_map = dict(files_map)  # id -> metadata dict
        self.bytes_map = dict(bytes_map)  # id -> raw bytes
        self.update_calls = []
        self.delete_calls = []
        self.ig_calls = []

    def list_drive_files(self, folder_id):
        return list(self.files_map.values())

    def download_from_drive(self, file_id, dest: Path):
        Path(dest).write_bytes(self.bytes_map[file_id])
        return Path(dest)

    def download_from_drive_bytes(self, file_id):
        return self.bytes_map[file_id]

    def update_drive_file_bytes(self, file_id, data: bytes, mime_type="image/png", allowed_folder_id=None):
        if allowed_folder_id and allowed_folder_id != self.folder_id:
            raise PermissionError("Folder mismatch")
        self.bytes_map[file_id] = data
        meta = self.files_map[file_id]
        meta["mimeType"] = mime_type
        meta["modifiedTime"] = meta.get("modifiedTime", "2026-12-14T00:00:00Z") + "_v2"
        self.update_calls.append({"file_id": file_id, "mime_type": mime_type, "size": len(data), "in_memory": True})
        return dict(meta)

    def update_drive_file(self, file_id, file_path: Path, mime_type="image/png", allowed_folder_id=None):
        if allowed_folder_id and allowed_folder_id != self.folder_id:
            raise PermissionError("Folder mismatch")
        new_bytes = Path(file_path).read_bytes()
        self.bytes_map[file_id] = new_bytes
        meta = self.files_map[file_id]
        meta["mimeType"] = mime_type
        meta["modifiedTime"] = meta.get("modifiedTime", "2026-12-14T00:00:00Z") + "_v2"
        self.update_calls.append({"file_id": file_id, "mime_type": mime_type, "size": len(new_bytes)})
        return dict(meta)

    def delete_drive_file(self, file_id, allowed_folder_id=None):
        self.delete_calls.append(file_id)
        return "deleted"

    def upload_instagram_reels(self, video_url, caption, cover_url=""):
        self.ig_calls.append({"video_url": video_url, "caption": caption, "cover_url": cover_url})
        return "ig_reel_123"


class TestGemWatermarkIntegration(unittest.TestCase):
    def setUp(self):
        self.user = app_mod.db.get_user_by_id(int(app_mod.default_admin["id"]))
        self.uid = int(self.user["id"])
        self.api_secret = self.user["api_secret"]
        self.client = app_mod.app.test_client()
        # Reset gem settings & processed history for clean isolation
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=False,
            api_url="",
            clear_api_key=True,
        )
        with app_mod.gem_store._conn() as conn:
            conn.execute("DELETE FROM gem_processed_files WHERE user_id = ?", (self.uid,))
        os.environ.pop("GEMINI_WATERMARK_API_URL", None)
        os.environ.pop("GEMINI_WATERMARK_API_KEY", None)
        os.environ.pop("GEMINI_WATERMARK_ENABLED", None)

    def _auth_headers(self):
        return {"X-API-Secret": self.api_secret}

    def test_01_config_loading_encryption_and_secret_masking(self):
        # Missing credentials initially
        resp = self.client.get("/api/gem/config", headers=self._auth_headers())
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["enabled"])
        self.assertFalse(data["has_api_key"])
        self.assertEqual(data["api_key_masked"], "")
        self.assertNotIn("api_key", data)

        # Env fallback works when DB settings are blank
        os.environ["GEMINI_WATERMARK_API_URL"] = "https://env-gem.example.com/"
        os.environ["GEMINI_WATERMARK_API_KEY"] = "gwr_live_envSecretKey9876"
        resp_env = self.client.get("/api/gem/config", headers=self._auth_headers())
        d_env = resp_env.get_json()
        self.assertEqual(d_env["api_url"], "https://env-gem.example.com")
        self.assertTrue(d_env["has_api_key"])
        self.assertEqual(d_env["key_source"], "env")
        self.assertNotIn("gwr_live_envSecretKey9876", resp_env.get_data(as_text=True))

        # Saving per-user config encrypts key at rest and never exposes raw key
        raw_secret = "gwr_live_SuperSecretUserKey1234"
        save_resp = self.client.post(
            "/api/gem/config",
            headers=self._auth_headers(),
            json={
                "enabled": True,
                "api_url": "https://gemini-watermark-remover-api.onrender.com/",
                "api_key": raw_secret,
            },
        )
        self.assertEqual(save_resp.status_code, 200)
        body_text = save_resp.get_data(as_text=True)
        self.assertNotIn(raw_secret, body_text)
        cfg_out = save_resp.get_json()["config"]
        self.assertTrue(cfg_out["enabled"])
        self.assertEqual(cfg_out["api_url"], "https://gemini-watermark-remover-api.onrender.com")
        self.assertEqual(cfg_out["key_source"], "settings")
        self.assertEqual(cfg_out["api_key_masked"], mask_api_key(raw_secret))

        # Stored value in SQLite user_settings must be encrypted (v1:...), not plaintext
        stored_enc = app_mod.db.get_setting(self.uid, "gem_watermark_api_key_enc", "")
        self.assertTrue(stored_enc.startswith("v1:"))
        self.assertNotIn(raw_secret, stored_enc)

        # Blank api_key on subsequent save preserves existing key
        save_resp2 = self.client.post(
            "/api/gem/config",
            headers=self._auth_headers(),
            json={"enabled": True, "api_url": "https://gemini-watermark-remover-api.onrender.com", "api_key": ""},
        )
        self.assertEqual(save_resp2.status_code, 200)
        self.assertEqual(app_mod.gem_store.get_effective_config(self.uid)["api_key"], raw_secret)

    def test_02_api_connection_test_success_and_missing_creds(self):
        # Missing credentials returns 400
        r_missing = self.client.post("/api/gem/test", headers=self._auth_headers(), json={})
        self.assertEqual(r_missing.status_code, 400)
        self.assertFalse(r_missing.get_json()["ok"])

        # Successful connection test sends Authorization: Bearer header
        fake_session = _FakeSession(
            get_fn=lambda url, **kw: _FakeResponse(
                status_code=200,
                json_data={
                    "status": "operational",
                    "version": "1.0.47",
                    "processing": {
                        "codec": "sharp",
                        "supportedFormats": ["image/png", "image/jpeg", "image/webp"],
                        "maxFileSizeMb": 15,
                    },
                    "authenticatedKey": {
                        "id": "key_123",
                        "name": "viralos-studio-prod",
                        "keyHint": "gwr_live_abcd...1234",
                        "limits": {"dailyLimit": 5000},
                        "usage": {"dailyRequests": 12},
                    },
                },
            )
        )
        with mock.patch("ViralOS.gem.routes.GemWatermarkClient", side_effect=lambda u, k, **kw: GemWatermarkClient(u, k, session=fake_session, **kw)):
            r_ok = self.client.post(
                "/api/gem/test",
                headers=self._auth_headers(),
                json={
                    "api_url": "https://gemini-watermark-remover-api.onrender.com",
                    "api_key": "gwr_live_valid_token_1234",
                },
            )
        self.assertEqual(r_ok.status_code, 200)
        payload = r_ok.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["daily_remaining"], 4988)
        self.assertEqual(fake_session.calls[0][0], "GET")
        self.assertTrue(fake_session.calls[0][1].endswith("/api/v1/status"))
        self.assertEqual(
            fake_session.calls[0][2]["headers"]["Authorization"],
            "Bearer gwr_live_valid_token_1234",
        )

    def test_03_valid_image_processing_backup_inplace_replace_and_duplicate_skip(self):
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_valid_key_9999",
        )
        fake_session = _FakeSession(
            post_fn=lambda url, **kw: _FakeResponse(
                status_code=200,
                content=SAMPLE_PNG_CLEAN,
                headers={
                    "Content-Type": "image/png",
                    "X-GWR-Watermark-Detected": "true",
                    "X-GWR-Watermark-Removed": "true",
                    "X-GWR-Processing-Ms": "42",
                    "X-Request-Id": "req-abc-1",
                },
            )
        )
        processor = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=fake_session, **kw),
        )
        cover_meta = {
            "id": "drive-cover-id-001",
            "name": "clip_alpha.png",
            "mimeType": "image/png",
            "modifiedTime": "2026-12-14T04:00:00Z",
            "size": str(len(SAMPLE_PNG_ORIG)),
        }
        up = _FakeDriveUploaders(
            files_map={"drive-cover-id-001": dict(cover_meta)},
            bytes_map={"drive-cover-id-001": SAMPLE_PNG_ORIG},
            folder_id="folder-1",
        )

        # First pass: downloads, backs up original, cleans via API, updates in-place preserving file ID
        res1 = processor.process_drive_cover_if_needed(self.uid, up, cover_meta, "folder-1")
        self.assertEqual(res1["status"], "replaced")
        self.assertEqual(res1["drive_file_id"], "drive-cover-id-001")
        self.assertEqual(len(up.update_calls), 1)
        self.assertEqual(up.update_calls[0]["file_id"], "drive-cover-id-001")
        self.assertEqual(up.bytes_map["drive-cover-id-001"], SAMPLE_PNG_CLEAN)
        self.assertEqual(len(up.delete_calls), 0)

        # Verify zero-disk behavior: processed in-memory and NO local backup/temp files saved on disk
        self.assertTrue(up.update_calls[0].get("in_memory"))
        self.assertFalse((app_mod.DATA_DIR / "gem_backups").exists())
        self.assertFalse((app_mod.DATA_DIR / "gem_tmp").exists())

        # Second pass with updated modifiedTime from Drive: MUST skip duplicate processing
        updated_meta = up.files_map["drive-cover-id-001"]
        res2 = processor.process_drive_cover_if_needed(self.uid, up, updated_meta, "folder-1")
        self.assertEqual(res2["status"], "already_processed")
        self.assertEqual(len(fake_session.calls), 1)

    def test_04_webp_and_jpeg_formats_and_no_watermark_unchanged(self):
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_valid_key_9999",
        )
        # WebP where watermark was NOT detected -> Drive file must remain untouched
        fake_session = _FakeSession(
            post_fn=lambda url, **kw: _FakeResponse(
                status_code=200,
                content=SAMPLE_WEBP_ORIG,
                headers={
                    "Content-Type": "image/webp",
                    "X-GWR-Watermark-Detected": "false",
                    "X-GWR-Watermark-Removed": "false",
                    "X-GWR-Skip-Reason": "no_watermark_detected",
                },
            )
        )
        processor = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=fake_session, **kw),
        )
        webp_meta = {
            "id": "drive-webp-002",
            "name": "clip_beta.webp",
            "mimeType": "image/webp",
            "modifiedTime": "2026-12-14T04:05:00Z",
        }
        up = _FakeDriveUploaders(
            files_map={"drive-webp-002": dict(webp_meta)},
            bytes_map={"drive-webp-002": SAMPLE_WEBP_ORIG},
            folder_id="folder-1",
        )
        res = processor.process_drive_cover_if_needed(self.uid, up, webp_meta, "folder-1")
        self.assertEqual(res["status"], "unchanged")
        self.assertEqual(len(up.update_calls), 0)
        self.assertEqual(up.bytes_map["drive-webp-002"], SAMPLE_WEBP_ORIG)

        # JPEG format detection helper check
        self.assertEqual(detect_image_format(SAMPLE_JPG_ORIG), ("image/jpeg", ".jpg"))
        self.assertEqual(detect_image_format(SAMPLE_WEBP_ORIG), ("image/webp", ".webp"))
        self.assertIsNone(detect_image_format(b"not-an-image"))

    def test_05_invalid_unsupported_and_corrupted_images(self):
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_valid_key_9999",
        )
        processor = GemCoverProcessor(app_mod.db, app_mod.gem_store, app_mod.DATA_DIR)
        up = _FakeDriveUploaders(
            files_map={
                "drive-gif": {"id": "drive-gif", "name": "anim.gif"},
                "drive-bad": {"id": "drive-bad", "name": "broken.png"},
                "drive-big": {"id": "drive-big", "name": "huge.jpg", "size": str(20 * 1024 * 1024)},
            },
            bytes_map={
                "drive-gif": b"GIF89a1234567890",
                "drive-bad": b"NOT_A_VALID_PNG_HEADER",
                "drive-big": SAMPLE_JPG_ORIG,
            },
            folder_id="folder-1",
        )
        self.assertEqual(processor.process_drive_cover_if_needed(self.uid, up, up.files_map["drive-gif"], "folder-1")["status"], "skipped")
        self.assertEqual(processor.process_drive_cover_if_needed(self.uid, up, up.files_map["drive-bad"], "folder-1")["status"], "skipped")
        self.assertEqual(processor.process_drive_cover_if_needed(self.uid, up, up.files_map["drive-big"], "folder-1")["status"], "skipped")
        self.assertEqual(len(up.update_calls), 0)

    def test_06_timeout_and_server_failure_do_not_corrupt_drive_or_leak_secret(self):
        secret_key = "gwr_live_MustNeverLeakInLogs7777"
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key=secret_key,
        )

        # 1) Timeout
        def _raise_timeout(url, **kw):
            raise requests.Timeout(f"timeout with {secret_key}")

        proc_timeout = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=_FakeSession(post_fn=_raise_timeout), **kw),
        )
        meta = {"id": "drive-timeout-1", "name": "clip_t.jpg", "modifiedTime": "2026-12-14T04:10:00Z"}
        up = _FakeDriveUploaders(
            files_map={"drive-timeout-1": dict(meta)},
            bytes_map={"drive-timeout-1": SAMPLE_JPG_ORIG},
            folder_id="folder-1",
        )
        res_t = proc_timeout.process_drive_cover_if_needed(self.uid, up, meta, "folder-1")
        self.assertEqual(res_t["status"], "failed")
        self.assertNotIn(secret_key, res_t["detail"])
        self.assertEqual(up.bytes_map["drive-timeout-1"], SAMPLE_JPG_ORIG)
        self.assertEqual(len(up.update_calls), 0)

        # 2) Server 503 error
        proc_503 = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(
                u,
                k,
                session=_FakeSession(
                    post_fn=lambda url, **kw: _FakeResponse(
                        status_code=503,
                        json_data={"error": {"code": "SERVICE_UNAVAILABLE", "message": "Upstream busy", "requestId": "req-503"}},
                    )
                ),
                **kw,
            ),
        )
        res_503 = proc_503.process_drive_cover_if_needed(self.uid, up, meta, "folder-1")
        self.assertEqual(res_503["status"], "failed")
        self.assertIn("Upstream busy", res_503["detail"])
        self.assertEqual(up.bytes_map["drive-timeout-1"], SAMPLE_JPG_ORIG)

        # 3) Corrupted/empty 200 response from API must NOT overwrite Drive
        proc_bad_body = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(
                u,
                k,
                session=_FakeSession(post_fn=lambda url, **kw: _FakeResponse(status_code=200, content=b"<html>error</html>")),
                **kw,
            ),
        )
        res_bad = proc_bad_body.process_drive_cover_if_needed(self.uid, up, meta, "folder-1")
        self.assertEqual(res_bad["status"], "failed")
        self.assertEqual(up.bytes_map["drive-timeout-1"], SAMPLE_JPG_ORIG)
        self.assertEqual(len(up.update_calls), 0)

    def test_07_drive_scan_and_instagram_reels_cover_attachment_workflow(self):
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_workflow_key_5555",
        )
        app_mod.db.set_setting(self.uid, "drive_folder_id", "folder-reels")
        app_mod.db.set_setting(self.uid, "require_approval_before_post", "true")
        app_mod.db.set_setting(self.uid, "auto_instagram", "true")
        app_mod.db.set_setting(self.uid, "auto_youtube", "false")
        app_mod.db.set_setting(self.uid, "attach_drive_cover", "true")
        app_mod.db.set_setting(self.uid, "auto_delete_drive_after_upload", "false")

        import uuid as _uuid
        tok = _uuid.uuid4().hex[:8]
        mp4_id = f"mp4-reels-{tok}"
        cover_id = f"cover-reels-{tok}"
        up = _FakeDriveUploaders(
            files_map={
                mp4_id: {"id": mp4_id, "name": "pmgc_final.mp4", "mimeType": "video/mp4"},
                cover_id: {
                    "id": cover_id,
                    "name": "pmgc_final.jpg",
                    "mimeType": "image/jpeg",
                    "modifiedTime": "2026-12-14T04:15:00Z",
                },
            },
            bytes_map={
                mp4_id: b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO_DATA",
                cover_id: SAMPLE_JPG_ORIG,
            },
            folder_id="folder-reels",
        )

        fake_session = _FakeSession(
            post_fn=lambda url, **kw: _FakeResponse(
                status_code=200,
                content=SAMPLE_JPG_CLEAN,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-GWR-Watermark-Detected": "true",
                    "X-GWR-Watermark-Removed": "true",
                    "X-GWR-Processing-Ms": "31",
                },
            )
        )
        custom_proc = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=fake_session, **kw),
        )

        with mock.patch.object(app_mod, "get_user_uploaders", return_value=up), \
             mock.patch.object(app_mod, "gem_processor", custom_proc), \
             mock.patch.object(app_mod, "get_global_mailsetu") as mock_mail:
            mock_mail.return_value.send_approval_request.return_value = True
            queued_ids = app_mod.scan_drive_folder_for_user(self.uid)

        self.assertEqual(len(queued_ids), 1)
        job = app_mod.db.get_job(queued_ids[0])
        # Drive cover was cleaned in-place and its original file ID is preserved on the job
        self.assertEqual(job["cover_ref"], cover_id)
        self.assertEqual(up.bytes_map[cover_id], SAMPLE_JPG_CLEAN)

        # Now execute the job and verify Instagram Reels receives the cleaned cover URL
        with mock.patch.object(app_mod, "get_user_uploaders", return_value=up), \
             mock.patch.object(app_mod, "get_user_mailsetu") as mock_umail:
            mock_umail.return_value.send_upload_report.return_value = True
            app_mod.execute_job(queued_ids[0])

        self.assertEqual(len(up.ig_calls), 1)
        self.assertTrue(up.ig_calls[0]["cover_url"].endswith(".jpg"))
        self.assertIn("/media/", up.ig_calls[0]["cover_url"])

    def test_08_uploaders_update_drive_file_preserves_id_and_enforces_folder(self):
        from ViralOS.server.services.uploaders import CloudUploaders

        recorded = {}

        class _FakeExec:
            def __init__(self, payload):
                self._payload = payload

            def execute(self):
                return self._payload

        class _FakeFilesResource:
            def get(self, **kwargs):
                recorded["get"] = kwargs
                return _FakeExec({
                    "id": kwargs["fileId"],
                    "name": "cover.png",
                    "parents": ["allowed-folder-99"],
                    "mimeType": "image/png",
                    "trashed": False,
                })

            def update(self, **kwargs):
                recorded["update"] = kwargs
                return _FakeExec({
                    "id": kwargs["fileId"],
                    "name": "cover.png",
                    "mimeType": "image/png",
                    "modifiedTime": "2026-12-14T05:00:00Z",
                })

        class _FakeDriveService:
            def files(self):
                return _FakeFilesResource()

        tmp_img = app_mod.DATA_DIR / "test_inplace_cover.png"
        tmp_img.write_bytes(SAMPLE_PNG_CLEAN)
        try:
            up = CloudUploaders()
            with mock.patch("ViralOS.server.services.uploaders.MediaFileUpload", side_effect=lambda *a, **kw: ("MediaFileUpload", a, kw)):
                res = up.update_drive_file(
                file_id="orig-drive-id-777",
                file_path=tmp_img,
                mime_type="image/png",
                allowed_folder_id="allowed-folder-99",
                    drive_service=_FakeDriveService(),
                )
                self.assertEqual(res["id"], "orig-drive-id-777")
                self.assertEqual(recorded["update"]["fileId"], "orig-drive-id-777")

                with self.assertRaises(PermissionError):
                    up.update_drive_file(
                        file_id="orig-drive-id-777",
                        file_path=tmp_img,
                        mime_type="image/png",
                        allowed_folder_id="wrong-folder-00",
                        drive_service=_FakeDriveService(),
                    )
        finally:
            tmp_img.unlink(missing_ok=True)

    def test_09_storage_cleaner_and_update_drive_file_bytes(self):
        import time as _time
        from ViralOS.gem import StorageCleaner
        from ViralOS.server.services.uploaders import CloudUploaders

        # 1) Test StorageCleaner purges gem_backups, gem_tmp, stale media, and excess thumbs
        with tempfile.TemporaryDirectory() as td:
            droot = Path(td)
            (droot / "gem_backups" / "1").mkdir(parents=True)
            (droot / "gem_backups" / "1" / "old.png").write_bytes(SAMPLE_PNG_ORIG)
            (droot / "gem_tmp").mkdir(parents=True)
            (droot / "gem_tmp" / "leftover.tmp").write_bytes(b"abc")
            (droot / "media").mkdir(parents=True)
            stale_mp4 = droot / "media" / "stale.mp4"
            stale_mp4.write_bytes(b"old-video")
            old_ts = _time.time() - 7200
            os.utime(stale_mp4, (old_ts, old_ts))
            fresh_mp4 = droot / "media" / "fresh.mp4"
            fresh_mp4.write_bytes(b"new-video")

            (droot / "thumbs").mkdir(parents=True)
            for i in range(5):
                tf = droot / "thumbs" / f"t{i}.jpg"
                tf.write_bytes(SAMPLE_JPG_ORIG)
                os.utime(tf, (_time.time() - (100 - i), _time.time() - (100 - i)))

            cleaner = StorageCleaner(droot, droot / "nonexistent.db")
            stats = cleaner.run_maintenance(max_media_age_sec=3600, max_thumbs=2)
            self.assertEqual(stats["ephemeral_removed"], 2)
            self.assertEqual(stats["deleted_media"], 1)
            self.assertEqual(stats["deleted_thumbs"], 3)
            self.assertFalse((droot / "gem_backups").exists())
            self.assertFalse((droot / "gem_tmp").exists())
            self.assertFalse(stale_mp4.exists())
            self.assertTrue(fresh_mp4.exists())
            self.assertEqual(len(list((droot / "thumbs").iterdir())), 2)

        # 2) Test CloudUploaders.update_drive_file_bytes preserves Drive file ID in-memory
        recorded = {}

        class _FakeExec:
            def __init__(self, payload):
                self._payload = payload

            def execute(self):
                return self._payload

        class _FakeFilesResource:
            def get(self, **kwargs):
                return _FakeExec({
                    "id": kwargs["fileId"],
                    "name": "cover.png",
                    "parents": ["folder-mem-1"],
                    "mimeType": "image/png",
                    "trashed": False,
                })

            def update(self, **kwargs):
                recorded["update"] = kwargs
                return _FakeExec({
                    "id": kwargs["fileId"],
                    "name": "cover.png",
                    "mimeType": "image/png",
                    "modifiedTime": "2026-12-14T06:00:00Z",
                })

        class _FakeDriveService:
            def files(self):
                return _FakeFilesResource()

        up = CloudUploaders()
        with mock.patch("ViralOS.server.services.uploaders.MediaIoBaseUpload", side_effect=lambda *a, **kw: ("MediaIoBaseUpload", a, kw)):
            res = up.update_drive_file_bytes(
                file_id="mem-drive-id-888",
                data=SAMPLE_PNG_CLEAN,
                mime_type="image/png",
                allowed_folder_id="folder-mem-1",
                drive_service=_FakeDriveService(),
            )
            self.assertEqual(res["id"], "mem-drive-id-888")
            self.assertEqual(recorded["update"]["fileId"], "mem-drive-id-888")

    def test_10_full_page_error_handlers_html_and_json(self):
        # Browser HTML request to missing route renders full-page no-card error.html
        r_html = self.client.get("/nonexistent-studio-route", headers={"Accept": "text/html"})
        self.assertEqual(r_html.status_code, 404)
        html = r_html.get_data(as_text=True)
        self.assertIn("Page Not Found", html)
        self.assertIn("ViralOS Studio", html)
        self.assertIn("HTTP 404", html)
        self.assertNotIn("v-panel", html)

        # API request to missing route still returns JSON
        r_api = self.client.get("/api/nonexistent-endpoint")
        self.assertEqual(r_api.status_code, 404)
        data = r_api.get_json()
        self.assertEqual(data["status"], 404)
        self.assertEqual(data["error"], "Page Not Found")


    def test_11_drive_folder_images_processed_one_by_one_per_login_id(self):
        """All images in a particular login ID's Drive folder are cleaned strictly one by one and isolated per user."""
        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_batch_key_7777",
        )
        app_mod.db.set_setting(self.uid, "drive_folder_id", "folder-user-a")

        # Create a second user (different login ID) with their own Drive folder
        u2_email = f"other_{os.urandom(4).hex()}@example.com"
        u2 = app_mod.db.create_user(u2_email, "Other User", "StrongPass123!", role="user", is_verified=True)
        uid2 = int(u2["id"] if isinstance(u2, dict) else u2)
        app_mod.db.set_setting(uid2, "drive_folder_id", "folder-user-b")

        up_a = _FakeDriveUploaders(
            files_map={
                "img-3": {"id": "img-3", "name": "c_thumb.webp", "mimeType": "image/webp", "modifiedTime": "2026-12-20T01:00:00Z"},
                "img-1": {"id": "img-1", "name": "a_cover.jpg", "mimeType": "image/jpeg", "modifiedTime": "2026-12-20T01:00:00Z"},
                "img-2": {"id": "img-2", "name": "b_banner.png", "mimeType": "image/png", "modifiedTime": "2026-12-20T01:00:00Z"},
                "vid-1": {"id": "vid-1", "name": "clip.mp4", "mimeType": "video/mp4", "modifiedTime": "2026-12-20T01:00:00Z"},
                "meta-1": {"id": "meta-1", "name": "clip.json", "mimeType": "application/json", "modifiedTime": "2026-12-20T01:00:00Z"},
            },
            bytes_map={
                "img-1": SAMPLE_JPG_ORIG,
                "img-2": SAMPLE_PNG_ORIG,
                "img-3": SAMPLE_WEBP_ORIG,
                "vid-1": b"\x00\x00\x00\x18ftypmp42FAKE",
                "meta-1": b"{}",
            },
            folder_id="folder-user-a",
        )
        up_b = _FakeDriveUploaders(
            files_map={
                "b-img-1": {"id": "b-img-1", "name": "user_b_only.jpg", "mimeType": "image/jpeg", "modifiedTime": "2026-12-20T01:00:00Z"},
            },
            bytes_map={"b-img-1": SAMPLE_JPG_ORIG},
            folder_id="folder-user-b",
        )

        call_order = []
        active_calls = {"count": 0, "max_concurrent": 0}

        def fake_post(url, **kwargs):
            active_calls["count"] += 1
            active_calls["max_concurrent"] = max(active_calls["max_concurrent"], active_calls["count"])
            try:
                fname = kwargs["files"]["image"][0]
                call_order.append(fname)
                if fname.endswith(".png"):
                    content, ctype = SAMPLE_PNG_CLEAN, "image/png"
                elif fname.endswith(".webp"):
                    content, ctype = SAMPLE_WEBP_CLEAN, "image/webp"
                else:
                    content, ctype = SAMPLE_JPG_CLEAN, "image/jpeg"
                return _FakeResponse(
                    status_code=200,
                    content=content,
                    headers={
                        "Content-Type": ctype,
                        "X-GWR-Watermark-Detected": "true",
                        "X-GWR-Watermark-Removed": "true",
                        "X-GWR-Processing-Ms": "18",
                    },
                )
            finally:
                active_calls["count"] -= 1

        fake_session = _FakeSession(post_fn=fake_post)
        custom_proc = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=fake_session, **kw),
        )

        def _up_for_uid(target_uid):
            return up_a if int(target_uid) == self.uid else up_b

        with mock.patch.object(app_mod, "get_user_uploaders", side_effect=_up_for_uid),              mock.patch.object(app_mod, "gem_processor", custom_proc):
            resp = self.client.post("/api/gem/process-drive-folder", headers=self._auth_headers(), json={})
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["user_id"], self.uid)
            self.assertEqual(data["folder_id"], "folder-user-a")
            self.assertEqual(data["total_images"], 3)
            self.assertEqual(data["replaced"], 3)
            self.assertEqual(data["failed"], 0)
            # Strictly sequential (one by one) in deterministic order
            self.assertEqual(call_order, ["a_cover.jpg", "b_banner.png", "c_thumb.webp"])
            self.assertEqual(active_calls["max_concurrent"], 1)
            self.assertEqual(up_a.bytes_map["img-1"], SAMPLE_JPG_CLEAN)
            self.assertEqual(up_a.bytes_map["img-2"], SAMPLE_PNG_CLEAN)
            self.assertEqual(up_a.bytes_map["img-3"], SAMPLE_WEBP_CLEAN)
            # Other login ID's folder was NOT touched
            self.assertEqual(up_b.bytes_map["b-img-1"], SAMPLE_JPG_ORIG)
            self.assertEqual(len(up_b.update_calls), 0)

            # Status endpoint reports all 3 images handled for this login ID
            st_resp = self.client.get("/api/gem/drive-images", headers=self._auth_headers())
            self.assertEqual(st_resp.status_code, 200)
            st_data = st_resp.get_json()
            self.assertEqual(st_data["total_images"], 3)
            self.assertTrue(all(im["already_handled"] and im["watermark_removed"] for im in st_data["images"]))

            # Second run skips all 3 as already_processed (0 new API calls)
            resp2 = self.client.post("/api/gem/process-drive-folder", headers=self._auth_headers(), json={})
            self.assertEqual(resp2.status_code, 200)
            d2 = resp2.get_json()
            self.assertEqual(d2["already_processed"], 3)
            self.assertEqual(d2["replaced"], 0)
            self.assertEqual(len(call_order), 3)

    def test_12_pre_upload_check_verifies_auto_cleans_and_blocks_on_failure(self):
        """Before video upload, ViralOS checks Gemini watermark status, auto-cleans if needed, or blocks on failure."""
        import uuid as _uuid

        app_mod.gem_store.save_user_config(
            self.uid,
            enabled=True,
            api_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_preupload_key_8888",
        )
        app_mod.db.set_setting(self.uid, "drive_folder_id", "folder-preupload")
        app_mod.db.set_setting(self.uid, "attach_drive_cover", "true")
        app_mod.db.set_setting(self.uid, "auto_delete_drive_after_upload", "false")

        # --- Case A: Cover NOT yet cleaned -> pre-upload gate cleans it BEFORE Instagram upload ---
        tok_a = _uuid.uuid4().hex[:8]
        mp4_a, cov_a, job_a = f"mp4-pre-{tok_a}", f"cov-pre-{tok_a}", f"jobpre{tok_a}"
        up_a = _FakeDriveUploaders(
            files_map={
                mp4_a: {"id": mp4_a, "name": "clip_a.mp4", "mimeType": "video/mp4"},
                cov_a: {"id": cov_a, "name": "clip_a.jpg", "mimeType": "image/jpeg", "modifiedTime": "2026-12-20T02:00:00Z"},
            },
            bytes_map={
                mp4_a: b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO_A",
                cov_a: SAMPLE_JPG_ORIG,
            },
            folder_id="folder-preupload",
        )
        events_order = []
        orig_ig_upload = up_a.upload_instagram_reels

        def tracked_ig_upload(video_url, caption, cover_url=""):
            events_order.append(("ig_upload", up_a.bytes_map[cov_a] == SAMPLE_JPG_CLEAN))
            return orig_ig_upload(video_url, caption, cover_url=cover_url)

        up_a.upload_instagram_reels = tracked_ig_upload

        def ok_post(url, **kw):
            events_order.append(("wm_remove", True))
            return _FakeResponse(
                status_code=200,
                content=SAMPLE_JPG_CLEAN,
                headers={
                    "Content-Type": "image/jpeg",
                    "X-GWR-Watermark-Detected": "true",
                    "X-GWR-Watermark-Removed": "true",
                    "X-GWR-Processing-Ms": "22",
                },
            )

        proc_ok = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(u, k, session=_FakeSession(post_fn=ok_post), **kw),
        )
        app_mod.db.create_job({
            "job_id": job_a,
            "user_id": self.uid,
            "source_key": f"drive:{mp4_a}",
            "title": "Clip A Precheck",
            "platforms": ["instagram"],
            "source_type": "drive",
            "source_ref": mp4_a,
            "cover_ref": cov_a,
            "status": "queued",
            "max_retries": 0,
        })
        with mock.patch.object(app_mod, "get_user_uploaders", return_value=up_a),              mock.patch.object(app_mod, "gem_processor", proc_ok),              mock.patch.object(app_mod, "get_user_mailsetu") as mock_umail:
            mock_umail.return_value.notify_upload_success.return_value = True
            app_mod.execute_job(job_a)

        # Watermark removal MUST happen BEFORE ig_upload, and cover bytes MUST already be clean
        self.assertEqual(events_order, [("wm_remove", True), ("ig_upload", True)])
        self.assertEqual(app_mod.db.get_job(job_a)["status"], "done")

        # --- Case B: Already cleaned -> pre-upload check verifies with 0 extra API calls ---
        tok_b = _uuid.uuid4().hex[:8]
        job_b = f"jobpre{tok_b}"
        events_order.clear()
        app_mod.db.create_job({
            "job_id": job_b,
            "user_id": self.uid,
            "source_key": f"drive:{mp4_a}:second:{tok_b}",
            "title": "Clip A Already Clean",
            "platforms": ["instagram"],
            "source_type": "drive",
            "source_ref": mp4_a,
            "cover_ref": cov_a,
            "status": "queued",
            "max_retries": 0,
        })
        with mock.patch.object(app_mod, "get_user_uploaders", return_value=up_a),              mock.patch.object(app_mod, "gem_processor", proc_ok),              mock.patch.object(app_mod, "get_user_mailsetu") as mock_umail:
            mock_umail.return_value.notify_upload_success.return_value = True
            app_mod.execute_job(job_b)

        # Only ig_upload happened; no duplicate wm_remove call!
        self.assertEqual(events_order, [("ig_upload", True)])
        self.assertEqual(app_mod.db.get_job(job_b)["status"], "done")

        # --- Case C: Watermark API fails -> video upload MUST be blocked ---
        tok_c = _uuid.uuid4().hex[:8]
        mp4_c, cov_c, job_c = f"mp4-fail-{tok_c}", f"cov-fail-{tok_c}", f"jobfail{tok_c}"
        up_c = _FakeDriveUploaders(
            files_map={
                mp4_c: {"id": mp4_c, "name": "clip_c.mp4", "mimeType": "video/mp4"},
                cov_c: {"id": cov_c, "name": "clip_c.jpg", "mimeType": "image/jpeg", "modifiedTime": "2026-12-20T03:00:00Z"},
            },
            bytes_map={
                mp4_c: b"\x00\x00\x00\x18ftypmp42FAKE_VIDEO_C",
                cov_c: SAMPLE_JPG_ORIG,
            },
            folder_id="folder-preupload",
        )
        proc_fail = GemCoverProcessor(
            app_mod.db,
            app_mod.gem_store,
            app_mod.DATA_DIR,
            client_factory=lambda u, k, **kw: GemWatermarkClient(
                u,
                k,
                session=_FakeSession(post_fn=lambda url, **kw: _FakeResponse(status_code=503, json_data={"error": "API unavailable"})),
                **kw,
            ),
        )
        app_mod.db.create_job({
            "job_id": job_c,
            "user_id": self.uid,
            "source_key": f"drive:{mp4_c}",
            "title": "Clip C Blocked",
            "platforms": ["instagram"],
            "source_type": "drive",
            "source_ref": mp4_c,
            "cover_ref": cov_c,
            "status": "queued",
            "max_retries": 0,
        })
        with mock.patch.object(app_mod, "get_user_uploaders", return_value=up_c),              mock.patch.object(app_mod, "gem_processor", proc_fail),              mock.patch.object(app_mod, "get_user_mailsetu") as mock_umail:
            mock_umail.return_value.notify_upload_failure.return_value = True
            app_mod.execute_job(job_c)

        self.assertEqual(len(up_c.ig_calls), 0)
        failed_job = app_mod.db.get_job(job_c)
        self.assertIn(failed_job["status"], ("scheduled", "failed"))
        self.assertIn("Pre-upload Gemini watermark check failed", failed_job["error"])

if __name__ == "__main__":
    unittest.main()
