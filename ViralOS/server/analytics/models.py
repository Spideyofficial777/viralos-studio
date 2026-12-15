"""Analytics data schema, normalization, and auto-calculated growth metrics for ViralOS."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

IST = timezone(timedelta(hours=5, minutes=30))

CHANNEL_HANDLES = [
    "@spideyxtech",
    "@spidey_official_777",
    "@spideyxofficial777",
]

UPLOAD_SLOTS = ["6 PM IST", "3 AM", "3 PM", "Custom"]
CONTENT_PILLARS = ["Core Tech Repo", "General Viral AI", "BGMI News", "Gaming Clip"]
CATEGORIES = ["AI Tool", "GitHub Repo", "Update", "Esports", "Trick", "Guide"]
HOOK_TYPES = ["Shock", "Question", "Comparison", "Breaking", "Demo"]
COVER_STYLES = ["Nano Banana", "Code Render", "Hybrid", "Auto Frame"]
STATUSES = ["Queued", "Ready to Post", "Posted", "Failed"]

CSV_COLUMNS = [
    "video_id",
    "ig_media_id",
    "channel_handle",
    "episode_number",
    "title",
    "upload_date",
    "published_at",
    "upload_slot",
    "content_pillar",
    "category",
    "visual_theme",
    "hook_type",
    "cover_style",
    "comment_keyword",
    "pdf_guide_used",
    "status",
    "duration_sec",
    "source_url",
    "views",
    "unique_viewers",
    "likes",
    "comments",
    "shares",
    "saves",
    "follows_gained",
    "avg_watch_time_sec",
    "skip_rate_3s_pct",
    "non_follower_reach_pct",
    "share_rate_pct",
    "save_rate_pct",
    "comment_rate_pct",
    "engagement_rate_pct",
    "retention_pct",
    "viral_score",
    "last_synced_at",
    "notes",
]

THEME_CSV_COLUMNS = [
    "channel_handle",
    "visual_theme",
    "cover_style",
    "reels_count",
    "total_views",
    "avg_views",
    "avg_share_rate_pct",
    "avg_engagement_rate_pct",
    "avg_retention_pct",
    "avg_viral_score",
    "top_hook_type",
]


def safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return max(0, int(float(val)))
    except (TypeError, ValueError):
        return default


def safe_float(val: Any, default: Optional[float] = 0.0) -> Optional[float]:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def normalize_yes_no(val: Any) -> str:
    if isinstance(val, bool):
        return "Yes" if val else "No"
    s = str(val or "").strip().lower()
    if s in ("yes", "true", "1", "y", "on"):
        return "Yes"
    return "No"


def normalize_channel_handle(val: Any, fallback: str = "") -> str:
    raw = str(val or "").strip()
    if not raw:
        raw = str(fallback or "").strip()
    if not raw:
        return "@spideyxtech"
    if not raw.startswith("@"):
        raw = f"@{raw}"
    return raw


def map_job_status(job_status: str) -> str:
    st = (job_status or "").strip().lower()
    if st in ("done", "posted", "published"):
        return "Posted"
    if st in ("pending_approval", "awaiting_approval", "ready", "ready to post"):
        return "Ready to Post"
    if st in ("failed", "error", "rejected", "cancelled"):
        return "Failed"
    return "Queued"


def infer_upload_slot(ts: float = 0.0, explicit: str = "") -> str:
    cleaned = (explicit or "").strip()
    if cleaned:
        return cleaned
    if not ts or ts <= 0:
        return "Custom"
    try:
        dt = datetime.fromtimestamp(float(ts), tz=IST)
        h = dt.hour
        if 17 <= h <= 19:
            return "6 PM IST"
        if 2 <= h <= 4:
            return "3 AM"
        if 14 <= h <= 16:
            return "3 PM"
    except Exception:
        pass
    return "Custom"


def format_iso_date(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=IST).strftime("%Y-%m-%d")
    except Exception:
        return ""


def format_iso_datetime(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=IST).strftime("%Y-%m-%d %H:%M IST")
    except Exception:
        return ""


def extract_drive_analytics_meta(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read optional analytics fields from Drive .json sidecar metadata with safe defaults."""
    m = meta if isinstance(meta, dict) else {}
    out: Dict[str, Any] = {}
    if m.get("channel_handle"):
        out["channel_handle"] = normalize_channel_handle(m.get("channel_handle"))
    if m.get("episode_number") not in (None, ""):
        out["episode_number"] = str(m.get("episode_number")).strip()
    if m.get("content_pillar"):
        out["content_pillar"] = str(m.get("content_pillar")).strip()
    if m.get("category"):
        out["category"] = str(m.get("category")).strip()
    if m.get("visual_theme"):
        out["visual_theme"] = str(m.get("visual_theme")).strip()
    if m.get("hook_type"):
        out["hook_type"] = str(m.get("hook_type")).strip()
    if m.get("cover_style"):
        out["cover_style"] = str(m.get("cover_style")).strip()
    if m.get("comment_keyword"):
        out["comment_keyword"] = str(m.get("comment_keyword")).strip()
    if "pdf_guide_used" in m and m.get("pdf_guide_used") not in (None, ""):
        out["pdf_guide_used"] = normalize_yes_no(m.get("pdf_guide_used"))
    if m.get("upload_slot"):
        out["upload_slot"] = str(m.get("upload_slot")).strip()
    if m.get("source_url"):
        out["source_url"] = str(m.get("source_url")).strip()
    if m.get("duration_sec") not in (None, ""):
        out["duration_sec"] = max(0.0, safe_float(m.get("duration_sec"), 0.0) or 0.0)
    if m.get("notes"):
        out["notes"] = str(m.get("notes")).strip()
    return out


