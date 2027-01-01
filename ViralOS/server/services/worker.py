"""Background upload worker, Google Drive folder scanner, and periodic scheduler for ViralOS."""
from __future__ import annotations

import json
import shutil
import os
import gc
import sqlite3
import secrets
import threading
import time
from pathlib import Path
from typing import Dict, List

from ViralOS.server.fetcher import maybe_run_scheduled_fetch
from ViralOS.server.services.runtime import (
    DATA_DIR,
    MEDIA_DIR,
    THUMB_DIR,
    _active_jobs,
    _active_jobs_lock,
    analytics_service,
    campaign_service,
    growth_service,
    youtube_analytics_service,
    db,
    gem_processor,
    get_global_base_url,
    get_global_mailsetu,
    get_user_mailsetu,
    get_user_uploaders,
    ig_store,
    log,
    resolve_app_attr,
    storage_cleaner,
    user_attach_drive_cover,
    user_auto_delete_drive,
    user_auto_platforms,
    user_auto_poll,
    user_auto_schedule,
    user_drive_folder,
    user_max_retries,
    user_poll_sec,
    user_public_base_url,
    user_require_approval,
    user_schedule_gap_mins,
)
from ViralOS.server.services.uploaders import CloudUploaders
from ViralOS.server.services.video_tools import extract_thumbnail, inspect_video


def _auto_delete_drive_after_publish(uid: int, user_up: CloudUploaders, job_id: str, src_ref: str, yt_title: str) -> None:
    if not src_ref or not user_auto_delete_drive(uid):
        return
    folder_id = user_drive_folder(uid)
    if not folder_id or not user_up.drive_ready:
        return
    try:
        res = user_up.delete_drive_clip_pair(src_ref, allowed_folder_id=folder_id)
        removed = res.get("deleted") or []
        errs = res.get("errors") or []
        if removed:
            names = ", ".join(f"{it['name']} ({it['action']})" for it in removed)
            db.log_event("drive.auto_deleted", f"Auto-deleted after upload ({yt_title}): {names}", user_id=uid)
        if errs:
            err_txt = "; ".join(f"{it.get('name')}: {it.get('error')}" for it in errs)
            db.log_event("drive.auto_delete_warn", f"Partial Drive cleanup for {yt_title}: {err_txt}", level="WARNING", user_id=uid)
    except Exception as exc:
        log.warning("Auto-delete Drive clip failed (job=%s, ref=%s): %s", job_id, src_ref, exc)
        db.log_event("drive.auto_delete_warn", f"Could not auto-delete Drive clip for {yt_title}: {exc}", level="WARNING", user_id=uid)


_MAX_CONCURRENT_JOBS = max(1, int((os.environ.get("VIRALOS_MAX_CONCURRENT_JOBS") or "1").strip() or "1"))
_JOB_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_JOBS)


def execute_job(job_id: str):
    with _JOB_SEMAPHORE:
        _execute_job_locked(job_id)


def _execute_job_locked(job_id: str):
    with _active_jobs_lock:
        if job_id in _active_jobs:
            return
        _active_jobs.add(job_id)
    try:
        _execute_job_inner(job_id)
    finally:
        with _active_jobs_lock:
            _active_jobs.discard(job_id)


