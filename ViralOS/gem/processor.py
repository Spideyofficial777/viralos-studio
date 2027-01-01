"""Google Drive cover-image watermark processing pipeline (Zero-Disk / In-Memory).

Workflow:
1. Processes all supported images inside a particular logged-in user's Google Drive
   folder strictly one by one (sequentially), both during Drive polling and on demand.
2. Checks whether watermark removal is enabled and whether each file was already processed.
3. Downloads each image directly into RAM (0 bytes saved on disk) and validates format & size.
4. Sends the image bytes server-side to the external Gemini Watermark Remover API.
5. Validates the returned image bytes and format in RAM.
6. Updates the existing Google Drive file in-place (preserving the original file ID and
   Google Drive's built-in 30-day Version History for originals) only when a watermark
   was removed and output validation passed.
7. Verifies before every video upload that any associated Drive cover image has already
   had its Gemini watermark removed (auto-cleaning and re-verifying if not yet handled,
   or blocking the upload if removal fails).
8. Never saves permanent image copies or backups on server disk; any fallback temp file
   is guaranteed deleted in `finally:`.
"""
from __future__ import annotations

import logging
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ViralOS.gem.client import (
    MAX_IMAGE_BYTES,
    SUPPORTED_COVER_EXTENSIONS,
    SUPPORTED_MIME_TYPES,
    GemWatermarkClient,
    GemWatermarkClientError,
    detect_image_format,
)
from ViralOS.gem.store import GemStore

log = logging.getLogger("viralos.gem")


def is_supported_drive_image(file_meta: Optional[Dict[str, Any]]) -> bool:
    """Return True if a Google Drive file metadata dict represents a supported image."""
    if not isinstance(file_meta, dict):
        return False
    mime = str(file_meta.get("mimeType") or "").split(";")[0].strip().lower()
    if mime == "application/vnd.google-apps.folder":
        return False
    name = str(file_meta.get("name") or "").strip()
    ext = Path(name).suffix.lower() if name else ""
    if ext in SUPPORTED_COVER_EXTENSIONS:
        return True
    if mime in SUPPORTED_MIME_TYPES:
        return True
    return False


