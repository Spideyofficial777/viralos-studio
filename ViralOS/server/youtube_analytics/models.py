"""YouTube Shorts analytics schema, helpers, and auto-calculated growth metrics."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

from ViralOS.server.analytics.models import (
    CATEGORIES,
    CHANNEL_HANDLES,
    CONTENT_PILLARS,
    HOOK_TYPES,
    STATUSES,
    UPLOAD_SLOTS,
    format_iso_date,
    format_iso_datetime,
    infer_upload_slot,
    map_job_status,
    normalize_channel_handle,
    safe_float,
    safe_int,
)

THUMBNAIL_STYLES = ["Auto Frame", "High-Contrast Text", "Code Render", "Nano Banana", "Hybrid"]

YT_CSV_COLUMNS = [
    "video_id",
    "yt_video_id",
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
    "thumbnail_style",
    "privacy",
    "status",
    "duration_sec",
    "youtube_url",
    "views",
    "likes",
    "comments",
    "shares",
    "subscribers_gained",
    "avg_view_duration_sec",
    "stayed_to_watch_pct",
    "impressions",
    "ctr_pct",
    "like_rate_pct",
    "comment_rate_pct",
    "share_rate_pct",
    "engagement_rate_pct",
    "avg_percentage_viewed",
    "subs_per_1k_views",
    "yt_viral_score",
    "last_synced_at",
    "notes",
]

YT_THEME_CSV_COLUMNS = [
    "channel_handle",
    "visual_theme",
    "thumbnail_style",
    "shorts_count",
    "total_views",
    "avg_views",
    "avg_percentage_viewed",
    "avg_stayed_to_watch_pct",
    "avg_engagement_rate_pct",
    "total_subscribers_gained",
    "avg_yt_viral_score",
    "top_hook_type",
]


def extract_yt_video_id(url_or_id: str) -> str:
    """Extract 11-char YouTube video ID from Shorts URL, watch URL, youtu.be URL, or raw ID."""
    raw = (url_or_id or "").strip()
    if not raw:
        return ""
    patterns = (
        r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
        r"youtube\.com/watch\?[^#]*v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
        r"^([A-Za-z0-9_-]{11})$",
    )
    for pat in patterns:
        m = re.search(pat, raw)
        if m:
            return m.group(1)
    return ""


def parse_iso8601_duration(iso_dur: str) -> float:
    """Parse YouTube ISO-8601 duration (e.g., PT42S, PT1M5S) into seconds."""
    s = (iso_dur or "").strip().upper()
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", s)
    if not m:
        return 0.0
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return float(h * 3600 + mins * 60 + secs)


def extract_drive_yt_meta(meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Read optional YouTube analytics metadata from Drive .json sidecar or trigger payload."""
    m = meta if isinstance(meta, dict) else {}
    out: Dict[str, Any] = {}
    if m.get("yt_channel_handle") or m.get("channel_handle"):
        out["channel_handle"] = normalize_channel_handle(m.get("yt_channel_handle") or m.get("channel_handle"))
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
    if m.get("thumbnail_style") or m.get("cover_style"):
        out["thumbnail_style"] = str(m.get("thumbnail_style") or m.get("cover_style")).strip()
    if m.get("upload_slot"):
        out["upload_slot"] = str(m.get("upload_slot")).strip()
    if m.get("duration_sec") not in (None, ""):
        out["duration_sec"] = max(0.0, safe_float(m.get("duration_sec"), 0.0) or 0.0)
    if m.get("notes"):
        out["notes"] = str(m.get("notes")).strip()
    return out


def compute_yt_derived_metrics(record: Dict[str, Any]) -> Dict[str, Any]:
    """Compute auto-calculated YouTube Shorts growth metrics and 0-100 YT Viral Score."""
    rec = dict(record)
    views = safe_int(rec.get("views"), 0)
    likes = safe_int(rec.get("likes"), 0)
    comments = safe_int(rec.get("comments"), 0)
    shares = safe_int(rec.get("shares"), 0)
    subs = safe_int(rec.get("subscribers_gained"), 0)
    duration_sec = max(0.0, safe_float(rec.get("duration_sec"), 0.0) or 0.0)
    avg_dur = max(0.0, safe_float(rec.get("avg_view_duration_sec"), 0.0) or 0.0)
    stayed = safe_float(rec.get("stayed_to_watch_pct"), None)

    if views > 0:
        like_rate = round((likes / views) * 100.0, 2)
        comment_rate = round((comments / views) * 100.0, 2)
        share_rate = round((shares / views) * 100.0, 2)
        engagement_rate = round(((likes + comments + shares) / views) * 100.0, 2)
        subs_per_1k = round((subs / views) * 1000.0, 2)
    else:
        like_rate = 0.0
        comment_rate = 0.0
        share_rate = 0.0
        engagement_rate = 0.0
        subs_per_1k = 0.0

    if duration_sec > 0 and avg_dur > 0:
        avg_pct_viewed = round(min(200.0, (avg_dur / duration_sec) * 100.0), 2)
    else:
        avg_pct_viewed = 0.0

    # YT Viral Score (0-100): Avg % Viewed (35%), Stayed-to-Watch % (30%),
    # Engagement Rate (20%), Subs per 1K Views (15%).
    if views <= 0 and avg_pct_viewed <= 0 and stayed is None:
        yt_viral_score = 0.0
    else:
        apv_component = min(100.0, (avg_pct_viewed / 90.0) * 100.0)     # 90%+ APV -> 100
        if stayed is not None:
            stayed_component = min(100.0, (stayed / 80.0) * 100.0)      # 80%+ stayed -> 100
        else:
            stayed_component = min(100.0, (engagement_rate / 8.0) * 100.0)
        eng_component = min(100.0, (engagement_rate / 8.0) * 100.0)     # 8%+ engagement -> 100
        subs_component = min(100.0, (subs_per_1k / 10.0) * 100.0)       # 10+ subs/1K -> 100

        weighted = (
            0.35 * apv_component
            + 0.30 * stayed_component
            + 0.20 * eng_component
            + 0.15 * subs_component
        )
        yt_viral_score = round(max(0.0, min(100.0, weighted)), 1)

    rec["like_rate_pct"] = like_rate
    rec["comment_rate_pct"] = comment_rate
    rec["share_rate_pct"] = share_rate
    rec["engagement_rate_pct"] = engagement_rate
    rec["avg_percentage_viewed"] = avg_pct_viewed
    rec["subs_per_1k_views"] = subs_per_1k
    rec["yt_viral_score"] = yt_viral_score
    return rec


__all__ = [
    "CATEGORIES",
    "CHANNEL_HANDLES",
    "CONTENT_PILLARS",
    "HOOK_TYPES",
    "STATUSES",
    "THUMBNAIL_STYLES",
    "UPLOAD_SLOTS",
    "YT_CSV_COLUMNS",
    "YT_THEME_CSV_COLUMNS",
    "compute_yt_derived_metrics",
    "extract_drive_yt_meta",
    "extract_yt_video_id",
    "format_iso_date",
    "format_iso_datetime",
    "infer_upload_slot",
    "map_job_status",
    "normalize_channel_handle",
    "parse_iso8601_duration",
    "safe_float",
    "safe_int",
]
