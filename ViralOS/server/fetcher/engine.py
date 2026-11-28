"""Zero-storage 1080p YouTube segment fetcher that streams clips directly into Google Drive.

Designed specifically for low-storage hosts like bot-hosting.net:
- Never downloads full multi-hour livestreams to disk.
- Discovers latest videos via `yt-dlp --flat-playlist --dump-single-json` (0 MB video data).
- Downloads ONLY a single 50-55s 1080p section (`--download-sections`) to a temporary file (<25 MB),
  immediately stream-uploads it + companion `.meta.json` to Google Drive's `Raw Clips` folder,
  and deletes the temporary file in a `finally:` block (0 MB retained on server).
"""
from datetime import datetime, timezone, timedelta
import json
import logging
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("viralos.fetcher")

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_RAW_CLIPS_FOLDER_ID = "1g1skRUFKv1rGNFBa0F1pJXQyFaw4hkkR"

DEFAULT_CREATORS: List[Dict[str, Any]] = [
    {"name": "Techno Gamerz", "url": "https://www.youtube.com/@TechnoGamerzOfficial/videos", "enabled": True},
    {"name": "BeastBoyShub", "url": "https://www.youtube.com/@BeastBoyShub/videos", "enabled": True},
    {"name": "Shreeman Legend Live", "url": "https://www.youtube.com/@shreemanlegendlive/streams", "enabled": True},
    {"name": "CarryisLive", "url": "https://www.youtube.com/@CarryisLive/streams", "enabled": True},
    {"name": "Live Insaan", "url": "https://www.youtube.com/@LiveInsaan/videos", "enabled": True},
    {"name": "Mythpat", "url": "https://www.youtube.com/@Mythpat/videos", "enabled": True},
]

_running_locks: Dict[int, bool] = {}
_lock_guard = threading.Lock()


def is_fetch_running(uid: int) -> bool:
    with _lock_guard:
        return bool(_running_locks.get(uid, False))


def _set_running(uid: int, val: bool):
    with _lock_guard:
        _running_locks[uid] = val


def get_fetcher_config(db, uid: int, data_dir: Path) -> Dict[str, Any]:
    raw_creators = db.get_setting(uid, "fetch_creators_json", "")
    try:
        creators = json.loads(raw_creators) if raw_creators else list(DEFAULT_CREATORS)
        if not isinstance(creators, list) or not creators:
            creators = list(DEFAULT_CREATORS)
    except Exception:
        creators = list(DEFAULT_CREATORS)

    cookies_path = data_dir / f"yt_cookies_{uid}.txt"
    return {
        "auto_fetch_enabled": db.get_setting(uid, "auto_fetch_enabled", "true").lower() == "true",
        "raw_clips_folder_id": db.get_setting(uid, "raw_clips_folder_id", DEFAULT_RAW_CLIPS_FOLDER_ID) or DEFAULT_RAW_CLIPS_FOLDER_ID,
        "fetch_daily_count": max(1, min(6, int(db.get_setting(uid, "fetch_daily_count", "3") or 3))),
        "fetch_clip_seconds": max(35, min(60, int(db.get_setting(uid, "fetch_clip_seconds", "52") or 52))),
        "fetch_keyword_filter": db.get_setting(uid, "fetch_keyword_filter", "GTA 6"),
        "fetch_morning_hour_ist": int(db.get_setting(uid, "fetch_morning_hour_ist", "5") or 5),
        "fetch_evening_hour_ist": int(db.get_setting(uid, "fetch_evening_hour_ist", "18") or 18),
        "creators": creators,
        "has_cookies": cookies_path.exists() and cookies_path.stat().st_size > 20,
        "running": is_fetch_running(uid),
    }


def _ytdlp_base_cmd(cookies_path: Optional[Path], client: str = "android_vr") -> List[str]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-progress", "--retries", "3",
        "--extractor-args", f"youtube:player_client={client}",
    ]
    if shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    # Note: android_vr does not accept cookies (passing cookies forces yt-dlp to skip android_vr!)
    if client != "android_vr" and cookies_path and cookies_path.exists() and cookies_path.stat().st_size > 20:
        cmd += ["--cookies", str(cookies_path)]
    return cmd