def compute_derived_metrics(record: Dict[str, Any]) -> Dict[str, Any]:
    """Compute auto-calculated growth ratios and 0-100 Viral Score on a video analytics record."""
    rec = dict(record)
    views = safe_int(rec.get("views"), 0)
    likes = safe_int(rec.get("likes"), 0)
    comments = safe_int(rec.get("comments"), 0)
    shares = safe_int(rec.get("shares"), 0)
    saves = safe_int(rec.get("saves"), 0)
    duration_sec = max(0.0, safe_float(rec.get("duration_sec"), 0.0) or 0.0)
    avg_watch_time_sec = max(0.0, safe_float(rec.get("avg_watch_time_sec"), 0.0) or 0.0)
    skip_rate_3s = safe_float(rec.get("skip_rate_3s_pct"), None)

    if views > 0:
        share_rate = round((shares / views) * 100.0, 2)
        save_rate = round((saves / views) * 100.0, 2)
        comment_rate = round((comments / views) * 100.0, 2)
        engagement_rate = round(((likes + comments + shares + saves) / views) * 100.0, 2)
    else:
        share_rate = 0.0
        save_rate = 0.0
        comment_rate = 0.0
        engagement_rate = 0.0

    if duration_sec > 0 and avg_watch_time_sec > 0:
        retention_pct = round(min(200.0, (avg_watch_time_sec / duration_sec) * 100.0), 2)
    else:
        retention_pct = 0.0

    # Viral Score (0-100): weighted indicator prioritizing Share Rate (35%),
    # Retention % (30%), Save Rate (20%), and Low 3s Skip Rate (15%).
    if views <= 0 and retention_pct <= 0 and skip_rate_3s is None:
        viral_score = 0.0
    else:
        share_component = min(100.0, (share_rate / 5.0) * 100.0)      # 5% share rate -> 100
        retention_component = min(100.0, (retention_pct / 80.0) * 100.0)  # 80% retention -> 100
        save_component = min(100.0, (save_rate / 4.0) * 100.0)        # 4% save rate -> 100
        if skip_rate_3s is not None:
            # 0% skip -> 100, 80%+ skip -> 0
            skip_component = max(0.0, min(100.0, 100.0 - (skip_rate_3s * 1.25)))
        else:
            # Fallback proxy when manual 3s skip rate hasn't been entered yet
            skip_component = min(100.0, (engagement_rate / 10.0) * 100.0)

        weighted = (
            0.35 * share_component
            + 0.30 * retention_component
            + 0.20 * save_component
            + 0.15 * skip_component
        )
        viral_score = round(max(0.0, min(100.0, weighted)), 1)

    rec["share_rate_pct"] = share_rate
    rec["save_rate_pct"] = save_rate
    rec["comment_rate_pct"] = comment_rate
    rec["engagement_rate_pct"] = engagement_rate
    rec["retention_pct"] = retention_pct
    rec["viral_score"] = viral_score
    return rec
