"""Server-side HTTP client for the external Gemini Watermark Remover REST API.

Matches the documented API contract in:
https://github.com/Spideyofficial777/gemini-watermark-remover-api
- GET  /api/v1/status  (Authorization: Bearer <API_KEY>)
- POST /api/v1/remove  (Authorization: Bearer <API_KEY>, multipart field `image`)
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

SUPPORTED_COVER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
SUPPORTED_MIME_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB (API maxFileSizeMb limit)


class GemWatermarkClientError(RuntimeError):
    """Safe, structured error raised by GemWatermarkClient (never leaks API keys)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "GEM_API_ERROR",
        status_code: Optional[int] = None,
        retryable: bool = False,
        request_id: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.request_id = request_id


def normalize_base_url(url: str) -> str:
    """Validate and normalize the external API base URL."""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GemWatermarkClientError(
            "API URL must be a valid http:// or https:// URL.",
            code="INVALID_API_URL",
        )
    return cleaned


def detect_image_format(data: bytes) -> Optional[Tuple[str, str]]:
    """Inspect magic bytes and return (mime_type, extension) for PNG/JPEG/WebP, else None."""
    if not data or len(data) < 12:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image/png", ".png")
    if data[:3] == b"\xff\xd8\xff":
        return ("image/jpeg", ".jpg")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    return None


def _parse_bool_header(value: Optional[str]) -> bool:
    return (value or "").strip().lower() in ("true", "1", "yes")


def _parse_int_header(value: Optional[str]) -> int:
    try:
        return int(str(value or "0").strip())
    except (TypeError, ValueError):
        return 0


def _sanitize_error_text(text: str, secret: str = "") -> str:
    cleaned = (text or "").strip()
    if secret and secret in cleaned:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned[:240]


