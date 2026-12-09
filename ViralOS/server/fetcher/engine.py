"""Zero-storage 1080p YouTube segment fetcher that streams clips directly into Google Drive.

Designed specifically for low-storage hosts like bot-hosting.net & GitHub Actions:
- Never downloads full multi-hour livestreams to disk.
- Discovers latest videos across BOTH /videos AND /streams tabs via `yt-dlp --flat-playlist --dump-single-json`.
- Randomly shuffles all enabled creators AND their matching videos on every run so every creator
  (Techno Gamerz, BeastBoyShub, Shreeman Legend Live, CarryisLive, Live Insaan, Mythpat) gets fair random picks.
- Downloads ONLY a single 50-55s 1080p section (`--download-sections`) to a temporary file (<25 MB),
  immediately stream-uploads it + companion `.meta.json` to Google Drive's `Raw Clips` folder,
  and deletes the temporary file in a `finally:` block (0 MB retained on server).
"""
from datetime import datetime, timezone, timedelta
import json
import logging
import random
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

GTA6_PHASE_END_IST = (2026, 12, 13)

DEFAULT_CREATORS: List[Dict[str, Any]] = [
    {"name": "Techno Gamerz", "url": "https://www.youtube.com/@TechnoGamerzOfficial", "enabled": True},
    {"name": "BeastBoyShub", "url": "https://www.youtube.com/@BeastBoyShub", "enabled": True},
    {"name": "Shreeman Legend Live", "url": "https://www.youtube.com/@shreemanlegendlive", "enabled": True},
    {"name": "CarryisLive", "url": "https://www.youtube.com/@CarryisLive", "enabled": True},
    {"name": "Live Insaan", "url": "https://www.youtube.com/@LiveInsaan", "enabled": True},
    {"name": "Mythpat", "url": "https://www.youtube.com/@Mythpat", "enabled": True},
    {"name": "Total Gaming", "url": "https://www.youtube.com/@TotalGaming093", "enabled": True},
]


def resolve_phase_keyword_filter(raw_filter: str, now: Optional[datetime] = None) -> str:
    """Resolve 'auto' to GTA 6 through 13 Dec 2026 (IST), then '' (all trending variety games)."""
    val = (raw_filter or "").strip()
    low = val.lower()
    if low in ("all", "none", "any", "*"):
        return ""
    if not val or low == "auto":
        cur = now.astimezone(IST) if now else datetime.now(IST)
        if (cur.year, cur.month, cur.day) <= GTA6_PHASE_END_IST:
            return "GTA 6"
        return ""
    return val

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


def _expand_keywords(kw_raw: str) -> List[str]:
    """Expand common game title aliases so e.g. 'GTA 6' also matches 'GTA VI', 'GTA6', 'Grand Theft Auto 6/VI'."""
    base = [k.strip().lower() for k in re.split(r"[,|]+", kw_raw or "") if k.strip()]
    expanded: List[str] = []
    for k in base:
        if k not in expanded:
            expanded.append(k)
        if k in ("gta 6", "gta vi", "gta6"):
            for alias in ("gta 6", "gta vi", "gta6", "grand theft auto 6", "grand theft auto vi"):
                if alias not in expanded:
                    expanded.append(alias)
    return expanded


def _ytdlp_base_cmd(cookies_path: Optional[Path], client: str = "tv,web_safari,default") -> List[str]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-progress", "--retries", "3",
        "--extractor-args", f"youtube:player_client={client}",
    ]
    if shutil.which("deno"):
        cmd += ["--js-runtimes", "deno"]
    elif shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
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


