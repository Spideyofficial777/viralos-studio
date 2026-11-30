"""Standalone 1080p Raw Clip Fetcher runner for GitHub Actions (100% Free Cloud Cron).

Improvements:
- Normalizes YT_COOKIES_TXT while strictly preserving #HttpOnly_ authentication lines.
- Pre-checks existing files in Google Drive 'Raw Clips' folder + persistent SQLite cache
  so GitHub Actions NEVER fetches duplicate clips across ephemeral runs.
"""
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ViralOS.server.services.db import Database
from ViralOS.server.services.uploaders import CloudUploaders
from ViralOS.server.fetcher.routes import _normalize_netscape_cookies
from ViralOS.server.fetcher.engine import (
    DEFAULT_RAW_CLIPS_FOLDER_ID,
    run_batch_fetch_for_user,
)

VID_RE = re.compile(r"_([A-Za-z0-9_-]{11})\.mp4$")


def _seed_existing_drive_clips(db: Database, uid: int, up: CloudUploaders, raw_folder_id: str):
    """Ensure any video already present in Google Drive Raw Clips is marked fetched."""
    try:
        files = up.list_drive_files(raw_folder_id)
        seeded = 0
        for f in files:
            name = f.get("name") or ""
            m = VID_RE.search(name)
            if not m:
                continue
            vid = m.group(1)
            # Check if we already logged this video_id
            existing = db.list_fetched_segments(user_id=uid, limit=200)
            if not any(x.get("video_id") == vid and x.get("drive_filename") == name for x in existing):
                db.record_fetched_segment(
                    uid, vid, "DriveExisting", name, 0, 52, f.get("id", ""), name, status="done", error=""
                )
                seeded += 1
        if seeded:
            print(f"[INFO] Seeded {seeded} existing clip(s) from Google Drive Raw Clips to prevent duplicates.")
    except Exception as exc:
        print(f"[WARN] Could not pre-scan Raw Clips folder: {exc}")


def main() -> int:
    data_dir = Path(os.getenv("DATA_DIR", ".gh_fetcher_cache"))
    try:
        return _run(data_dir)
    finally:
        # actions/cache saves DATA_DIR after this step; never leave YouTube session cookies in it.
        (data_dir / "yt_cookies_1.txt").unlink(missing_ok=True)


def _run(data_dir: Path) -> int:
    data_dir.mkdir(parents=True, exist_ok=True)

    drive_client_id = (os.getenv("DRIVE_CLIENT_ID") or "").strip()
    drive_client_secret = (os.getenv("DRIVE_CLIENT_SECRET") or "").strip()
    drive_refresh_token = (os.getenv("DRIVE_REFRESH_TOKEN") or "").strip()
    raw_folder_id = (os.getenv("RAW_CLIPS_FOLDER_ID") or DEFAULT_RAW_CLIPS_FOLDER_ID).strip()
    # An empty value means "all games" (manual run with blank filter); only an unset variable falls back to GTA 6.
    keyword_env = os.getenv("FETCH_KEYWORD_FILTER")
    keyword_filter = "GTA 6" if keyword_env is None else keyword_env.strip()
    try:
        daily_count = int(os.getenv("FETCH_DAILY_COUNT") or "3")
    except ValueError:
        print("[WARN] FETCH_DAILY_COUNT is not a number; using 3.")
        daily_count = 3
    cookies_txt = (os.getenv("YT_COOKIES_TXT") or "").strip()

    if not (drive_client_id and drive_client_secret and drive_refresh_token):
        print("[ERROR] Set DRIVE_CLIENT_ID, DRIVE_CLIENT_SECRET, and DRIVE_REFRESH_TOKEN in GitHub Secrets.")
        return 1

    db = Database(data_dir / "gh_fetcher.db")
    uid = 1
    db.set_setting(uid, "raw_clips_folder_id", raw_folder_id)
    db.set_setting(uid, "fetch_keyword_filter", keyword_filter)
    db.set_setting(uid, "fetch_daily_count", str(daily_count))

    if cookies_txt:
        norm = _normalize_netscape_cookies(cookies_txt)
        (data_dir / f"yt_cookies_{uid}.txt").write_text(norm, encoding="utf-8")
        print(f"[INFO] Loaded {max(0, len(norm.splitlines()) - 1)} normalized YouTube cookie entries (including #HttpOnly_).")

    up = CloudUploaders(
        creds={
            "drive_client_id": drive_client_id,
            "drive_client_secret": drive_client_secret,
            "drive_refresh_token": drive_refresh_token,
        },
        allow_env_fallback=True,
    )
    _seed_existing_drive_clips(db, uid, up, raw_folder_id)

    res = run_batch_fetch_for_user(db, uid, lambda _u: up, data_dir, count_override=daily_count)
    print("Result:", res)
    return 0 if res.get("ok") and res.get("fetched") else 1


if __name__ == "__main__":
    raise SystemExit(main())
