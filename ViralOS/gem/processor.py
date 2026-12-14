"""Google Drive cover-image watermark processing pipeline for ViralOS Studio.

Workflow:
1. Called by Google Drive polling when a supported cover image is detected.
2. Checks whether watermark removal is enabled and whether the file was already processed.
3. Downloads the cover image to a temporary file and validates format & size.
4. Saves an untouched backup of the original image before replacing anything.
5. Sends the image server-side to the external Gemini Watermark Remover API.
6. Validates the returned image and format.
7. Updates the existing Google Drive file in-place (preserving the original file ID)
   only when a watermark was removed and output validation passed.
8. Never corrupts/deletes the original Drive file or blocks Drive polling on error.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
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


def _safe_filename_token(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", raw or "file").strip("_") or "file"


class GemCoverProcessor:
    """Thread-safe processor that cleans Google Drive cover images in-place."""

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
        self.backup_root = self.data_dir / "gem_backups"
        self.tmp_root = self.data_dir / "gem_tmp"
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

    def _create_backup(self, user_id: int, file_id: str, orig_ext: str, src_path: Path) -> Path:
        user_dir = self.backup_root / str(int(user_id))
        user_dir.mkdir(parents=True, exist_ok=True)
        ts = int(time.time())
        backup_name = f"{_safe_filename_token(file_id)}_{ts}{orig_ext}"
        backup_path = user_dir / backup_name
        shutil.copy2(src_path, backup_path)
        return backup_path

    def process_drive_cover_if_needed(
        self,
        user_id: int,
        user_up: Any,
        cover_file: Dict[str, Any],
        folder_id: str,
    ) -> Dict[str, Any]:
        """Process a Drive cover image if watermark removal is enabled.

        Guaranteed non-raising so Drive polling and Instagram Reels queuing
        continue cleanly even if the external API is down or misconfigured.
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
            # Double-check inside the per-file lock to prevent duplicate work across concurrent polls.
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

            self.tmp_root.mkdir(parents=True, exist_ok=True)
            token = uuid.uuid4().hex[:12]
            tmp_orig = self.tmp_root / f"{token}_orig{ext or '.img'}"
            tmp_clean = self.tmp_root / f"{token}_clean{ext or '.png'}"
            backup_path: Optional[Path] = None

            try:
                user_up.download_from_drive(file_id, tmp_orig)
                orig_bytes = tmp_orig.read_bytes()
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
                # Preserve original cover image as a local backup BEFORE calling the API or replacing Drive file.
                backup_path = self._create_backup(user_id, file_id, orig_detected_ext, tmp_orig)

                client = self._client_factory(
                    eff["api_url"],
                    eff["api_key"],
                    timeout_sec=eff["timeout_sec"],
                )
                api_res = client.remove_watermark(tmp_orig, filename=file_name or f"cover{orig_detected_ext}")

                out_bytes = api_res["image_bytes"]
                out_mime = api_res["mime_type"]
                detected_out = detect_image_format(out_bytes)
                if not detected_out:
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
                        backup_path=str(backup_path),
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
                        "backup_path": str(backup_path),
                        "detail": detail,
                    }

                tmp_clean.write_bytes(out_bytes)
                updated_meta = user_up.update_drive_file(
                    file_id=file_id,
                    file_path=tmp_clean,
                    mime_type=out_mime,
                    allowed_folder_id=folder_id,
                )
                new_mtime = str((updated_meta or {}).get("modifiedTime") or modified_time)
                detail = f"Removed Gemini watermark and updated Drive cover in-place ({api_res.get('processing_ms', 0)} ms)."
                self.store.record_processing_result(
                    user_id,
                    drive_file_id=file_id,
                    drive_file_name=file_name,
                    drive_modified_time=new_mtime,
                    status="replaced",
                    watermark_detected=True,
                    watermark_removed=True,
                    backup_path=str(backup_path),
                    processing_ms=api_res.get("processing_ms", 0),
                    request_id=api_res.get("request_id", ""),
                    detail=detail,
                )
                self.db.log_event(
                    "gem.cover_cleaned",
                    f"Cleaned watermark from Drive cover '{file_name or file_id}' (file ID preserved).",
                    user_id=user_id,
                )
                return {
                    "status": "replaced",
                    "drive_file_id": file_id,
                    "backup_path": str(backup_path),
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
                    backup_path=str(backup_path) if backup_path else "",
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
                    "backup_path": str(backup_path) if backup_path else "",
                    "detail": safe_msg,
                }
            finally:
                tmp_orig.unlink(missing_ok=True)
                tmp_clean.unlink(missing_ok=True)

    def restore_from_backup(
        self,
        user_id: int,
        user_up: Any,
        drive_file_id: str,
        folder_id: str,
    ) -> Dict[str, Any]:
        """Restore a Drive cover image in-place from its preserved local backup."""
        rec = self.store.get_file_record(user_id, drive_file_id)
        if not rec or not rec.get("backup_path"):
            raise FileNotFoundError(f"No backup found for Drive file {drive_file_id}.")
        backup_path = Path(rec["backup_path"])
        if not backup_path.exists():
            raise FileNotFoundError(f"Backup file missing on disk: {backup_path.name}")

        detected = detect_image_format(backup_path.read_bytes())
        if not detected:
            raise ValueError("Backup file is not a valid PNG, JPEG, or WebP image.")
        mime_type, _ = detected

        updated_meta = user_up.update_drive_file(
            file_id=drive_file_id,
            file_path=backup_path,
            mime_type=mime_type,
            allowed_folder_id=folder_id,
        )
        new_mtime = str((updated_meta or {}).get("modifiedTime") or "")
        detail = "Restored original cover image from local backup."
        self.store.record_processing_result(
            user_id,
            drive_file_id=drive_file_id,
            drive_file_name=rec.get("drive_file_name", ""),
            drive_modified_time=new_mtime,
            status="restored",
            watermark_detected=bool(rec.get("watermark_detected")),
            watermark_removed=False,
            backup_path=str(backup_path),
            detail=detail,
        )
        return {"ok": True, "drive_file_id": drive_file_id, "detail": detail}
