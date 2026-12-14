"""HTTP client for the standalone Gemini Watermark Remover REST API."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import requests

from config import cfg

RESULT_TOKEN_RE = re.compile(r"^[a-f0-9]{48}$")


@dataclass
class WatermarkResult:
    image_bytes: bytes
    content_type: str
    filename: str
    watermark_detected: bool
    watermark_removed: bool
    skip_reason: Optional[str]
    processing_ms: Optional[int]
    request_id: Optional[str]


class GeminiWatermarkClientError(RuntimeError):
    """Structured error raised when the watermark API fails."""

    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code or "WATERMARK_API_ERROR"
        self.request_id = request_id


class GeminiWatermarkClient:
    """Thread-safe client wrapping the Gemini Watermark Remover REST API."""

    RETRYABLE_STATUS = {429, 502, 503, 504}

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        connect_timeout: float = 15.0,
        read_timeout: Optional[float] = None,
        max_retries: int = 2,
    ) -> None:
        self._explicit_base_url = base_url
        self._explicit_api_key = api_key
        self.connect_timeout = connect_timeout
        self._explicit_read_timeout = read_timeout
        self.max_retries = max_retries

    @property
    def base_url(self) -> str:
        raw = self._explicit_base_url if self._explicit_base_url is not None else cfg.GEMINI_WATERMARK_API_URL
        return raw.strip().rstrip("/")

    @property
    def api_key(self) -> str:
        raw = self._explicit_api_key if self._explicit_api_key is not None else cfg.GEMINI_WATERMARK_API_KEY
        return raw.strip()

    @property
    def read_timeout(self) -> float:
        if self._explicit_read_timeout is not None:
            return float(self._explicit_read_timeout)
        return float(cfg.GEMINI_WATERMARK_TIMEOUT_SEC)

    def is_configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    def _auth_headers(self) -> Dict[str, str]:
        if not self.is_configured():
            raise GeminiWatermarkClientError(
                "Gemini Watermark API is not configured. Set GEMINI_WATERMARK_API_URL and GEMINI_WATERMARK_API_KEY.",
                status_code=503,
                code="WATERMARK_API_NOT_CONFIGURED",
            )
        return {"Authorization": f"Bearer {self.api_key}"}

    def _parse_error(self, response: requests.Response) -> GeminiWatermarkClientError:
        code = "WATERMARK_API_ERROR"
        message = f"Watermark API returned HTTP {response.status_code}."
        request_id = response.headers.get("X-Request-Id")
        try:
            payload = response.json()
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                code = err.get("code") or code
                message = err.get("message") or message
                request_id = err.get("requestId") or request_id
        except ValueError:
            pass
        return GeminiWatermarkClientError(
            message=message,
            status_code=response.status_code,
            code=code,
            request_id=request_id,
        )

    def get_status(self) -> Dict[str, Any]:
        if not self.base_url:
            return {"configured": False, "status": "not_configured"}

        headers: Dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            resp = requests.get(
                f"{self.base_url}/api/v1/status",
                headers=headers,
                timeout=(self.connect_timeout, 20.0),
            )
            if resp.status_code == 200:
                data = resp.json()
                return {
                    "configured": self.is_configured(),
                    "status": data.get("status", "operational"),
                    "version": data.get("version"),
                    "limits": data.get("limits"),
                    "processing": data.get("processing"),
                    "authenticatedKey": data.get("authenticatedKey"),
                }
            return {
                "configured": self.is_configured(),
                "status": "error",
                "httpStatus": resp.status_code,
            }
        except requests.RequestException as exc:
            return {
                "configured": self.is_configured(),
                "status": "unreachable",
                "error": str(exc),
            }

    def remove_watermark(
        self,
        image_bytes: bytes,
        filename: str = "input.png",
        mime_type: str = "image/png",
    ) -> WatermarkResult:
        url = f"{self.base_url}/api/v1/remove"
        headers = self._auth_headers()
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            try:
                response = requests.post(
                    url,
                    headers=headers,
                    files={"image": (filename, image_bytes, mime_type)},
                    timeout=(self.connect_timeout, self.read_timeout),
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise GeminiWatermarkClientError(
                    f"Could not reach Gemini Watermark API: {exc}",
                    status_code=502,
                    code="WATERMARK_API_UNREACHABLE",
                ) from exc

            if response.status_code == 200:
                proc_ms_raw = response.headers.get("X-GWR-Processing-Ms")
                proc_ms = int(proc_ms_raw) if proc_ms_raw and proc_ms_raw.isdigit() else None
                content_type = response.headers.get("Content-Type", mime_type).split(";")[0].strip()
                return WatermarkResult(
                    image_bytes=response.content,
                    content_type=content_type,
                    filename=filename,
                    watermark_detected=response.headers.get("X-GWR-Watermark-Detected") == "true",
                    watermark_removed=response.headers.get("X-GWR-Watermark-Removed") == "true",
                    skip_reason=response.headers.get("X-GWR-Skip-Reason") or None,
                    processing_ms=proc_ms,
                    request_id=response.headers.get("X-Request-Id"),
                )

            if response.status_code in self.RETRYABLE_STATUS and attempt < self.max_retries:
                retry_after = response.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else float(2 ** attempt)
                time.sleep(min(delay, 15.0))
                continue

            raise self._parse_error(response)

        raise GeminiWatermarkClientError(
            f"Watermark API request failed: {last_exc}",
            status_code=502,
            code="WATERMARK_API_FAILED",
        )

    def remove_watermark_batch(
        self,
        files: List[Tuple[str, bytes, str]],
    ) -> Dict[str, Any]:
        url = f"{self.base_url}/api/v1/remove/batch"
        headers = self._auth_headers()
        multipart = [("images", (name, data, mime)) for (name, data, mime) in files]

        try:
            response = requests.post(
                url,
                headers=headers,
                files=multipart,
                timeout=(self.connect_timeout, max(self.read_timeout, 120.0)),
            )
        except requests.RequestException as exc:
            raise GeminiWatermarkClientError(
                f"Could not reach Gemini Watermark API for batch upload: {exc}",
                status_code=502,
                code="WATERMARK_API_UNREACHABLE",
            ) from exc

        if response.status_code != 200:
            raise self._parse_error(response)

        return response.json()

    def download_result(self, token: str) -> Tuple[bytes, str]:
        if not RESULT_TOKEN_RE.match(token or ""):
            raise GeminiWatermarkClientError(
                "Invalid result token.",
                status_code=400,
                code="INVALID_RESULT_TOKEN",
            )

        url = f"{self.base_url}/api/v1/results/{token}"
        headers = self._auth_headers()
        try:
            response = requests.get(
                url,
                headers=headers,
                timeout=(self.connect_timeout, 30.0),
            )
        except requests.RequestException as exc:
            raise GeminiWatermarkClientError(
                f"Could not download processed result: {exc}",
                status_code=502,
                code="WATERMARK_API_UNREACHABLE",
            ) from exc

        if response.status_code != 200:
            raise self._parse_error(response)

        content_type = response.headers.get("Content-Type", "image/png").split(";")[0].strip()
        return response.content, content_type