def _execute_job_inner(job_id: str):
    job = db.get_job(job_id)
    if not job:
        return
    uid = int(job["user_id"])
    owner = db.get_user_by_id(uid)
    owner_email = owner["email"] if owner else None
    token = secrets.token_urlsafe(16)
    media_path = MEDIA_DIR / f"{token}.mp4"
    cover_path = None
    platforms = json.loads(job.get("platforms_json") or '["youtube","instagram"]')
    tags = json.loads(job.get("tags_json") or '["gta6","shorts","gaming"]')
    yt_title = job["title"]
    yt_desc = job.get("yt_description") or yt_title
    ig_cap = job.get("ig_caption") or yt_title
    privacy = job.get("privacy") or "public"

    db.update_job(job_id, status="running", error="")
    db.log_event("job.started", f"Started job {job_id}: {yt_title}", user_id=uid)

    _get_uploaders = resolve_app_attr("get_user_uploaders", get_user_uploaders)
    _get_umail = resolve_app_attr("get_user_mailsetu", get_user_mailsetu)
    user_up = _get_uploaders(uid)
    yt_url, ig_id = job.get("youtube_url") or "", job.get("instagram_id") or ""
    try:
        src_type = job.get("source_type")
        src_ref = job.get("source_ref") or ""
        if src_type == "file":
            src_path = Path(src_ref)
            if not src_path.exists():
                raise FileNotFoundError("Uploaded video file no longer exists on disk.")
            shutil.copyfile(src_path, media_path)
        elif src_type == "drive":
            db.update_job(job_id, error="Step 1/2: Downloading clip from Google Drive...")
            user_up.download_from_drive(src_ref, media_path)
        elif src_type == "url":
            user_up.download_from_url(src_ref, media_path)
        else:
            raise ValueError(f"Unknown source_type: {src_type}")

        try:
            info = inspect_video(media_path)
        except Exception:
            info = {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": True}
        thumb_name = f"{job_id}.jpg"
        try:
            has_thumb = extract_thumbnail(media_path, THUMB_DIR / thumb_name)
        except Exception as texc:
            log.warning("Thumbnail skipped for job %s: %s", job_id, texc)
            has_thumb = False
        db.update_job(job_id, duration_sec=info["duration_sec"], thumbnail=f"/thumbs/{thumb_name}" if has_thumb else "")

        # Pre-upload gate: verify Gemini watermark has been removed before uploading the video
        if src_type == "drive" and getattr(user_up, "drive_ready", False):
            _gem_proc = resolve_app_attr("gem_processor", gem_processor)
            if hasattr(_gem_proc, "verify_or_clean_before_video_upload"):
                db.update_job(job_id, error="Checking Gemini watermark removal before upload...")
                wm_check = _gem_proc.verify_or_clean_before_video_upload(
                    uid,
                    user_up,
                    job,
                    user_drive_folder(uid),
                )
                if not wm_check.get("verified", True):
                    raise RuntimeError(
                        f"Pre-upload Gemini watermark check failed: "
                        f"{wm_check.get('detail') or 'Gemini watermark not removed yet.'}"
                    )
                if wm_check.get("drive_file_id") and not job.get("cover_ref"):
                    job["cover_ref"] = wm_check["drive_file_id"]

        if "youtube" in platforms and not yt_url:
            db.update_job(job_id, error="Step 2/2: Uploading to YouTube Shorts...")
            yt_url = user_up.upload_youtube_shorts(media_path, yt_title, yt_desc, tags, privacy)
            db.log_event("youtube.uploaded", f"{yt_title} -> {yt_url}", user_id=uid)
            try:
                _yt_comment = ""
                _raw_cm = (job.get("campaign_meta_json") or "").strip()
                if _raw_cm:
                    try:
                        _yt_comment = (json.loads(_raw_cm).get("yt_comment") or "").strip()
                    except Exception:
                        _yt_comment = ""
                if not _yt_comment and db.get_setting(uid, "yt_auto_comment_enabled", "false") == "true":
                    _yt_comment = (db.get_setting(uid, "yt_auto_comment_text", "") or "").strip()
                if _yt_comment and hasattr(user_up, "post_youtube_comment"):
                    _cid = user_up.post_youtube_comment(yt_url, _yt_comment)
                    db.log_event("youtube.comment_posted", f"Posted CTA comment {_cid} on {yt_url}", user_id=uid)
            except Exception as yt_cexc:
                log.warning("YouTube auto CTA comment skipped (job=%s): %s", job_id, yt_cexc)

        if "instagram" in platforms and not ig_id:
            db.update_job(job_id, error="Uploading to Instagram Reels...")
            base_url = user_public_base_url(uid)
            cover_url = ""
            cover_ref = (job.get("cover_ref") or "").strip()
            if cover_ref and src_type == "drive" and user_attach_drive_cover(uid):
                try:
                    raw_cover = MEDIA_DIR / f"{token}_cover.tmp"
                    user_up.download_from_drive(cover_ref, raw_cover)
                    head = raw_cover.read_bytes()[:8]
                    ext = ".png" if head.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
                    cover_path = MEDIA_DIR / f"{token}_cover{ext}"
                    raw_cover.replace(cover_path)
                    cover_url = f"{base_url}/media/{cover_path.name}"
                except Exception as cexc:
                    log.warning("Drive cover download skipped for job %s: %s", job_id, cexc)
                    raw_cover.unlink(missing_ok=True)
                    cover_url = ""
            ig_id = user_up.upload_instagram_reels(f"{base_url}/media/{token}.mp4", ig_cap, cover_url=cover_url)
            cover_note = " (with Drive cover)" if cover_url else ""
            db.log_event("instagram.uploaded", f"{yt_title} -> Reel ID {ig_id}{cover_note}", user_id=uid)
            try:
                attached = ig_store.attach_next_reel_campaigns(uid, ig_id, caption=ig_cap)
                if attached:
                    db.log_event("instagram.next_reel_attached", f"Auto-attached {attached} next_reel campaign(s) to Reel {ig_id}", user_id=uid)
            except Exception as aexc:
                log.warning("next_reel attach error: %s", aexc)
            try:
                raw_camp_meta = (job.get("campaign_meta_json") or "").strip()
                if raw_camp_meta:
                    camp_meta = json.loads(raw_camp_meta)
                    _camp_svc = resolve_app_attr("campaign_service", campaign_service)
                    created_camp = _camp_svc.auto_create_from_drive_publish(
                        user_id=uid,
                        media_id=ig_id,
                        post_title=yt_title,
                        sidecar_meta=camp_meta,
                    )
                    if created_camp:
                        db.log_event(
                            "campaigns.auto_created",
                            f"Auto-created campaign #{created_camp['id']} ({created_camp['status']}) for Reel {ig_id}",
                            user_id=uid,
                        )
            except Exception as c_exc:
                log.warning("Zero-touch campaign auto-create error (job=%s): %s", job_id, c_exc)

        db.update_job(job_id, status="done", youtube_url=yt_url, instagram_id=ig_id, error="")
        try:
            updated_job = db.get_job(job_id)
            if updated_job:
                analytics_service.sync_from_job(updated_job)
                youtube_analytics_service.sync_from_job(updated_job)
        except Exception as an_exc:
            log.warning("Analytics sync on job done warning (%s): %s", job_id, an_exc)

        if src_type == "drive" and src_ref:
            _auto_delete_drive_after_publish(uid, user_up, job_id, src_ref, yt_title)
        _get_umail(uid).notify_upload_success(job_id, yt_title, yt_url, ig_id, recipient=db.get_setting(uid, "notify_email_to", "") or owner_email)
    except Exception as exc:
        err_msg = str(exc)
        retries = int(job.get("retry_count") or 0) + 1
        max_r = int(job.get("max_retries") or user_max_retries(uid))
        db.log_event("job.error", f"{yt_title} (attempt {retries}/{max_r}): {err_msg}", level="ERROR", user_id=uid)
        if retries <= max_r:
            delay = min(900, 60 * (2 ** (retries - 1)))
            db.update_job(
                job_id, status="scheduled", retry_count=retries,
                scheduled_for=time.time() + delay, youtube_url=yt_url, instagram_id=ig_id,
                error=f"Retry {retries}/{max_r} in {delay}s: {err_msg}",
            )
        else:
            db.update_job(job_id, status="failed", retry_count=retries, youtube_url=yt_url, instagram_id=ig_id, error=err_msg)
            _get_umail(uid).notify_upload_failure(job_id, yt_title, err_msg, retries, max_r, recipient=db.get_setting(uid, "notify_email_to", "") or owner_email)
        try:
            updated_job = db.get_job(job_id)
            if updated_job:
                analytics_service.sync_from_job(updated_job)
                youtube_analytics_service.sync_from_job(updated_job)
        except Exception:
            pass
    finally:
        media_path.unlink(missing_ok=True)
        if cover_path is not None:
            cover_path.unlink(missing_ok=True)
        gc.collect()


def spawn_job(job_id: str):
    threading.Thread(target=execute_job, args=(job_id,), daemon=True).start()


def scan_drive_folder_for_user(uid: int) -> List[str]:
    _get_uploaders = resolve_app_attr("get_user_uploaders", get_user_uploaders)
    _gem_proc = resolve_app_attr("gem_processor", gem_processor)
    _get_gmail = resolve_app_attr("get_global_mailsetu", get_global_mailsetu)

    user_up = _get_uploaders(uid)
    folder_id = user_drive_folder(uid)
    if not folder_id or not user_up.drive_ready:
        return []
    files = user_up.list_drive_files(folder_id)
    # Process all supported images in this login ID's Drive folder strictly one by one
    if hasattr(_gem_proc, "process_drive_folder_images_sequentially"):
        _gem_proc.process_drive_folder_images_sequentially(uid, user_up, folder_id, files=files)

    by_stem = {}
    for f in files:
        by_stem.setdefault(Path(f["name"]).stem, {})[Path(f["name"]).suffix.lower()] = f

    auto_delete_on = user_auto_delete_drive(uid)
    done_refs = set()
    if auto_delete_on:
        done_refs = {
            j.get("source_ref")
            for j in db.list_jobs(user_id=uid, limit=500)
            if j.get("status") == "done" and j.get("source_type") == "drive" and j.get("source_ref")
        }

    queued = []
    swept = []
    for stem, group in by_stem.items():
        mp4 = group.get(".mp4")
        if not mp4:
            continue
        source_key = f"drive:{mp4['id']}"
        if db.is_source_processed(uid, source_key):
            if auto_delete_on and mp4["id"] in done_refs:
                for ext in (".mp4", ".json", ".jpg", ".jpeg", ".png", ".webp"):
                    fobj = group.get(ext)
                    if fobj:
                        try:
                            act = user_up.delete_drive_file(fobj["id"], allowed_folder_id=folder_id)
                            if act != "already_deleted":
                                swept.append(fobj["name"])
                        except Exception as exc:
                            log.warning("Drive sweep delete warning (%s): %s", fobj.get("name"), exc)
            continue
        meta = {}
        if ".json" in group:
            tmp_json = DATA_DIR / f"{mp4['id']}.json"
            try:
                user_up.download_from_drive(group[".json"]["id"], tmp_json)
                meta = json.loads(tmp_json.read_text(encoding="utf-8"))
            except Exception:
                pass
            finally:
                tmp_json.unlink(missing_ok=True)
        job_id = secrets.token_hex(8)
        yt_title = meta.get("yt_title") or stem.replace("_", " ").title()
        sched = float(meta.get("scheduled_for") or 0)
        if sched <= 0 and db.get_setting(uid, "smart_peak_scheduling", "false") == "true":
            try:
                sched = growth_service.compute_next_smart_slot(uid)
            except Exception as sm_exc:
                log.warning("Smart peak slot fallback (uid=%s): %s", uid, sm_exc)
        if sched <= time.time() and user_auto_schedule(uid):
            gap_sec = user_schedule_gap_mins(uid) * 60
            sched = time.time() + (len(queued) * gap_sec) + 60
        needs_app = user_require_approval(uid)
        status = "pending_approval" if needs_app else ("scheduled" if sched > time.time() else "queued")
        enabled_plats = user_auto_platforms(uid, user_up)
        raw_plats = meta.get("platforms") or enabled_plats
        final_plats = [pl for pl in raw_plats if pl in enabled_plats] or enabled_plats
        cover_file = group.get(".jpg") or group.get(".jpeg") or group.get(".png") or group.get(".webp")
        if cover_file and not hasattr(_gem_proc, "process_drive_folder_images_sequentially"):
            _gem_proc.process_drive_cover_if_needed(uid, user_up, cover_file, folder_id)
        try:
            db.create_job({
                "job_id": job_id, "user_id": uid, "source_key": source_key, "title": yt_title,
                "yt_description": meta.get("yt_description") or f"{yt_title} #shorts #gta6 #gaming",
                "ig_caption": meta.get("ig_caption") or f"{yt_title} #reels #gta6 #gaming",
                "tags": meta.get("tags") or ["gta6", "shorts", "gaming"],
                "platforms": final_plats,
                "privacy": meta.get("privacy") or db.get_setting(uid, "default_privacy", "public"),
                "source_type": "drive", "source_ref": mp4["id"],
                "cover_ref": (cover_file or {}).get("id", ""),
                "campaign_meta_json": json.dumps({
                    k: meta[k] for k in (
                        "comment_keyword", "source_url", "dm_message", "dm_button_title",
                        "public_replies", "public_reply", "follow_required",
                        "opening_dm_enabled", "opening_dm_text", "opening_dm_button",
                        "opening_dm_fallback_minutes", "auto_live_threshold", "click_tracking_enabled", "revenue_per_click",
                    ) if k in meta
                }) if any(k in meta for k in ("comment_keyword", "source_url")) else "",
                "status": status,
                "scheduled_for": sched, "max_retries": user_max_retries(uid),
            })
        except sqlite3.IntegrityError:
            log.info("Skipping already-registered Drive source %s for user %s", source_key, uid)
            continue
        try:
            created_job = db.get_job(job_id)
            if created_job:
                analytics_service.sync_from_job(created_job, extra_meta=meta)
                youtube_analytics_service.sync_from_job(created_job, extra_meta=meta)
        except Exception as an_exc:
            log.warning("Analytics sync on Drive ingest warning (%s): %s", job_id, an_exc)

        if status == "queued":
            spawn_job(job_id)
        elif status == "pending_approval":
            owner = db.get_user_by_id(uid)
            if owner:
                _get_gmail().send_approval_request(
                    owner["email"], owner["name"], yt_title, f"{get_global_base_url()}/dashboard?tab=jobs"
                )
        queued.append(job_id)
    if swept:
        db.log_event("drive.auto_deleted", f"Auto-cleaned {len(swept)} already-uploaded Drive file(s): {', '.join(swept[:6])}", user_id=uid)
    if queued:
        db.log_event("drive.synced", f"Queued {len(queued)} clip(s) from Drive folder {folder_id}", user_id=uid)
    return queued


_last_poll_by_user: Dict[int, float] = {}
_last_storage_cleanup_ts: float = 0.0
_last_ig_insights_sync_ts: float = 0.0


def _background_scheduler():
    global _last_storage_cleanup_ts, _last_ig_insights_sync_ts
    while True:
        try:
            for j in db.due_scheduled_jobs():
                db.update_job(j["job_id"], status="queued")
                spawn_job(j["job_id"])
            now = time.time()
            if now - _last_storage_cleanup_ts >= 1800:
                _last_storage_cleanup_ts = now
                storage_cleaner.run_maintenance()

            run_ig_window_sync = (now - _last_ig_insights_sync_ts >= 1800)
            if run_ig_window_sync:
                _last_ig_insights_sync_ts = now

            for u in db.list_users_admin():
                if not (u["is_active"] and u["is_verified"]):
                    continue
                uid = int(u["id"])
                try:
                    maybe_run_scheduled_fetch(uid, db, get_user_uploaders, DATA_DIR)
                except Exception as fexc:
                    log.warning("Auto-fetch scheduler error (uid=%s): %s", uid, fexc)

                if run_ig_window_sync:
                    try:
                        up = get_user_uploaders(uid)
                        if analytics_service.has_ig_credentials(uid, up):
                            analytics_service.sync_instagram_insights(uid, up, only_due_windows=True)
                        if up.youtube_ready:
                            youtube_analytics_service.sync_youtube_stats(uid, up, only_due_windows=True)
                    except Exception as iexc:
                        log.warning("Auto IG Insights sync error (uid=%s): %s", uid, iexc)
                    try:
                        growth_service.run_periodic_checks(uid)
                    except Exception as gexc:
                        log.warning("Growth periodic checks error (uid=%s): %s", uid, gexc)

                if not user_auto_poll(uid):
                    continue
                interval = user_poll_sec(uid)
                if now - _last_poll_by_user.get(uid, 0.0) >= interval:
                    _last_poll_by_user[uid] = now
                    try:
                        scan_drive_folder_for_user(uid)
                    except Exception as exc:
                        log.warning("Auto-poll Drive error (uid=%s): %s", uid, exc)
        except Exception as exc:
            log.warning("Scheduler tick error: %s", exc)
        time.sleep(20)