def _fmt_hhmmss(sec: int) -> str:
    sec = max(0, int(sec))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _parse_start_time(raw: str) -> Optional[int]:
    txt = (raw or "").strip()
    if not txt:
        return None
    if txt.isdigit():
        return int(txt)
    parts = txt.split(":")
    try:
        nums = [int(p) for p in parts]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
    except ValueError:
        return None
    return None


def _slug(text: str, max_len: int = 34) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "clip").lower()).strip("_")
    return (s[:max_len].strip("_") or "clip")


def _discover_channel_videos(channel_url: str, cookies_path: Optional[Path], limit: int = 8) -> List[Dict[str, Any]]:
    """Fetch only lightweight JSON metadata (0 MB video download)."""
    cmd = _ytdlp_base_cmd(cookies_path) + [
        "--flat-playlist",
        "--playlist-end", str(limit),
        "--dump-single-json",
        channel_url,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or "Failed to fetch channel playlist")[-300:])
    data = json.loads(r.stdout)
    entries = data.get("entries") or ([data] if data.get("id") else [])
    out = []
    for e in entries:
        if not e or not e.get("id"):
            continue
        dur = int(e.get("duration") or 0)
        # Skip Shorts (< 90s) or active live streams with unknown/0 duration if not VOD
        if dur and dur < 90:
            continue
        vid = e["id"]
        out.append({
            "id": vid,
            "title": e.get("title") or vid,
            "duration": dur,
            "url": e.get("url") if str(e.get("url") or "").startswith("http") else f"https://www.youtube.com/watch?v={vid}",
        })
    return out