def _probe_downloaded_clip(mp4_path: Path) -> Dict[str, Any]:
    """Inspect downloaded clip resolution, duration, and audio presence via ffprobe."""
    info = {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": True}
    if not shutil.which("ffprobe"):
        return info
    cmd = [
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4_path)
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return info
    try:
        data = json.loads(r.stdout)
        streams = data.get("streams") or []
        v_streams = [s for s in streams if s.get("codec_type") == "video"]
        a_streams = [s for s in streams if s.get("codec_type") == "audio"]
        if v_streams:
            info["width"] = int(v_streams[0].get("width") or 0)
            info["height"] = int(v_streams[0].get("height") or 0)
        info["has_audio"] = bool(a_streams)
        dur = (data.get("format") or {}).get("duration")
        if dur is not None:
            info["duration_sec"] = round(float(dur), 2)
    except Exception:
        pass
    return info


def _discover_channel_videos(channel_url: str, cookies_path: Optional[Path], limit: int = 15) -> List[Dict[str, Any]]:
    """Fetch BOTH regular highlight videos (/videos) AND past livestreams (/streams) cleanly."""
    base = re.sub(r"/(videos|streams|shorts|live)/?$", "", channel_url.strip().rstrip("/"))
    tabs = [f"{base}/videos", f"{base}/streams"] if ("youtube.com/@" in base or "youtube.com/channel/" in base) else [channel_url]

    seen_ids = set()
    out: List[Dict[str, Any]] = []
    last_err = ""

    for tab_url in tabs:
        cmd = _ytdlp_base_cmd(cookies_path) + [
            "--flat-playlist",
            "--playlist-end", str(limit),
            "--dump-single-json",
            tab_url,
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45, check=False)
        if r.returncode != 0 or not r.stdout.strip():
            last_err = (r.stderr or "Failed to fetch channel playlist")[-300:]
            continue
        try:
            data = json.loads(r.stdout)
        except Exception:
            continue
        entries = data.get("entries") or ([data] if data.get("id") else [])
        for e in entries:
            if not e or not e.get("id"):
                continue
            vid = e["id"]
            if vid in seen_ids:
                continue
            dur = int(e.get("duration") or 0)
            # Skip Shorts (< 90s)
            if dur and dur < 90:
                continue
            # Skip currently active live broadcasts (only clip finished videos/VODs)
            if e.get("live_status") in ("is_live", "is_upcoming"):
                continue
            seen_ids.add(vid)
            out.append({
                "id": vid,
                "title": e.get("title") or vid,
                "duration": dur,
                "url": e.get("url") if str(e.get("url") or "").startswith("http") else f"https://www.youtube.com/watch?v={vid}",
            })

    if not out and last_err:
        raise RuntimeError(last_err)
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
    """Pick a random, fresh, un-fetched 1080p window skipping stream intros (zero duplicate)."""
    if duration <= 0:
        candidates = [300, 720, 1200, 1800]
    elif duration < clip_sec + 25:
        candidates = [5]
    else:
        max_start = max(15, duration - clip_sec - 15)
        anchors = [
            int(duration * 0.16),
            int(duration * 0.30),
            int(duration * 0.45),
            int(duration * 0.60),
            int(duration * 0.74),
            int(duration * 0.85),
        ]
        # Skip first 4 minutes on long livestreams (>20 min) to avoid "Starting Soon" screens
        min_start = 240 if duration >= 1200 else 25
        candidates = [max(min_start, min(max_start, a)) for a in anchors]

    random.shuffle(candidates)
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
            "-f", "bestvideo[height=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height=1080]+bestaudio/bestvideo[height>=720][height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height>=720][height<=1080]+bestaudio/best[height<=1080]",
            "--download-sections", section_arg,
            "--force-keyframes-at-cuts",
            "--merge-output-format", "mp4",
            "-o", str(tmp_mp4),
            canonical_url,
        ]
        # Prioritize authenticated tv/web_safari/default for true 1080p HD (with #HttpOnly_ cookies & Deno/Node EJS solver)
        r = subprocess.run(_ytdlp_base_cmd(cookies_path, client="tv,web_safari,default") + dl_tail, capture_output=True, text=True, timeout=240, check=False)
        if r.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size < 100_000:
            r = subprocess.run(_ytdlp_base_cmd(cookies_path, client="default") + dl_tail, capture_output=True, text=True, timeout=240, check=False)
        if r.returncode != 0 or not tmp_mp4.exists() or tmp_mp4.stat().st_size < 100_000:
            err = (r.stderr or r.stdout or "yt-dlp failed to cut segment")[-350:]
            db.record_fetched_segment(
                uid, video_id, creator, title, start_sec, end_sec, "", f"{base_name}.mp4", status="failed", error=err
            )
            raise RuntimeError(err)

        probe = _probe_downloaded_clip(tmp_mp4)
        if probe["height"] and probe["height"] < 720:
            raise RuntimeError(f"Low-res clip rejected ({probe['width']}x{probe['height']} < 720p).")
        if not probe["has_audio"]:
            raise RuntimeError("Audio-less clip rejected before Drive upload.")

        file_mb = round(tmp_mp4.stat().st_size / (1024 * 1024), 2)
        uploaded = user_up.upload_to_drive(tmp_mp4, raw_folder_id, f"{base_name}.mp4", mime_type="video/mp4")
        drive_id = uploaded.get("id", "")

        # Upload tiny companion metadata JSON with exact resolution, creator, source URL, and segment window
        sidecar = {
            "video_id": video_id,
            "creator": creator,
            "title": title,
            "source_url": canonical_url,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "width": probe["width"],
            "height": probe["height"],
            "duration_sec": probe["duration_sec"],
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
            "width": probe["width"],
            "height": probe["height"],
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
        kw_raw = resolve_phase_keyword_filter(cfg["fetch_keyword_filter"])
        keywords = _expand_keywords(kw_raw)

        creators = [c for c in cfg["creators"] if c.get("enabled", True) and (c.get("url") or "").strip()]
        if not creators:
            raise RuntimeError("Enable at least one creator channel in Raw Fetcher.")

        # True random shuffle on EVERY run across all enabled creators (including Total Gaming!)
        ordered = list(creators)
        random.shuffle(ordered)
        print(f"[INFO] Shuffled creator order for this run: {[c.get('name') for c in ordered]}")
        print(f"[INFO] Active keyword filter aliases: {keywords or ['ALL GAMES']}")

        cookies_path = data_dir / f"yt_cookies_{uid}.txt"
        fetched: List[Dict[str, Any]] = []
        errors: List[str] = []
        creator_pools: List[tuple[str, List[Dict[str, Any]]]] = []

        # Pass 1: 1 fresh clip per creator for maximum creator variety
        for ch in ordered:
            if len(fetched) >= target_count:
                break
            cname = ch.get("name") or "Creator"
            curl = ch["url"].strip()
            try:
                vids = _discover_channel_videos(curl, cookies_path, limit=18)
                if keywords:
                    matched = [v for v in vids if any(k in v["title"].lower() for k in keywords)]
                    if matched:
                        vids = matched
                    else:
                        print(f"[INFO] Skipping {cname}: 0 of {len(vids)} recent videos/streams matched {keywords}")
                        continue

                random.shuffle(vids)
                creator_pools.append((cname, vids))
                for v in vids:
                    win = _pick_unfetched_window(db, uid, v["id"], v["duration"], clip_sec)
                    if win is None:
                        continue
                    print(f"[INFO] Selected [{cname}] -> {v['title']} ({v['id']}) @ {_fmt_hhmmss(win)}")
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
                    break
            except Exception as exc:
                errors.append(f"{cname}: {str(exc)[:180]}")
                db.log_event("fetcher.error", f"{cname}: {str(exc)[:220]}", level="ERROR", user_id=uid)

        # Pass 2: If fewer than target_count clips were fetched, top up from remaining videos
        if len(fetched) < target_count and creator_pools:
            used_vids = {item.get("video_id") for item in fetched}
            for cname, vids in creator_pools:
                if len(fetched) >= target_count:
                    break
                for v in vids:
                    if len(fetched) >= target_count:
                        break
                    if v["id"] in used_vids:
                        continue
                    win = _pick_unfetched_window(db, uid, v["id"], v["duration"], clip_sec)
                    if win is None:
                        continue
                    try:
                        print(f"[INFO] Pass-2 Top-up [{cname}] -> {v['title']} ({v['id']}) @ {_fmt_hhmmss(win)}")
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
                        used_vids.add(v["id"])
                    except Exception as exc:
                        errors.append(f"{cname} (pass2): {str(exc)[:180]}")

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
