"""Unit & route tests for ViralOS Studio Gemini Watermark Remover integration."""
from __future__ import annotations

import io
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask

from ViralOS.server.services.watermark_client import (
    GeminiWatermarkClient,
    GeminiWatermarkClientError,
    WatermarkResult,
)
from ViralOS.server.watermark import create_watermark_blueprint


def _noop_decorator(fn):
    return fn


class TestWatermarkClient(unittest.TestCase):
    def test_unconfigured_raises_503(self):
        client = GeminiWatermarkClient(base_url="", api_key="")
        self.assertFalse(client.is_configured())
        with self.assertRaises(GeminiWatermarkClientError) as ctx:
            client.remove_watermark(b"fake-png", "test.png", "image/png")
        self.assertEqual(ctx.exception.status_code, 503)

    @patch("ViralOS.server.services.watermark_client.requests.post")
    def test_remove_watermark_success_parses_headers(self, mock_post):
        resp = MagicMock()
        resp.status_code = 200
        resp.content = b"\x89PNG\r\n\x1a\ncleaned"
        resp.headers = {
            "Content-Type": "image/png",
            "X-GWR-Watermark-Detected": "true",
            "X-GWR-Watermark-Removed": "true",
            "X-GWR-Processing-Ms": "312",
            "X-Request-Id": "req-123",
        }
        mock_post.return_value = resp

        client = GeminiWatermarkClient(
            base_url="https://gemini-watermark-remover-api.onrender.com",
            api_key="gwr_live_test_secret_key",
        )
        result = client.remove_watermark(b"input-bytes", "photo.png", "image/png")
        self.assertTrue(result.watermark_detected)
        self.assertTrue(result.watermark_removed)
        self.assertEqual(result.processing_ms, 312)
        self.assertEqual(result.image_bytes, b"\x89PNG\r\n\x1a\ncleaned")

        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer gwr_live_test_secret_key")


class TestWatermarkBlueprint(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.mock_client = MagicMock(spec=GeminiWatermarkClient)
        self.mock_client.is_configured.return_value = True
        self.mock_client.get_status.return_value = {"configured": True, "status": "operational"}
        self.app.register_blueprint(
            create_watermark_blueprint(_noop_decorator, _noop_decorator, client=self.mock_client)
        )
        self.client = self.app.test_client()

    def test_status_endpoint(self):
        res = self.client.get("/api/watermark/status")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["status"], "operational")

    def test_remove_endpoint_returns_binary_and_headers(self):
        self.mock_client.remove_watermark.return_value = WatermarkResult(
            image_bytes=b"\x89PNG\r\n\x1a\nclean",
            content_type="image/png",
            filename="sample.png",
            watermark_detected=True,
            watermark_removed=True,
            skip_reason=None,
            processing_ms=250,
            request_id="req-xyz",
        )
        res = self.client.post(
            "/api/watermark/remove",
            data={"image": (io.BytesIO(b"\x89PNG\r\n\x1a\norig"), "sample.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.mimetype, "image/png")
        self.assertEqual(res.headers.get("X-GWR-Watermark-Removed"), "true")
        self.assertEqual(res.data, b"\x89PNG\r\n\x1a\nclean")

    def test_remove_rejects_unsupported_extension(self):
        res = self.client.post(
            "/api/watermark/remove",
            data={"image": (io.BytesIO(b"hello"), "notes.txt")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 415)


if __name__ == "__main__":
    unittest.main()
