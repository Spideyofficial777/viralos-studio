"""Standalone 1080p Raw Clip Fetcher runner for GitHub Actions (100% Free Cloud Cron).

Improvements:
- Normalizes YT_COOKIES_TXT while strictly preserving #HttpOnly_ authentication lines.
- Pre-checks existing files in Google Drive 'Raw Clips' folder + persistent SQLite cache
  so GitHub Actions NEVER fetches duplicate clips across ephemeral runs.
- Smart phase switch: 'auto' filters GTA 6 through 13 Dec 2026 (IST), then automatically
  switches to all trending variety games from 14 Dec 2026 onward.
- Writes a clean Markdown run summary to $GITHUB_STEP_SUMMARY when running on GitHub Actions.
"""
from datetime import datetime
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import cfg
from ViralOS.server.services.db import Database
from ViralOS.server.services.uploaders import CloudUploaders
from ViralOS.server.fetcher.routes import _normalize_netscape_cookies
from ViralOS.server.fetcher.engine import (
    DEFAULT_RAW_CLIPS_FOLDER_ID,
    IST,
    resolve_phase_keyword_filter,
    run_batch_fetch_for_user,
)

VID_RE = re.compile(r"_([A-Za-z0-9_-]{11})\.mp4$")


def _seed_existing_drive_clips(db: Database, uid: int, up: CloudUploaders, raw_folder_id: str):
    """Ensure any video already present in Google Drive Raw Clips is marked fetched."""
    try:
        files = up.list_drive_files(raw_folder_id)
        existing_pairs = {
            (x.get("video_id"), x.get("drive_filename"))
            for x in db.list_fetched_segments(user_id=uid, limit=1000)
        }
        seeded = 0
        for f in files:
            name = f.get("name") or ""
            m = VID_RE.search(name)
            if not m:
                continue
            vid = m.group(1)
            if (vid, name) not in existing_pairs:
                db.record_fetched_segment(
                    uid, vid, "DriveExisting", name, 0, 52, f.get("id", ""), name, status="done", error=""
                )
                existing_pairs.add((vid, name))
                seeded += 1
        if seeded:
            print(f"[INFO] Seeded {seeded} existing clip(s) from Google Drive Raw Clips to prevent duplicates.")
    except Exception as exc:
        print(f"[WARN] Could not pre-scan Raw Clips folder: {exc}")


def _write_github_summary(res: dict, effective_kw: str, target_count: int):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        fetched = res.get("fetched") or []
        errors = res.get("errors") or []
        lines = [
            f"## Daily 1080p Raw Clips Fetcher ({datetime.now(IST).strftime('%d %b %Y %I:%M %p IST')})",
            f"- **Phase filter**: `{effective_kw or 'ALL GAMES (Variety)'}`",
            f"- **Fetched**: `{len(fetched)} / {target_count}`",
            "",
        ]
        if fetched:
            lines += [
                "| Creator | Title | Resolution | Section | Size | Drive |",
                "|---|---|---|---|---|---|",
            ]
            for item in fetched:
                res_label = f"{item.get('width', '?')}x{item.get('height', '?')}"
                title_clean = str(item.get("title", "")).replace("|", " ")[:60]
                lines.append(
                    f"| {item.get('creator', '')} | {title_clean} | {res_label} | "
                    f"`{item.get('section', '')}` | {item.get('size_mb', 0)} MB | "
                    f"[Open]({item.get('drive_url', '')}) |"
                )
            lines.append("")
        if errors:
            lines.append("### Warnings / Skipped Creators")
            for err in errors:
                lines.append(f"- {err}")
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception as exc:
        print(f"[WARN] Could not write GitHub Step Summary: {exc}")


def main() -> int:
    data_dir = Path(cfg.str("DATA_DIR", ".gh_fetcher_cache"))
    data_dir.mkdir(parents=True, exist_ok=True)

    drive_client_id = cfg.DRIVE_CLIENT_ID
    drive_client_secret = cfg.DRIVE_CLIENT_SECRET
    drive_refresh_token = cfg.DRIVE_REFRESH_TOKEN
    raw_folder_id = cfg.RAW_CLIPS_FOLDER_ID or DEFAULT_RAW_CLIPS_FOLDER_ID
    raw_keyword_filter = cfg.str("FETCH_KEYWORD_FILTER", "auto")
    effective_keyword_filter = resolve_phase_keyword_filter(raw_keyword_filter)
    daily_count = cfg.FETCH_DAILY_COUNT
    cookies_txt = cfg.YT_COOKIES_TXT

    if not (drive_client_id and drive_client_secret and drive_refresh_token):
        print("[ERROR] Set DRIVE_CLIENT_ID, DRIVE_CLIENT_SECRET, and DRIVE_REFRESH_TOKEN in GitHub Secrets.")
        return 1

    print(f"[INFO] Effective keyword filter: '{effective_keyword_filter or 'ALL GAMES'}' (raw='{raw_keyword_filter}')")

    db = Database(data_dir / "gh_fetcher.db")
    uid = 1
    db.set_setting(uid, "raw_clips_folder_id", raw_folder_id)
    db.set_setting(uid, "fetch_keyword_filter", effective_keyword_filter)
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
    _write_github_summary(res, effective_keyword_filter, daily_count)
    print("Result:", res)
    return 0 if res.get("ok") and res.get("fetched") else 1


if __name__ == "__main__":
    raise SystemExit(main())