class GemWatermarkClient:
    """Thread-safe server-side client for the Gemini Watermark Remover API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_sec: int = 60,
        connect_timeout_sec: int = 15,
        session: Optional[requests.Session] = None,
    ):
        self.base_url = normalize_base_url(base_url)
        self.api_key = (api_key or "").strip()
        self.timeout_sec = max(5, int(timeout_sec or 60))
        self.connect_timeout_sec = max(3, min(int(connect_timeout_sec or 15), self.timeout_sec))
        self._session = session or requests.Session()

    def _auth_headers(self) -> Dict[str, str]:
        if not self.base_url:
            raise GemWatermarkClientError(
                "Gemini Watermark Remover API URL is not configured.",
                code="MISSING_API_URL",
            )
        if not self.api_key:
            raise GemWatermarkClientError(
                "Gemini Watermark Remover API key is not configured.",
                code="MISSING_API_KEY",
            )
        return {"Authorization": f"Bearer {self.api_key}"}

    def _extract_api_error(self, resp: requests.Response) -> Tuple[str, str, str]:
        code = f"HTTP_{resp.status_code}"
        message = f"Watermark API returned HTTP {resp.status_code}."
        request_id = (resp.headers.get("X-Request-Id") or "").strip()
        try:
            payload = resp.json()
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                code = str(err.get("code") or code)
                message = str(err.get("message") or message)
                request_id = str(err.get("requestId") or request_id)
            elif isinstance(payload, dict) and payload.get("message"):
                message = str(payload["message"])
        except Exception:
            if resp.text:
                message = f"Watermark API returned HTTP {resp.status_code}: {resp.text[:160]}"
        return code, _sanitize_error_text(message, self.api_key), request_id

    def test_connection(self) -> Dict[str, Any]:
        """Verify API reachability and Bearer key authentication via GET /api/v1/status."""
        headers = self._auth_headers()
        url = f"{self.base_url}/api/v1/status"
        try:
            resp = self._session.get(
                url,
                headers=headers,
                timeout=(self.connect_timeout_sec, min(self.timeout_sec, 25)),
            )
        except requests.Timeout as exc:
            raise GemWatermarkClientError(
                "Connection to Gemini Watermark Remover API timed out.",
                code="TIMEOUT",
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise GemWatermarkClientError(
                f"Unable to reach Gemini Watermark Remover API: {_sanitize_error_text(str(exc), self.api_key)}",
                code="CONNECTION_ERROR",
                retryable=True,
            ) from exc

        if resp.status_code != 200:
            code, msg, req_id = self._extract_api_error(resp)
            raise GemWatermarkClientError(
                msg,
                code=code,
                status_code=resp.status_code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
                request_id=req_id,
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise GemWatermarkClientError(
                "Watermark API returned a non-JSON status response.",
                code="INVALID_RESPONSE",
                status_code=resp.status_code,
            ) from exc

        auth_key = data.get("authenticatedKey") if isinstance(data, dict) else None
        if not isinstance(auth_key, dict) or not auth_key.get("id"):
            raise GemWatermarkClientError(
                "API reachable, but the provided API key was not authenticated.",
                code="AUTH_FAILED",
                status_code=401,
            )

        processing = data.get("processing") or {}
        usage = auth_key.get("usage") or {}
        limits = auth_key.get("limits") or {}
        daily_limit = limits.get("dailyLimit")
        daily_used = usage.get("dailyRequests", 0)
        daily_remaining = (
            max(0, int(daily_limit) - int(daily_used))
            if isinstance(daily_limit, int) and isinstance(daily_used, int)
            else None
        )

        return {
            "ok": True,
            "status": str(data.get("status") or "operational"),
            "version": str(data.get("version") or ""),
            "codec": str(processing.get("codec") or ""),
            "supported_formats": processing.get("supportedFormats") or list(SUPPORTED_MIME_TYPES.keys()),
            "max_file_size_mb": processing.get("maxFileSizeMb", 15),
            "key_name": str(auth_key.get("name") or ""),
            "key_hint": str(auth_key.get("keyHint") or ""),
            "daily_remaining": daily_remaining,
            "message": f"Connected ({data.get('status', 'operational')}) as {auth_key.get('name', 'API key')}",
        }

    def remove_watermark(self, file_path: Path, filename: str = "") -> Dict[str, Any]:
        """Send a validated local image to POST /api/v1/remove and validate the returned image."""
        src = Path(file_path)
        if not src.exists() or not src.is_file():
            raise GemWatermarkClientError("Local cover image file does not exist.", code="FILE_NOT_FOUND")
        return self.remove_watermark_bytes(src.read_bytes(), filename=filename or src.name)

    def remove_watermark_bytes(self, raw_bytes: bytes, filename: str = "") -> Dict[str, Any]:
        """Send validated in-memory image bytes to POST /api/v1/remove (zero disk writes)."""
        headers = self._auth_headers()
        if not raw_bytes:
            raise GemWatermarkClientError("Cover image file is empty.", code="EMPTY_IMAGE")
        if len(raw_bytes) > MAX_IMAGE_BYTES:
            raise GemWatermarkClientError(
                f"Cover image exceeds the 15 MB API limit ({len(raw_bytes) / (1024 * 1024):.1f} MB).",
                code="FILE_TOO_LARGE",
            )

        detected_in = detect_image_format(raw_bytes)
        if not detected_in:
            raise GemWatermarkClientError(
                "Unsupported or corrupted cover image format (expected PNG, JPEG, or WebP).",
                code="UNSUPPORTED_FORMAT",
            )
        in_mime, in_ext = detected_in
        upload_name = filename or f"cover{in_ext}"

        url = f"{self.base_url}/api/v1/remove"
        try:
            resp = self._session.post(
                url,
                headers=headers,
                files={"image": (upload_name, raw_bytes, in_mime)},
                timeout=(self.connect_timeout_sec, self.timeout_sec),
            )
        except requests.Timeout as exc:
            raise GemWatermarkClientError(
                f"Watermark removal request timed out after {self.timeout_sec}s.",
                code="TIMEOUT",
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise GemWatermarkClientError(
                f"Network error calling watermark API: {_sanitize_error_text(str(exc), self.api_key)}",
                code="CONNECTION_ERROR",
                retryable=True,
            ) from exc

        if resp.status_code != 200:
            code, msg, req_id = self._extract_api_error(resp)
            raise GemWatermarkClientError(
                msg,
                code=code,
                status_code=resp.status_code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
                request_id=req_id,
            )

        out_bytes = resp.content
        if not out_bytes:
            raise GemWatermarkClientError(
                "Watermark API returned an empty image body.",
                code="EMPTY_RESPONSE",
                status_code=resp.status_code,
                request_id=(resp.headers.get("X-Request-Id") or "").strip(),
            )

        detected_out = detect_image_format(out_bytes)
        if not detected_out:
            raise GemWatermarkClientError(
                "Watermark API returned invalid or corrupted image data.",
                code="INVALID_IMAGE_RESPONSE",
                status_code=resp.status_code,
                request_id=(resp.headers.get("X-Request-Id") or "").strip(),
            )
        out_mime, out_ext = detected_out

        # Header check: if the API explicitly returns X-GWR-Watermark-Removed, honor it;
        # otherwise compare byte identity as a safe fallback.
        if "X-GWR-Watermark-Removed" in resp.headers:
            watermark_removed = _parse_bool_header(resp.headers.get("X-GWR-Watermark-Removed"))
        else:
            watermark_removed = out_bytes != raw_bytes

        if "X-GWR-Watermark-Detected" in resp.headers:
            watermark_detected = _parse_bool_header(resp.headers.get("X-GWR-Watermark-Detected"))
        else:
            watermark_detected = watermark_removed

        return {
            "image_bytes": out_bytes,
            "mime_type": out_mime,
            "extension": out_ext,
            "watermark_detected": watermark_detected,
            "watermark_removed": watermark_removed,
            "skip_reason": (resp.headers.get("X-GWR-Skip-Reason") or "").strip(),
            "processing_ms": _parse_int_header(resp.headers.get("X-GWR-Processing-Ms")),
            "request_id": (resp.headers.get("X-Request-Id") or "").strip(),
        }
