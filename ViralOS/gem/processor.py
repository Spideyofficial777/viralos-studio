"""Google Drive cover-image watermark processing pipeline (Zero-Disk / In-Memory).

Workflow:
1. Called by Google Drive polling when a supported cover image is detected.
2. Checks whether watermark removal is enabled and whether the file was already processed.
3. Downloads the cover image directly into RAM (0 bytes saved on disk) and validates format & size.
4. Sends the image bytes server-side to the external Gemini Watermark Remover API.
5. Validates the returned image bytes and format in RAM.
6. Updates the existing Google Drive file in-place (preserving the original file ID and
   Google Drive's built-in 30-day Version History for originals) only when a watermark
   was removed and output validation passed.
7. Never saves permanent image copies or backups on server disk; any fallback temp file
   is guaranteed deleted in `finally:`.
"""
from __future__ import annotations

import logging
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ViralOS.gem.client import (
    MAX_IMAGE_BYTES,
    SUPPORTED_COVER_EXTENSIONS,
    GemWatermarkClient,
    GemWatermarkClientError,
    detect_image_format,
)
from ViralOS.gem.store import GemStore

log = logging.getLogger("viralos.gem")


class GemCoverProcessor:
    """Thread-safe zero-disk processor that cleans Google Drive cover images in-place."""

    def __init__(
        self,
        db: Any,
        store: GemStore,
        data_dir: Path,
        *,
        client_factory: Optional[Callable[..., GemWatermarkClient]] = None,
    ):
        self.db = db
        self.store = store
        self.data_dir = Path(data_dir)
        self._client_factory = client_factory or GemWatermarkClient
        self._lock_guard = threading.Lock()
        self._file_locks: Dict[str, threading.Lock] = {}

    def _get_file_lock(self, user_id: int, file_id: str) -> threading.Lock:
        key = f"{int(user_id)}:{file_id}"
        with self._lock_guard:
            lock = self._file_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[key] = lock
            return lock

    def _download_bytes_zero_disk(self, user_up: Any, file_id: str, ext: str) -> bytes:
        """Prefer pure RAM download; fall back to an immediately-deleted temp file if needed."""
        if hasattr(user_up, "download_from_drive_bytes"):
            return user_up.download_from_drive_bytes(file_id)
        tmp_path = self.data_dir / f".gem_tmp_{uuid.uuid4().hex[:10]}{ext or '.img'}"
        try:
            user_up.download_from_drive(file_id, tmp_path)
            return tmp_path.read_bytes()
        finally:
            tmp_path.unlink(missing_ok=True)

    def _update_drive_bytes_zero_disk(
        self,
        user_up: Any,
        file_id: str,
        data: bytes,
        mime_type: str,
        folder_id: str,
        ext: str,
    ) -> Dict[str, Any]:
        """Prefer pure RAM Drive update; fall back to an immediately-deleted temp file if needed."""
        if hasattr(user_up, "update_drive_file_bytes"):
            return user_up.update_drive_file_bytes(
                file_id=file_id,
                data=data,
                mime_type=mime_type,
                allowed_folder_id=folder_id,
            )
        tmp_path = self.data_dir / f".gem_clean_{uuid.uuid4().hex[:10]}{ext or '.png'}"
        try:
            tmp_path.write_bytes(data)
            return user_up.update_drive_file(
                file_id=file_id,
                file_path=tmp_path,
                mime_type=mime_type,
                allowed_folder_id=folder_id,
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    def process_drive_cover_if_needed(
        self,
        user_id: int,
        user_up: Any,
        cover_file: Dict[str, Any],
        folder_id: str,
    ) -> Dict[str, Any]:
        """Process a Drive cover image in memory if watermark removal is enabled.

        Guaranteed non-raising and zero-disk (never leaves image files on disk).
        """
        file_id = str((cover_file or {}).get("id") or "").strip()
        file_name = str((cover_file or {}).get("name") or "").strip()
        modified_time = str((cover_file or {}).get("modifiedTime") or "").strip()
        if not file_id:
            return {"status": "skipped", "detail": "Missing Drive file ID."}

        eff = self.store.get_effective_config(user_id)
        if not eff["enabled"]:
            return {"status": "disabled", "drive_file_id": file_id}

        ext = Path(file_name).suffix.lower() if file_name else ""
        if ext and ext not in SUPPORTED_COVER_EXTENSIONS:
            detail = f"Unsupported cover format '{ext}' (supported: JPG, PNG, WebP)."
            self.store.record_processing_result(
                user_id,
                drive_file_id=file_id,
                drive_file_name=file_name,
                drive_modified_time=modified_time,
                status="skipped",
                detail=detail,
            )
            return {"status": "skipped", "drive_file_id": file_id, "detail": detail}

        if not eff["api_url"] or not eff["api_key"]:
            detail = "Watermark removal is enabled, but API URL or API key is not configured."
            self.store.record_processing_result(
                user_id,
                drive_file_id=file_id,
                drive_file_name=file_name,
                drive_modified_time=modified_time,
                status="failed",
                detail=detail,
            )
            log.warning("Gemini watermark skip for uid=%s file=%s: missing config", user_id, file_name or file_id)
            return {"status": "failed", "drive_file_id": file_id, "detail": detail}

        if self.store.is_file_already_handled(user_id, file_id, modified_time):
            return {"status": "already_processed", "drive_file_id": file_id}

        file_lock = self._get_file_lock(user_id, file_id)
        with file_lock:
            if self.store.is_file_already_handled(user_id, file_id, modified_time):
                return {"status": "already_processed", "drive_file_id": file_id}

            raw_size = cover_file.get("size")
            if raw_size is not None:
                try:
                    if int(raw_size) > MAX_IMAGE_BYTES:
                        detail = f"Skipped '{file_name}': file exceeds 15 MB limit."
                        self.store.record_processing_result(
                            user_id,
                            drive_file_id=file_id,
                            drive_file_name=file_name,
                            drive_modified_time=modified_time,
                            status="skipped",
                            detail=detail,
                        )
                        return {"status": "skipped", "drive_file_id": file_id, "detail": detail}
                except (TypeError, ValueError):
                    pass

            try:
                orig_bytes = self._download_bytes_zero_disk(user_up, file_id, ext)
                detected_in = detect_image_format(orig_bytes)
                if not detected_in:
                    detail = f"Invalid or unsupported image content in '{file_name or file_id}'."
                    self.store.record_processing_result(
                        user_id,
                        drive_file_id=file_id,
                        drive_file_name=file_name,
                        drive_modified_time=modified_time,
                        status="skipped",
                        detail=detail,
                    )
                    return {"status": "skipped", "drive_file_id": file_id, "detail": detail}

                _, orig_detected_ext = detected_in
                client = self._client_factory(
                    eff["api_url"],
                    eff["api_key"],
                    timeout_sec=eff["timeout_sec"],
                )
                api_res = client.remove_watermark_bytes(
                    orig_bytes,
                    filename=file_name or f"cover{orig_detected_ext}",
                )

                out_bytes = api_res["image_bytes"]
                out_mime = api_res["mime_type"]
                out_ext = api_res["extension"]
                if not detect_image_format(out_bytes):
                    raise GemWatermarkClientError(
                        "Processed output failed image format validation.",
                        code="INVALID_IMAGE_RESPONSE",
                    )

                if not api_res["watermark_removed"]:
                    detail = (
                        f"No Gemini watermark removed ({api_res['skip_reason']}). Original Drive cover kept."
                        if api_res.get("skip_reason")
                        else "No Gemini watermark detected. Original Drive cover kept."
                    )
                    self.store.record_processing_result(
                        user_id,
                        drive_file_id=file_id,
                        drive_file_name=file_name,
                        drive_modified_time=modified_time,
                        status="unchanged",
                        watermark_detected=bool(api_res["watermark_detected"]),
                        watermark_removed=False,
                        backup_path="",
                        processing_ms=api_res.get("processing_ms", 0),
                        request_id=api_res.get("request_id", ""),
                        detail=detail,
                    )
                    self.db.log_event(
                        "gem.cover_unchanged",
                        f"Checked Drive cover '{file_name or file_id}': {detail}",
                        user_id=user_id,
                    )
                    return {
                        "status": "unchanged",
                        "drive_file_id": file_id,
                        "detail": detail,
                    }

                updated_meta = self._update_drive_bytes_zero_disk(
                    user_up,
                    file_id=file_id,
                    data=out_bytes,
                    mime_type=out_mime,
                    folder_id=folder_id,
                    ext=out_ext,
                )
                new_mtime = str((updated_meta or {}).get("modifiedTime") or modified_time)
                detail = (
                    f"Removed Gemini watermark in-memory and updated Drive cover in-place "
                    f"({api_res.get('processing_ms', 0)} ms; 0 bytes saved on server)."
                )
                self.store.record_processing_result(
                    user_id,
                    drive_file_id=file_id,
                    drive_file_name=file_name,
                    drive_modified_time=new_mtime,
                    status="replaced",
                    watermark_detected=True,
                    watermark_removed=True,
                    backup_path="",
                    processing_ms=api_res.get("processing_ms", 0),
                    request_id=api_res.get("request_id", ""),
                    detail=detail,
                )
                self.db.log_event(
                    "gem.cover_cleaned",
                    f"Cleaned watermark from Drive cover '{file_name or file_id}' in-memory (file ID preserved).",
                    user_id=user_id,
                )
                return {
                    "status": "replaced",
                    "drive_file_id": file_id,
                    "processing_ms": api_res.get("processing_ms", 0),
                    "request_id": api_res.get("request_id", ""),
                    "detail": detail,
                }
            except Exception as exc:
                safe_msg = str(exc)
                if eff.get("api_key") and eff["api_key"] in safe_msg:
                    safe_msg = safe_msg.replace(eff["api_key"], "[REDACTED]")
                safe_msg = safe_msg[:260]
                self.store.record_processing_result(
                    user_id,
                    drive_file_id=file_id,
                    drive_file_name=file_name,
                    drive_modified_time=modified_time,
                    status="failed",
                    backup_path="",
                    request_id=getattr(exc, "request_id", ""),
                    detail=safe_msg,
                )
                log.warning(
                    "Gemini watermark processing failed for uid=%s file=%s: %s",
                    user_id,
                    file_name or file_id,
                    safe_msg,
                )
                try:
                    self.db.log_event(
                        "gem.cover_failed",
                        f"Watermark removal failed for '{file_name or file_id}'; original Drive file kept: {safe_msg}",
                        user_id=user_id,
                    )
                except Exception:
                    pass
                return {
                    "status": "failed",
                    "drive_file_id": file_id,
                    "detail": safe_msg,
                }