class GemCoverProcessor:
    """Thread-safe zero-disk processor that cleans Google Drive images in-place."""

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
        self._user_folder_locks: Dict[int, threading.Lock] = {}

    def _get_file_lock(self, user_id: int, file_id: str) -> threading.Lock:
        key = f"{int(user_id)}:{file_id}"
        with self._lock_guard:
            lock = self._file_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[key] = lock
            return lock

    def _get_user_folder_lock(self, user_id: int) -> threading.Lock:
        uid = int(user_id)
        with self._lock_guard:
            lock = self._user_folder_locks.get(uid)
            if lock is None:
                lock = threading.Lock()
                self._user_folder_locks[uid] = lock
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
        *,
        force: bool = False,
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

        if not force and self.store.is_file_already_handled(user_id, file_id, modified_time):
            return {"status": "already_processed", "drive_file_id": file_id}

        file_lock = self._get_file_lock(user_id, file_id)
        with file_lock:
            if not force and self.store.is_file_already_handled(user_id, file_id, modified_time):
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
                    "modified_time": new_mtime,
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

    def get_drive_folder_image_statuses(
        self,
        user_id: int,
        user_up: Any,
        folder_id: str,
        *,
        files: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """List all supported images in a specific user's Drive folder with watermark status."""
        if not folder_id or not getattr(user_up, "drive_ready", False):
            return []
        raw_files = files if files is not None else user_up.list_drive_files(folder_id)
        image_files = [f for f in (raw_files or []) if is_supported_drive_image(f)]
        image_files.sort(key=lambda f: (str(f.get("name") or "").lower(), str(f.get("id") or "")))

        items: List[Dict[str, Any]] = []
        for f in image_files:
            fid = str(f.get("id") or "").strip()
            mtime = str(f.get("modifiedTime") or "").strip()
            rec = self.store.get_file_record(user_id, fid)
            handled = self.store.is_file_already_handled(user_id, fid, mtime)
            items.append({
                "id": fid,
                "name": str(f.get("name") or ""),
                "mimeType": str(f.get("mimeType") or ""),
                "modifiedTime": mtime,
                "already_handled": handled,
                "watermark_removed": bool(rec.get("watermark_removed")) if rec else False,
                "status": rec.get("status") if rec else "pending",
                "detail": rec.get("detail", "") if rec else "",
                "processed_at": rec.get("processed_at") if rec else None,
            })
        return items

    def process_drive_folder_images_sequentially(
        self,
        user_id: int,
        user_up: Any,
        folder_id: str,
        *,
        files: Optional[List[Dict[str, Any]]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Process all supported images inside a specific login ID's Drive folder one by one.

        Scoped strictly to `user_id` and `folder_id`. Uses a per-user sequential lock so
        images in that user's folder are always cleaned strictly one at a time in deterministic
        order, never concurrently.
        """
        summary: Dict[str, Any] = {
            "ok": True,
            "status": "completed",
            "user_id": int(user_id),
            "folder_id": str(folder_id or ""),
            "total_images": 0,
            "processed_count": 0,
            "replaced": 0,
            "unchanged": 0,
            "already_processed": 0,
            "skipped": 0,
            "failed": 0,
            "results": [],
        }

        if not folder_id or not getattr(user_up, "drive_ready", False):
            summary["ok"] = False
            summary["status"] = "unconfigured"
            summary["detail"] = "Google Drive folder or account is not configured for this user."
            return summary

        eff = self.store.get_effective_config(user_id)
        if not eff["enabled"]:
            summary["status"] = "disabled"
            summary["detail"] = "Gemini watermark removal is disabled for this user."
            return summary

        folder_lock = self._get_user_folder_lock(user_id)
        with folder_lock:
            raw_files = files if files is not None else user_up.list_drive_files(folder_id)
            image_files = [f for f in (raw_files or []) if is_supported_drive_image(f)]
            image_files.sort(key=lambda f: (str(f.get("name") or "").lower(), str(f.get("id") or "")))
            summary["total_images"] = len(image_files)

            for idx, img_file in enumerate(image_files, start=1):
                res = self.process_drive_cover_if_needed(
                    user_id,
                    user_up,
                    img_file,
                    folder_id,
                    force=force,
                )
                st = str(res.get("status") or "failed")
                if st in ("replaced", "unchanged", "already_processed", "skipped", "failed"):
                    summary[st] += 1
                summary["processed_count"] += 1
                summary["results"].append({
                    "index": idx,
                    "total": len(image_files),
                    "drive_file_id": str(img_file.get("id") or ""),
                    "drive_file_name": str(img_file.get("name") or ""),
                    "status": st,
                    "detail": str(res.get("detail") or ""),
                    "processing_ms": int(res.get("processing_ms") or 0),
                    "request_id": str(res.get("request_id") or ""),
                })

            if image_files and (summary["replaced"] or summary["unchanged"] or summary["failed"]):
                try:
                    self.db.log_event(
                        "gem.folder_batch_done",
                        (
                            f"Processed {summary['total_images']} Drive image(s) one by one in folder {folder_id}: "
                            f"{summary['replaced']} cleaned, {summary['unchanged']} unchanged, "
                            f"{summary['already_processed']} already handled, {summary['failed']} failed."
                        ),
                        user_id=user_id,
                    )
                except Exception:
                    pass

        return summary

    def _resolve_cover_metadata(
        self,
        user_up: Any,
        cover_ref: str,
        folder_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Fetch live Drive metadata for a cover file without breaking lightweight mocks."""
        if hasattr(user_up, "get_drive_file_metadata"):
            try:
                meta = user_up.get_drive_file_metadata(cover_ref)
                if meta:
                    return meta
            except Exception as exc:
                log.warning("Drive cover metadata lookup fallback (%s): %s", cover_ref, exc)
        if folder_id and hasattr(user_up, "list_drive_files"):
            try:
                for f in user_up.list_drive_files(folder_id) or []:
                    if str(f.get("id") or "") == cover_ref:
                        return f
            except Exception as exc:
                log.warning("Drive folder lookup fallback (%s): %s", cover_ref, exc)
        return None

    def verify_or_clean_before_video_upload(
        self,
        user_id: int,
        user_up: Any,
        job: Dict[str, Any],
        folder_id: str,
    ) -> Dict[str, Any]:
        """Verify Gemini watermark removal status BEFORE uploading a video.

        1. If Gemini watermark removal is disabled for this user -> verified=True (no-op).
        2. Resolves the job's Drive cover image (using `cover_ref` or matching stem in `folder_id`).
        3. Checks `gem_processed_files` against the live Drive `modifiedTime`:
           - If already removed/verified clean -> verified=True immediately (no duplicate API call).
           - If NOT yet removed (or cover was modified/failed previously) -> runs watermark
             removal immediately before video upload and verifies the result.
           - If watermark removal fails -> verified=False so the worker blocks the video upload
             instead of publishing an uncleaned cover.
        """
        eff = self.store.get_effective_config(user_id)
        if not eff["enabled"]:
            return {
                "verified": True,
                "status": "disabled",
                "action": "none",
                "detail": "Gemini watermark removal is disabled.",
            }

        cover_ref = str((job or {}).get("cover_ref") or "").strip()
        cover_meta: Optional[Dict[str, Any]] = None

        # If job has no cover_ref yet, check the user's Drive folder for a matching stem image
        if (
            not cover_ref
            and (job or {}).get("source_type") == "drive"
            and (job or {}).get("source_ref")
            and folder_id
            and getattr(user_up, "drive_ready", False)
            and hasattr(user_up, "list_drive_files")
        ):
            try:
                src_ref = str(job.get("source_ref") or "").strip()
                folder_files = user_up.list_drive_files(folder_id) or []
                mp4_file = next((f for f in folder_files if str(f.get("id") or "") == src_ref), None)
                if mp4_file and mp4_file.get("name"):
                    stem = Path(str(mp4_file["name"])).stem
                    for ext in SUPPORTED_COVER_EXTENSIONS:
                        matched = next(
                            (
                                f for f in folder_files
                                if Path(str(f.get("name") or "")).stem == stem
                                and Path(str(f.get("name") or "")).suffix.lower() == ext
                            ),
                            None,
                        )
                        if matched:
                            cover_meta = matched
                            cover_ref = str(matched.get("id") or "").strip()
                            if cover_ref and job.get("job_id"):
                                try:
                                    self.db.update_job(job["job_id"], cover_ref=cover_ref)
                                except Exception:
                                    pass
                            break
            except Exception as exc:
                log.warning("Pre-upload cover stem lookup failed (uid=%s): %s", user_id, exc)

        if not cover_ref:
            return {
                "verified": True,
                "status": "no_cover",
                "action": "none",
                "detail": "No Drive cover image associated with this video.",
            }

        if cover_meta is None:
            cover_meta = self._resolve_cover_metadata(user_up, cover_ref, folder_id)

        rec = self.store.get_file_record(user_id, cover_ref)
        if cover_meta is None:
            cover_meta = {
                "id": cover_ref,
                "name": (rec or {}).get("drive_file_name") or "",
                "modifiedTime": "",
            }

        file_name = str(cover_meta.get("name") or (rec or {}).get("drive_file_name") or cover_ref)
        current_mtime = str(cover_meta.get("modifiedTime") or "").strip()

        # Step 1: Check whether Gemini watermark has ALREADY been removed / verified clean
        if self.store.is_file_already_handled(user_id, cover_ref, current_mtime):
            rec = rec or self.store.get_file_record(user_id, cover_ref) or {}
            rec_status = rec.get("status") or "replaced"
            detail = (
                f"Pre-upload check passed: Gemini watermark already verified/removed for "
                f"'{file_name}' (status={rec_status})."
            )
            try:
                self.db.log_event("gem.pre_upload_verified", detail, user_id=user_id)
            except Exception:
                pass
            return {
                "verified": True,
                "status": "already_verified",
                "action": "verified",
                "drive_file_id": cover_ref,
                "drive_file_name": file_name,
                "watermark_removed": bool(rec.get("watermark_removed")),
                "detail": detail,
            }

        # Step 2: Not yet removed (or modified in Drive / failed earlier) -> clean right now before upload
        try:
            self.db.log_event(
                "gem.pre_upload_cleaning",
                f"Pre-upload check: Gemini watermark not yet removed for '{file_name}'; cleaning before video upload.",
                user_id=user_id,
            )
        except Exception:
            pass

        clean_res = self.process_drive_cover_if_needed(user_id, user_up, cover_meta, folder_id)
        st = str(clean_res.get("status") or "failed")

        if st in ("replaced", "unchanged", "already_processed"):
            detail = (
                f"Pre-upload check passed after cleaning/verifying '{file_name}' "
                f"(status={st}) before video upload."
            )
            try:
                self.db.log_event("gem.pre_upload_verified", detail, user_id=user_id)
            except Exception:
                pass
            return {
                "verified": True,
                "status": st,
                "action": "cleaned_before_upload",
                "drive_file_id": cover_ref,
                "drive_file_name": file_name,
                "watermark_removed": st == "replaced",
                "detail": detail,
            }

        if st == "skipped":
            detail = f"Pre-upload watermark check skipped for '{file_name}': {clean_res.get('detail', '')}"
            try:
                self.db.log_event("gem.pre_upload_skipped", detail, level="WARNING", user_id=user_id)
            except Exception:
                pass
            return {
                "verified": True,
                "status": "skipped",
                "action": "skipped",
                "drive_file_id": cover_ref,
                "drive_file_name": file_name,
                "watermark_removed": False,
                "detail": detail,
            }

        detail = (
            f"Blocked video upload: Gemini watermark removal failed for '{file_name}': "
            f"{clean_res.get('detail') or 'unknown error'}"
        )
        try:
            self.db.log_event("gem.pre_upload_blocked", detail, level="ERROR", user_id=user_id)
        except Exception:
            pass
        return {
            "verified": False,
            "status": "failed",
            "action": "blocked",
            "drive_file_id": cover_ref,
            "drive_file_name": file_name,
            "watermark_removed": False,
            "detail": clean_res.get("detail") or "Gemini watermark removal failed before video upload.",
        }