def _probe_single_video(url: str, cookies_path: Optional[Path]) -> Dict[str, Any]:
    cmd = _ytdlp_base_cmd(cookies_path) + ["--no-playlist", "--dump-single-json", url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError((r.stderr or "Could not inspect video metadata")[-300:])
    data = json.loads(r.stdout)
    vid = data.get("id") or secrets.token_hex(5)
    return {
        "id": vid,
        "title": data.get("title") or vid,
        "channel": data.get("channel") or data.get("uploader") or "Creator",
        "duration": int(data.get("duration") or 0),
        "url": f"https://www.youtube.com/watch?v={vid}",
    }


def _pick_unfetched_window(db, uid: int, video_id: str, duration: int, clip_sec: int) -> Optional[int]:
    """Pick a fresh, un-fetched 1080p window skipping stream intros (zero duplicate)."""
    if duration <= 0:
        # Unknown duration fallback: try safe mid-early anchors
        candidates = [300, 720, 1200, 1800]
    elif duration < clip_sec + 25:
        candidates = [5]
    else:
        max_start = max(15, duration - clip_sec - 15)
        anchors = [
            int(duration * 0.16),
            int(duration * 0.34),
            int(duration * 0.52),
            int(duration * 0.70),
            int(duration * 0.84),
        ]
        # Skip first 3 minutes on long livestreams (>20 min) to avoid "Starting Soon" screens
        min_start = 240 if duration >= 1200 else 25
        candidates = [max(min_start, min(max_start, a)) for a in anchors]

    for start_s in candidates:
        if not db.has_fetched_segment(uid, video_id, start_s, tolerance_sec=90):
            return start_s
    return None


def fetch_segment_direct_to_drive(
    db,
    uid: int,
    user_up,
    data_dir: Path,
    video_url: str,
    creator_name: str,
    raw_folder_id: str,
    start_sec: Optional[int] = None,
    clip_sec: int = 52,
    video_id_hint: str = "",
    title_hint: str = "",
    duration_hint: int = 0,
) -> Dict[str, Any]:
    """Cut ONLY a ~52s 1080p segment into a temp file, stream-upload to Drive, and delete temp immediately."""
    cookies_path = data_dir / f"yt_cookies_{uid}.txt"
    if not video_id_hint or not title_hint or duration_hint <= 0:
        meta = _probe_single_video(video_url, cookies_path)
        video_id = meta["id"]
        title = title_hint or meta["title"]
        creator = creator_name or meta["channel"]
        duration = meta["duration"]
        canonical_url = meta["url"]
    else:
        video_id = video_id_hint
        title = title_hint
        creator = creator_name or "Creator"
        duration = duration_hint
        canonical_url = video_url

    if start_sec is None:
        picked = _pick_unfetched_window(db, uid, video_id, duration, clip_sec)
        if picked is None:
            raise RuntimeError(f"All highlight windows already fetched for '{title}' (Zero-Duplicate Guard).")
        start_sec = picked
    else:
        if db.has_fetched_segment(uid, video_id, start_sec, tolerance_sec=45):
            raise RuntimeError(f"Segment around {_fmt_hhmmss(start_sec)} was already fetched (Zero-Duplicate Guard).")

    end_sec = start_sec + clip_sec
    if duration > 0 and end_sec > duration - 2:
        end_sec = max(start_sec + 25, duration - 2)

    section_arg = f"*{_fmt_hhmmss(start_sec)}-{_fmt_hhmmss(end_sec)}"
    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M")
    base_name = f"raw_{stamp}_{_slug(creator, 16)}_{_slug(title, 26)}_{video_id}"

    tmp_dir = Path(tempfile.mkdtemp(prefix="vos_fetch_"))
    tmp_mp4 = tmp_dir / f"{base_name}.mp4"
    try:
        dl_tail = [
            "--no-playlist",
            "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
            "--download-sections", section_arg,
            "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4",
            "-o", str(tmp_mp4),
            canonical_url,
        ]
        # 1) Try cookieless android_vr first (bypasses datacenter bot-check cleanly!)
        r = subprocess.run(_ytdlp_base_cmd(None, client="android_vr") + dl_tail, capture_output=True, text=True, timeout=240, check=False)
        # 2) Fallback to tv/web_safari with cookies if android_vr fails
        if r.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size < 100_000:
            r = subprocess.run(_ytdlp_base_cmd(cookies_path, client="tv,web_safari,default") + dl_tail, capture_output=True, text=True, timeout=240, check=False)
        if r.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size < 100_000:
            err = (r.stderr or r.stdout or "yt-dlp failed to cut segment")[-350:]
            db.record_fetched_segment(
                uid, video_id, creator, title, start_sec, end_sec, "", f"{base_name}.mp4", status="failed", error=err
            )
            raise RuntimeError(err)

        file_mb = round(tmp_mp4.stat().st_size / (1024 * 1024), 2)
        uploaded = user_up.upload_to_drive(tmp_mp4, raw_folder_id, f"{base_name}.mp4", mime_type="video/mp4")
        drive_id = uploaded.get("id", "")

        # Upload tiny companion metadata JSON so Gemini knows exact creator, source URL, and segment window
        sidecar = {
            "video_id": video_id,
            "creator": creator,
            "title": title,
            "source_url": canonical_url,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "size_mb": file_mb,
            "drive_mp4_id": drive_id,
            "fetched_at_ist": datetime.now(IST).isoformat(),
        }
        try:
            user_up.upload_json_to_drive(sidecar, raw_folder_id, f"{base_name}.meta.json")
        except Exception as meta_exc:
            log.warning("Meta JSON upload skipped: %s", meta_exc)

        db.record_fetched_segment(
            uid, video_id, creator, title, start_sec, end_sec, drive_id, f"{base_name}.mp4", status="done", error=""
        )
        db.log_event(
            "fetcher.uploaded",
            f"[{creator}] {title} ({section_arg}, {file_mb} MB) -> Drive Raw Clips ({drive_id})",
            user_id=uid,
        )
        return {
            "ok": True,
            "creator": creator,
            "title": title,
            "video_id": video_id,
            "section": section_arg,
            "size_mb": file_mb,
            "drive_file_id": drive_id,
            "drive_url": f"https://drive.google.com/file/d/{drive_id}/view",
            "filename": f"{base_name}.mp4",
        }
    finally:
        # Strict Zero-Storage Cleanup: ALWAYS delete temporary files immediately!
        shutil.rmtree(tmp_dir, ignore_errors=True)


def run_batch_fetch_for_user(db, uid: int, get_user_uploaders: Callable, data_dir: Path, count_override: Optional[int] = None) -> Dict[str, Any]:
    if is_fetch_running(uid):
        return {"ok": False, "error": "A raw clip fetch is already running."}
    _set_running(uid, True)
    try:
        cfg = get_fetcher_config(db, uid, data_dir)
        raw_folder_id = cfg["raw_clips_folder_id"]
        user_up = get_user_uploaders(uid)
        if not user_up.drive_ready:
            raise RuntimeError("Connect your Google Drive account in Integrations first.")
        if not raw_folder_id:
            raise RuntimeError("Set your Google Drive Raw Clips Folder ID first.")

        target_count = count_override or cfg["fetch_daily_count"]
        clip_sec = cfg["fetch_clip_seconds"]
        kw_raw = (cfg["fetch_keyword_filter"] or "").strip()
        keywords = [k.strip().lower() for k in re.split(r"[,|]+", kw_raw) if k.strip()]

        creators = [c for c in cfg["creators"] if c.get("enabled", True) and (c.get("url") or "").strip()]
        if not creators:
            raise RuntimeError("Enable at least one creator channel in Raw Fetcher.")

        # Rotate starting creator each run so all creators get balanced coverage
        rot = int(db.get_setting(uid, "fetch_creator_cursor", "0") or 0) % len(creators)
        ordered = creators[rot:] + creators[:rot]
        db.set_setting(uid, "fetch_creator_cursor", str((rot + 1) % len(creators)))

        cookies_path = data_dir / f"yt_cookies_{uid}.txt"
        fetched: List[Dict[str, Any]] = []
        errors: List[str] = []

        for ch in ordered:
            if len(fetched) >= target_count:
                break
            cname = ch.get("name") or "Creator"
            curl = ch["url"].strip()
            try:
                vids = _discover_channel_videos(curl, cookies_path, limit=8)
                # Filter by phase keywords if configured (e.g., "GTA 6, GTA VI")
                if keywords:
                    matched = [v for v in vids if any(k in v["title"].lower() for k in keywords)]
                    if matched:
                        vids = matched
                    else:
                        continue
                for v in vids:
                    win = _pick_unfetched_window(db, uid, v["id"], v["duration"], clip_sec)
                    if win is None:
                        continue
                    res = fetch_segment_direct_to_drive(
                        db=db,
                        uid=uid,
                        user_up=user_up,
                        data_dir=data_dir,
                        video_url=v["url"],
                        creator_name=cname,
                        raw_folder_id=raw_folder_id,
                        start_sec=win,
                        clip_sec=clip_sec,
                        video_id_hint=v["id"],
                        title_hint=v["title"],
                        duration_hint=v["duration"],
                    )
                    fetched.append(res)
                    break  # 1 fresh clip per creator per batch for maximum variety!
            except Exception as exc:
                errors.append(f"{cname}: {str(exc)[:180]}")
                db.log_event("fetcher.error", f"{cname}: {str(exc)[:220]}", level="ERROR", user_id=uid)

        db.log_event(
            "fetcher.batch_done",
            f"Fetched {len(fetched)}/{target_count} fresh 1080p raw clips directly to Drive Raw Clips",
            user_id=uid,
        )
        return {"ok": True, "fetched": fetched, "errors": errors}
    except Exception as exc:
        db.log_event("fetcher.error", str(exc)[:240], level="ERROR", user_id=uid)
        return {"ok": False, "error": str(exc)}
    finally:
        _set_running(uid, False)


def maybe_run_scheduled_fetch(uid: int, db, get_user_uploaders: Callable, data_dir: Path):
    """Called periodically by ViralOS's background scheduler: triggers Morning & Evening auto-fetch once per slot."""
    if is_fetch_running(uid):
        return
    cfg = get_fetcher_config(db, uid, data_dir)
    if not cfg["auto_fetch_enabled"]:
        return

    now_ist = datetime.now(IST)
    today_key = now_ist.strftime("%Y-%m-%d")
    hour = now_ist.hour

    slot = None
    if cfg["fetch_morning_hour_ist"] <= hour < cfg["fetch_morning_hour_ist"] + 2:
        slot = f"{today_key}:morning"
    elif cfg["fetch_evening_hour_ist"] <= hour < cfg["fetch_evening_hour_ist"] + 2:
        slot = f"{today_key}:evening"

    if not slot:
        return
    if db.get_setting(uid, "last_auto_fetch_slot", "") == slot:
        return

    db.set_setting(uid, "last_auto_fetch_slot", slot)
    threading.Thread(
        target=run_batch_fetch_for_user,
        args=(db, uid, get_user_uploaders, data_dir),
        daemon=True,
    ).start()
