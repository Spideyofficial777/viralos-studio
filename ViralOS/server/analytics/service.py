"""Analytics persistence, auto-sync, Instagram Insights integration, and AI-ready exports."""
from __future__ import annotations

import csv
import io
import json
import secrets
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from ViralOS.server.analytics.models import (
    CATEGORIES,
    CHANNEL_HANDLES,
    CONTENT_PILLARS,
    COVER_STYLES,
    CSV_COLUMNS,
    HOOK_TYPES,
    STATUSES,
    THEME_CSV_COLUMNS,
    UPLOAD_SLOTS,
    compute_derived_metrics,
    extract_drive_analytics_meta,
    format_iso_date,
    format_iso_datetime,
    infer_upload_slot,
    map_job_status,
    normalize_channel_handle,
    normalize_yes_no,
    safe_float,
    safe_int,
)

# Refresh windows post-publish (in seconds): 1h, 6h, 24h, 72h, 7d
AUTO_REFRESH_WINDOWS = (
    ("1h", 3600),
    ("6h", 6 * 3600),
    ("24h", 24 * 3600),
    ("72h", 72 * 3600),
    ("7d", 7 * 24 * 3600),
)


class AnalyticsService:
    """Self-contained SQLite-backed Analytics engine for ViralOS Studio."""

    def __init__(self, db_path: Path, ig_store: Any = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ig_store = ig_store
        self.init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self):
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS video_analytics (
                    video_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    job_id TEXT DEFAULT '',
                    ig_media_id TEXT DEFAULT '',
                    channel_handle TEXT DEFAULT '',
                    episode_number TEXT DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    upload_date TEXT DEFAULT '',
                    published_at TEXT DEFAULT '',
                    published_ts REAL DEFAULT 0,
                    upload_slot TEXT DEFAULT 'Custom',
                    content_pillar TEXT DEFAULT 'Core Tech Repo',
                    category TEXT DEFAULT 'AI Tool',
                    visual_theme TEXT DEFAULT 'Default',
                    hook_type TEXT DEFAULT 'Demo',
                    cover_style TEXT DEFAULT 'Auto Frame',
                    comment_keyword TEXT DEFAULT '',
                    pdf_guide_used TEXT DEFAULT 'No',
                    status TEXT DEFAULT 'Queued',
                    duration_sec REAL DEFAULT 0,
                    source_url TEXT DEFAULT '',
                    views INTEGER DEFAULT 0,
                    unique_viewers INTEGER DEFAULT 0,
                    likes INTEGER DEFAULT 0,
                    comments INTEGER DEFAULT 0,
                    shares INTEGER DEFAULT 0,
                    saves INTEGER DEFAULT 0,
                    follows_gained INTEGER DEFAULT 0,
                    avg_watch_time_sec REAL DEFAULT 0,
                    skip_rate_3s_pct REAL DEFAULT NULL,
                    non_follower_reach_pct REAL DEFAULT NULL,
                    last_synced_at TEXT DEFAULT '',
                    sync_checkpoints_json TEXT DEFAULT '[]',
                    notes TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_va_user_id ON video_analytics(user_id);
                CREATE INDEX IF NOT EXISTS idx_va_channel ON video_analytics(user_id, channel_handle);
                CREATE INDEX IF NOT EXISTS idx_va_status ON video_analytics(user_id, status);
                """
            )

    def _row_to_dict(self, row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        d = dict(row)
        try:
            d["sync_checkpoints"] = json.loads(d.get("sync_checkpoints_json") or "[]")
        except Exception:
            d["sync_checkpoints"] = []
        return compute_derived_metrics(d)

    def get_connected_ig_accounts(self, user_id: int) -> List[Dict[str, Any]]:
        """Return active OAuth-connected Instagram accounts for this specific user_id."""
        accounts: List[Dict[str, Any]] = []
        try:
            with self._conn() as conn:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='ig_accounts'"
                ).fetchone()
                if tbl:
                    rows = conn.execute(
                        """
                        SELECT instagram_id, username, name, profile_picture_url
                        FROM ig_accounts
                        WHERE user_id=? AND is_active=1
                        ORDER BY updated_at DESC
                        """,
                        (user_id,),
                    ).fetchall()
                    for r in rows:
                        uname = (r["username"] or "").strip()
                        handle = normalize_channel_handle(uname) if uname else ""
                        accounts.append({
                            "instagram_id": str(r["instagram_id"] or ""),
                            "username": uname,
                            "handle": handle,
                            "name": (r["name"] or "").strip(),
                            "profile_picture_url": (r["profile_picture_url"] or "").strip(),
                        })
        except Exception:
            pass
        return accounts

    def _default_channel_for_user(self, user_id: int) -> str:
        """Resolve default channel_handle strictly from THIS user's OAuth-connected IG account or settings."""
        connected = self.get_connected_ig_accounts(user_id)
        for acc in connected:
            if acc.get("handle"):
                return acc["handle"]
        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT value FROM user_settings WHERE user_id=? AND key IN ('ig_username', 'default_channel_handle') ORDER BY key DESC",
                    (user_id,),
                ).fetchone()
                if row and (row["value"] or "").strip():
                    return normalize_channel_handle(row["value"])
                urow = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
                if urow and (urow["username"] or "").strip():
                    return normalize_channel_handle(urow["username"])
        except Exception:
            pass
        return ""

    def migrate_existing_jobs(self) -> int:
        """Safely auto-migrate existing `jobs` rows into `video_analytics` on startup."""
        migrated = 0
        try:
            with self._conn() as conn:
                tbl = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'"
                ).fetchone()
                if not tbl:
                    return 0
                jobs = conn.execute("SELECT * FROM jobs ORDER BY created_at ASC").fetchall()
            for j in jobs:
                jd = dict(j)
                st = str(jd.get("status") or "").strip().lower()
                plats = str(jd.get("platforms") or "").strip().lower()
                # Skip completed YouTube-only jobs so they live exclusively in /youtube-analytics
                if st in ("done", "posted", "published") and (jd.get("youtube_url") or "").strip() and not (jd.get("instagram_id") or "").strip() and "instagram" not in plats:
                    continue
                if not self.get_video(int(jd["user_id"]), jd["job_id"]):
                    self.sync_from_job(jd)
                    migrated += 1
        except Exception:
            pass
        return migrated

    def prune_youtube_only_jobs(self) -> int:
        """Remove migrated rows from IG `video_analytics` that were posted ONLY to YouTube (no IG upload, 0 views)."""
        pruned = 0
        try:
            with self._conn() as conn:
                tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone()
                if not tbl:
                    return 0
                cur = conn.execute(
                    """
                    DELETE FROM video_analytics
                    WHERE ig_media_id = ''
                      AND views = 0
                      AND last_synced_at = ''
                      AND job_id IN (
                          SELECT job_id FROM jobs
                          WHERE lower(status) IN ('done', 'posted', 'published')
                            AND COALESCE(youtube_url, '') != ''
                            AND COALESCE(instagram_id, '') = ''
                            AND lower(COALESCE(platforms, '')) NOT LIKE '%instagram%'
                      )
                    """
                )
                pruned = int(cur.rowcount or 0)
        except Exception:
            pass
        return pruned

    def sync_from_job(self, job: Dict[str, Any], extra_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Auto-create or update a video_analytics row from a ViralOS job + optional Drive .json metadata."""
        if not job or not job.get("job_id"):
            raise ValueError("Job must include job_id")

        video_id = str(job["job_id"])
        user_id = int(job["user_id"])
        now = time.time()
        meta = extract_drive_analytics_meta(extra_meta) if extra_meta else {}
        status = map_job_status(job.get("status", "queued"))
        created_ts = float(job.get("created_at") or now)
        updated_ts = float(job.get("updated_at") or now)
        scheduled_ts = float(job.get("scheduled_for") or 0)
        ig_media_id = str(job.get("instagram_id") or "").strip()
        duration_sec = max(
            0.0,
            safe_float(meta.get("duration_sec"), None)
            if meta.get("duration_sec") is not None
            else (safe_float(job.get("duration_sec"), 0.0) or 0.0),
        )
        source_url = (
            meta.get("source_url")
            or str(job.get("youtube_url") or "").strip()
            or (str(job.get("source_ref") or "").strip() if str(job.get("source_ref") or "").startswith("http") else "")
        )
        has_cover = bool((job.get("cover_ref") or "").strip())
        default_cover_style = "Hybrid" if has_cover else "Auto Frame"

        with self._conn() as conn:
            existing = conn.execute(
                "SELECT * FROM video_analytics WHERE video_id=?", (video_id,)
            ).fetchone()

            if existing:
                ex = dict(existing)
                published_ts = float(ex.get("published_ts") or 0)
                published_at = ex.get("published_at") or ""
                if status == "Posted" and published_ts <= 0:
                    published_ts = updated_ts or now
                    published_at = format_iso_datetime(published_ts)

                new_title = (job.get("title") or "").strip() or ex["title"]
                new_ig_id = ig_media_id or ex["ig_media_id"]
                new_dur = duration_sec if duration_sec > 0 else float(ex.get("duration_sec") or 0)
                new_src = source_url or ex["source_url"]
                new_channel = meta.get("channel_handle") or ex["channel_handle"]
                new_ep = meta.get("episode_number") if meta.get("episode_number") is not None else ex["episode_number"]
                new_pillar = meta.get("content_pillar") or ex["content_pillar"]
                new_cat = meta.get("category") or ex["category"]
                new_theme = meta.get("visual_theme") or ex["visual_theme"]
                new_hook = meta.get("hook_type") or ex["hook_type"]
                new_cover = meta.get("cover_style") or ex["cover_style"]
                new_kw = meta.get("comment_keyword") or ex["comment_keyword"]
                new_pdf = meta.get("pdf_guide_used") or ex["pdf_guide_used"]
                new_slot = meta.get("upload_slot") or ex["upload_slot"]
                if new_slot == "Custom" and (scheduled_ts > 0 or published_ts > 0):
                    new_slot = infer_upload_slot(published_ts or scheduled_ts)

                conn.execute(
                    """
                    UPDATE video_analytics SET
                        ig_media_id=?, channel_handle=?, episode_number=?, title=?,
                        published_at=?, published_ts=?, upload_slot=?,
                        content_pillar=?, category=?, visual_theme=?, hook_type=?,
                        cover_style=?, comment_keyword=?, pdf_guide_used=?,
                        status=?, duration_sec=?, source_url=?, updated_at=?
                    WHERE video_id=?
                    """,
                    (
                        new_ig_id, new_channel, new_ep, new_title,
                        published_at, published_ts, new_slot,
                        new_pillar, new_cat, new_theme, new_hook,
                        new_cover, new_kw, new_pdf,
                        status, new_dur, new_src, now, video_id,
                    ),
                )
            else:
                published_ts = (updated_ts or now) if status == "Posted" else 0.0
                published_at = format_iso_datetime(published_ts) if published_ts > 0 else ""
                upload_date = format_iso_date(created_ts)
                slot_ref_ts = published_ts or scheduled_ts or created_ts
                upload_slot = infer_upload_slot(slot_ref_ts, meta.get("upload_slot", ""))
                channel_handle = meta.get("channel_handle") or self._default_channel_for_user(user_id)

                conn.execute(
                    """
                    INSERT INTO video_analytics (
                        video_id, user_id, job_id, ig_media_id, channel_handle,
                        episode_number, title, upload_date, published_at, published_ts,
                        upload_slot, content_pillar, category, visual_theme, hook_type,
                        cover_style, comment_keyword, pdf_guide_used, status,
                        duration_sec, source_url, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        video_id,
                        user_id,
                        video_id,
                        ig_media_id,
                        channel_handle,
                        meta.get("episode_number", ""),
                        (job.get("title") or "Untitled Clip").strip(),
                        upload_date,
                        published_at,
                        published_ts,
                        upload_slot,
                        meta.get("content_pillar", "Core Tech Repo"),
                        meta.get("category", "AI Tool"),
                        meta.get("visual_theme", "Default"),
                        meta.get("hook_type", "Demo"),
                        meta.get("cover_style", default_cover_style),
                        meta.get("comment_keyword", ""),
                        meta.get("pdf_guide_used", "No"),
                        status,
                        duration_sec,
                        source_url,
                        meta.get("notes", ""),
                        created_ts,
                        now,
                    ),
                )

        return self.get_video(user_id, video_id)  # type: ignore[return-value]

    def create_manual_video(self, user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        video_id = (data.get("video_id") or "").strip() or f"an_{secrets.token_hex(4)}"
        title = (data.get("title") or "Untitled Reel").strip()
        status = (data.get("status") or "Posted").strip()
        if status not in STATUSES:
            status = map_job_status(status)
        upload_date = (data.get("upload_date") or format_iso_date(now)).strip()
        published_at = (data.get("published_at") or (format_iso_datetime(now) if status == "Posted" else "")).strip()
        published_ts = now if status == "Posted" else 0.0

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO video_analytics (
                    video_id, user_id, job_id, ig_media_id, channel_handle,
                    episode_number, title, upload_date, published_at, published_ts,
                    upload_slot, content_pillar, category, visual_theme, hook_type,
                    cover_style, comment_keyword, pdf_guide_used, status,
                    duration_sec, source_url, views, unique_viewers, likes, comments,
                    shares, saves, follows_gained, avg_watch_time_sec,
                    skip_rate_3s_pct, non_follower_reach_pct, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    user_id,
                    (data.get("job_id") or "").strip(),
                    (data.get("ig_media_id") or "").strip(),
                    normalize_channel_handle(data.get("channel_handle"), self._default_channel_for_user(user_id)),
                    str(data.get("episode_number") or "").strip(),
                    title,
                    upload_date,
                    published_at,
                    published_ts,
                    (data.get("upload_slot") or "Custom").strip(),
                    (data.get("content_pillar") or "Core Tech Repo").strip(),
                    (data.get("category") or "AI Tool").strip(),
                    (data.get("visual_theme") or "Default").strip(),
                    (data.get("hook_type") or "Demo").strip(),
                    (data.get("cover_style") or "Auto Frame").strip(),
                    (data.get("comment_keyword") or "").strip(),
                    normalize_yes_no(data.get("pdf_guide_used")),
                    status,
                    max(0.0, safe_float(data.get("duration_sec"), 0.0) or 0.0),
                    (data.get("source_url") or "").strip(),
                    safe_int(data.get("views"), 0),
                    safe_int(data.get("unique_viewers"), 0),
                    safe_int(data.get("likes"), 0),
                    safe_int(data.get("comments"), 0),
                    safe_int(data.get("shares"), 0),
                    safe_int(data.get("saves"), 0),
                    safe_int(data.get("follows_gained"), 0),
                    max(0.0, safe_float(data.get("avg_watch_time_sec"), 0.0) or 0.0),
                    safe_float(data.get("skip_rate_3s_pct"), None),
                    safe_float(data.get("non_follower_reach_pct"), None),
                    (data.get("notes") or "").strip(),
                    now,
                    now,
                ),
            )
        return self.get_video(user_id, video_id)  # type: ignore[return-value]

    def get_video(self, user_id: int, video_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM video_analytics WHERE user_id=? AND video_id=?",
                (user_id, video_id),
            ).fetchone()
        return self._row_to_dict(row)

    def update_video(self, user_id: int, video_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_video(user_id, video_id)
        if not existing:
            return None

        text_fields = {
            "ig_media_id", "episode_number", "title", "upload_date", "published_at",
            "upload_slot", "content_pillar", "category", "visual_theme", "hook_type",
            "cover_style", "comment_keyword", "status", "source_url", "notes",
        }
        int_fields = {"views", "unique_viewers", "likes", "comments", "shares", "saves", "follows_gained"}
        float_fields = {"duration_sec", "avg_watch_time_sec"}
        nullable_float_fields = {"skip_rate_3s_pct", "non_follower_reach_pct"}

        updates: Dict[str, Any] = {}
        for k, v in (patch or {}).items():
            if k == "channel_handle" and v is not None:
                updates[k] = normalize_channel_handle(v)
            elif k == "pdf_guide_used" and v is not None:
                updates[k] = normalize_yes_no(v)
            elif k in text_fields and v is not None:
                updates[k] = str(v).strip()
            elif k in int_fields and v is not None:
                updates[k] = safe_int(v, 0)
            elif k in float_fields and v is not None:
                updates[k] = max(0.0, safe_float(v, 0.0) or 0.0)
            elif k in nullable_float_fields:
                updates[k] = None if v in (None, "") else max(0.0, min(100.0, safe_float(v, 0.0) or 0.0))

        if not updates:
            return existing

        if updates.get("status") == "Posted" and not existing.get("published_ts"):
            now = time.time()
            updates["published_ts"] = now
            if not updates.get("published_at") and not existing.get("published_at"):
                updates["published_at"] = format_iso_datetime(now)

        updates["updated_at"] = time.time()
        cols = ", ".join(f"{col}=?" for col in updates.keys())
        vals = list(updates.values()) + [user_id, video_id]
        with self._conn() as conn:
            conn.execute(f"UPDATE video_analytics SET {cols} WHERE user_id=? AND video_id=?", vals)
        return self.get_video(user_id, video_id)

    def delete_video(self, user_id: int, video_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM video_analytics WHERE user_id=? AND video_id=?",
                (user_id, video_id),
            )
            return cur.rowcount > 0

    def list_videos(
        self,
        user_id: int,
        filters: Optional[Dict[str, str]] = None,
        sort_by: str = "created_at",
        sort_dir: str = "desc",
    ) -> List[Dict[str, Any]]:
        f = filters or {}
        clauses = ["user_id=?"]
        params: List[Any] = [user_id]

        for col in ("channel_handle", "content_pillar", "status", "category", "visual_theme", "cover_style", "hook_type", "upload_slot"):
            val = (f.get(col) or "").strip()
            if val and val.lower() != "all":
                clauses.append(f"lower({col})=?")
                params.append(val.lower())

        date_from = (f.get("date_from") or "").strip()
        if date_from:
            clauses.append("upload_date >= ?")
            params.append(date_from)

        date_to = (f.get("date_to") or "").strip()
        if date_to:
            clauses.append("upload_date <= ?")
            params.append(date_to)

        q = (f.get("q") or "").strip().lower()
        if q:
            clauses.append("(lower(title) LIKE ? OR lower(visual_theme) LIKE ? OR lower(comment_keyword) LIKE ? OR lower(video_id) LIKE ? OR lower(episode_number) LIKE ?)")
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q, like_q, like_q])

        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM video_analytics WHERE {where}", params).fetchall()

        records = [self._row_to_dict(r) for r in rows if r]
        valid_sort = {
            "views", "viral_score", "share_rate_pct", "save_rate_pct",
            "retention_pct", "engagement_rate_pct", "likes", "shares",
            "saves", "skip_rate_3s_pct", "upload_date", "created_at", "published_ts",
        }
        key = sort_by if sort_by in valid_sort else "created_at"
        reverse = (sort_dir or "desc").lower() != "asc"

        def _sort_key(item: Dict[str, Any]):
            val = item.get(key)
            if val is None:
                return (-1e9 if reverse else 1e9)
            if isinstance(val, (int, float)):
                return val
            return str(val)

        records = self._attach_dm_roi(user_id, records)
        records.sort(key=_sort_key, reverse=reverse)
        return records  # type: ignore[return-value]

    def get_filter_options(self, user_id: int) -> Dict[str, Any]:
        all_rows = self.list_videos(user_id)
        connected = self.get_connected_ig_accounts(user_id)
        connected_handles = [a["handle"] for a in connected if a.get("handle")]
        # Strictly show ONLY this logged-in user's active OAuth-connected IG accounts (never stale/legacy handles)
        channels = list(dict.fromkeys(connected_handles))
        default_channel = connected_handles[0] if connected_handles else self._default_channel_for_user(user_id)
        pillars = sorted(set(CONTENT_PILLARS) | {r["content_pillar"] for r in all_rows if r.get("content_pillar")})
        categories = sorted(set(CATEGORIES) | {r["category"] for r in all_rows if r.get("category")})
        themes = sorted({r["visual_theme"] for r in all_rows if r.get("visual_theme")} or {"Default"})
        hooks = sorted(set(HOOK_TYPES) | {r["hook_type"] for r in all_rows if r.get("hook_type")})
        covers = sorted(set(COVER_STYLES) | {r["cover_style"] for r in all_rows if r.get("cover_style")})
        slots = sorted(set(UPLOAD_SLOTS) | {r["upload_slot"] for r in all_rows if r.get("upload_slot")})
        return {
            "channels": channels,
            "pillars": pillars,
            "categories": categories,
            "themes": themes,
            "hooks": hooks,
            "covers": covers,
            "slots": slots,
            "statuses": list(STATUSES),
            "connected_accounts": connected,
            "default_channel": default_channel,
        }

    def compute_kpis(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        total_videos = len(records)
        total_views = sum(safe_int(r.get("views")) for r in records)
        avg_views = round(total_views / total_videos, 1) if total_videos else 0.0

        with_views = [r for r in records if safe_int(r.get("views")) > 0]
        avg_share_rate = (
            round(sum(float(r.get("share_rate_pct") or 0) for r in with_views) / len(with_views), 2)
            if with_views else 0.0
        )
        avg_engagement_rate = (
            round(sum(float(r.get("engagement_rate_pct") or 0) for r in with_views) / len(with_views), 2)
            if with_views else 0.0
        )
        avg_viral_score = (
            round(sum(float(r.get("viral_score") or 0) for r in with_views) / len(with_views), 1)
            if with_views else 0.0
        )
        skip_vals = [float(r["skip_rate_3s_pct"]) for r in records if r.get("skip_rate_3s_pct") is not None]
        avg_skip_rate_3s = round(sum(skip_vals) / len(skip_vals), 2) if skip_vals else None

        by_theme = self._group_metric(records, "visual_theme")
        best_theme = by_theme[0]["label"] if by_theme else "—"

        by_cover = self._group_metric(records, "cover_style")
        best_cover = by_cover[0]["label"] if by_cover else "—"

        return {
            "total_videos": total_videos,
            "total_views": total_views,
            "avg_views": avg_views,
            "avg_share_rate_pct": avg_share_rate,
            "avg_engagement_rate_pct": avg_engagement_rate,
            "avg_viral_score": avg_viral_score,
            "avg_skip_rate_3s_pct": avg_skip_rate_3s,
            "best_theme": best_theme,
            "best_cover_style": best_cover,
            "total_dms_sent": sum(safe_int(r.get("dms_sent")) for r in records),
            "total_leads_captured": sum(safe_int(r.get("leads_captured")) for r in records),
            "viral_spikes_count": sum(1 for r in records if float(r.get("viral_score") or 0) >= 70.0),
            "top_video": max(records, key=lambda r: (float(r.get("viral_score") or 0), safe_int(r.get("views"))), default=None),
        }

    def _group_metric(self, records: List[Dict[str, Any]], field: str) -> List[Dict[str, Any]]:
        buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            label = (r.get(field) or "Unspecified").strip() or "Unspecified"
            buckets[label].append(r)

        out = []
        for label, items in buckets.items():
            n = len(items)
            tot_views = sum(safe_int(i.get("views")) for i in items)
            avg_views = round(tot_views / n, 1) if n else 0.0
            avg_share = round(sum(float(i.get("share_rate_pct") or 0) for i in items) / n, 2)
            avg_save = round(sum(float(i.get("save_rate_pct") or 0) for i in items) / n, 2)
            avg_eng = round(sum(float(i.get("engagement_rate_pct") or 0) for i in items) / n, 2)
            avg_ret = round(sum(float(i.get("retention_pct") or 0) for i in items) / n, 2)
            avg_vs = round(sum(float(i.get("viral_score") or 0) for i in items) / n, 1)
            skip_vals = [float(i["skip_rate_3s_pct"]) for i in items if i.get("skip_rate_3s_pct") is not None]
            avg_skip = round(sum(skip_vals) / len(skip_vals), 2) if skip_vals else None
            out.append({
                "label": label,
                "reels_count": n,
                "total_views": tot_views,
                "avg_views": avg_views,
                "avg_share_rate_pct": avg_share,
                "avg_save_rate_pct": avg_save,
                "avg_engagement_rate_pct": avg_eng,
                "avg_retention_pct": avg_ret,
                "avg_viral_score": avg_vs,
                "avg_skip_rate_3s_pct": avg_skip,
            })
        out.sort(key=lambda x: (x["avg_viral_score"], x["avg_views"], x["reels_count"]), reverse=True)
        return out

    def compute_breakdowns(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        # Time series ordered chronologically by upload_date / created_at
        chron = sorted(records, key=lambda r: (r.get("upload_date") or "", float(r.get("created_at") or 0)))
        trend = [
            {
                "label": (r.get("episode_number") or r.get("upload_date") or r.get("video_id", "")[:8]),
                "title": r.get("title", ""),
                "upload_date": r.get("upload_date", ""),
                "views": safe_int(r.get("views")),
                "viral_score": float(r.get("viral_score") or 0),
                "share_rate_pct": float(r.get("share_rate_pct") or 0),
            }
            for r in chron[-30:]
        ]
        return {
            "by_theme": self._group_metric(records, "visual_theme"),
            "by_hook": self._group_metric(records, "hook_type"),
            "by_cover": self._group_metric(records, "cover_style"),
            "by_pillar": self._group_metric(records, "content_pillar"),
            "by_slot": self._group_metric(records, "upload_slot"),
            "trend": trend,
        }

    # --- Live Instagram Insights Sync (Meta Graph API) ---
    @staticmethod
    def _extract_insight_value(item: Dict[str, Any]) -> Optional[float]:
        """Extract numeric value from Meta Graph API v22+ insight item (`values` or `total_value`)."""
        if not isinstance(item, dict):
            return None
        vals = item.get("values")
        raw_val: Any = None
        if isinstance(vals, list) and vals:
            first = vals[0]
            if isinstance(first, dict):
                raw_val = first.get("value")
            else:
                raw_val = first
        if raw_val is None and isinstance(item.get("total_value"), dict):
            raw_val = item["total_value"].get("value")
        if raw_val is None and "value" in item:
            raw_val = item.get("value")
        if isinstance(raw_val, dict):
            # Sum breakdown dicts if Meta returns segmented counts
            nums = [safe_float(v, None) for v in raw_val.values()]
            valid = [n for n in nums if n is not None]
            return sum(valid) if valid else None
        return safe_float(raw_val, None)

    def _resolve_ig_credentials(self, user_id: int, uploader: Any = None) -> List[Dict[str, str]]:
        """Collect all valid per-user IG API credentials (OAuth `ig_accounts` + manual Integrations token)."""
        creds: List[Dict[str, str]] = []
        seen = set()

        def _add(base: str, token: str, ig_user_id: str, meta_login: str, source: str):
            tok = (token or "").strip()
            b = (base or "").strip().rstrip("/")
            if not tok or not b:
                return
            key = (b, tok)
            if key in seen:
                return
            seen.add(key)
            creds.append({
                "base": b,
                "token": tok,
                "ig_user_id": str(ig_user_id or "").strip(),
                "meta_login": (meta_login or "INSTAGRAM").upper(),
                "source": source,
            })

        # 1) Manual Integrations uploader credentials (if configured)
        if uploader is not None and getattr(uploader, "instagram_ready", False):
            tok = getattr(uploader, "meta_token", "")
            base = getattr(uploader, "_ig_graph_base", "https://graph.facebook.com/v22.0")
            ig_uid = getattr(uploader, "ig_user_id", "")
            login_mode = "INSTAGRAM" if str(tok).startswith("IGA") or "graph.instagram.com" in str(base) else "UNIFIED"
            _add(base, tok, ig_uid, login_mode, "integrations")

        # 2) Per-user OAuth-connected IG accounts (with `instagram_business_manage_insights` scope)
        if self.ig_store is not None:
            try:
                from ViralOS.server.instagram.meta_api import graph_base_url
                oauth_accs = self.ig_store.list_accounts(user_id=user_id, active_only=True, include_token=True) or []
                for acc in oauth_accs:
                    tok = (acc.get("access_token") or "").strip()
                    if not tok:
                        continue
                    ml = (acc.get("meta_login") or "INSTAGRAM").upper()
                    _add(graph_base_url(ml), tok, acc.get("instagram_id") or "", ml, "oauth")
            except Exception:
                pass

        return creds

    def has_ig_credentials(self, user_id: int, uploader: Any = None) -> bool:
        return bool(self._resolve_ig_credentials(user_id, uploader))

    def _parse_insights_items(self, insights_data: List[Dict[str, Any]], metrics: Dict[str, Any]) -> None:
        for item in insights_data:
            name = (item.get("name") or "").strip().lower()
            raw_val = self._extract_insight_value(item)
            if raw_val is None:
                continue
            if name in ("views", "plays", "video_views"):
                metrics["views"] = max(safe_int(metrics.get("views"), 0), safe_int(raw_val))
            elif name == "impressions":
                if "views" not in metrics or safe_int(metrics.get("views"), 0) == 0:
                    metrics["views"] = max(safe_int(metrics.get("views"), 0), safe_int(raw_val))
            elif name == "reach":
                metrics["unique_viewers"] = max(safe_int(metrics.get("unique_viewers"), 0), safe_int(raw_val))
            elif name == "likes":
                metrics["likes"] = max(safe_int(metrics.get("likes"), 0), safe_int(raw_val))
            elif name == "comments":
                metrics["comments"] = max(safe_int(metrics.get("comments"), 0), safe_int(raw_val))
            elif name == "shares":
                metrics["shares"] = max(safe_int(metrics.get("shares"), 0), safe_int(raw_val))
            elif name == "saved":
                metrics["saves"] = max(safe_int(metrics.get("saves"), 0), safe_int(raw_val))
            elif name == "ig_reels_avg_watch_time":
                # Meta returns milliseconds for ig_reels_avg_watch_time
                val_f = float(raw_val)
                metrics["avg_watch_time_sec"] = round(val_f / 1000.0, 2) if val_f > 300 else round(val_f, 2)

    def fetch_ig_media_insights(
        self,
        uploader: Any,
        ig_media_id: str,
        *,
        base_url: Optional[str] = None,
        access_token: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], List[str]]:
        """Fetch live Reels/Video metrics from Meta Graph API v22+, isolating fragile metrics so `views` is never dropped."""
        base = (base_url or getattr(uploader, "_ig_graph_base", "https://graph.facebook.com/v22.0")).rstrip("/")
        token = (access_token or getattr(uploader, "meta_token", "")).strip()
        if not token:
            raise RuntimeError("Meta Access Token not configured.")

        warnings: List[str] = []
        metrics: Dict[str, Any] = {}

        # 1) Basic media fields (likes, comments)
        try:
            r_basic = requests.get(
                f"{base}/{ig_media_id}",
                params={"fields": "id,like_count,comments_count,timestamp,permalink,media_type,media_product_type", "access_token": token},
                timeout=20,
            )
            if r_basic.ok:
                b = r_basic.json()
                if b.get("like_count") is not None:
                    metrics["likes"] = safe_int(b["like_count"])
                if b.get("comments_count") is not None:
                    metrics["comments"] = safe_int(b["comments_count"])
            else:
                warnings.append(f"Basic fields HTTP {r_basic.status_code}")
        except Exception as exc:
            warnings.append(f"Basic fields error: {exc}")

        # 2) Core Insights batch WITHOUT fragile watch-time metrics (so watch-time errors never break `views`)
        core_batches = [
            "views,reach,likes,comments,shares,saved",
            "views,reach,shares,saved",
            "reach,likes,comments,shares,saved",
            "reach,shares,saved",
        ]
        last_err = ""
        got_core = False
        for metric_csv in core_batches:
            try:
                r = requests.get(
                    f"{base}/{ig_media_id}/insights",
                    params={"metric": metric_csv, "access_token": token},
                    timeout=20,
                )
                if r.ok:
                    data = r.json().get("data") or []
                    self._parse_insights_items(data, metrics)
                    got_core = True
                    last_err = ""
                    break
                else:
                    try:
                        last_err = r.json().get("error", {}).get("message") or f"HTTP {r.status_code}"
                    except Exception:
                        last_err = f"HTTP {r.status_code}"
            except Exception as exc:
                last_err = str(exc)

        # 3) Guaranteed individual `views` probe if batch missed `views` (e.g., mixed metric rejection or non-Reels media)
        if "views" not in metrics:
            views_probes = [
                ("views", None),
                ("views", "lifetime"),
                ("plays", None),
                ("video_views", None),
                ("impressions", None),
            ]
            for metric_name, period in views_probes:
                try:
                    params = {"metric": metric_name, "access_token": token}
                    if period:
                        params["period"] = period
                    r_v = requests.get(f"{base}/{ig_media_id}/insights", params=params, timeout=15)
                    if r_v.ok:
                        v_data = r_v.json().get("data") or []
                        self._parse_insights_items(v_data, metrics)
                        if "views" in metrics:
                            break
                except Exception:
                    continue

        if last_err and not got_core and "views" not in metrics:
            warnings.append(f"Insights API: {last_err}")

        # 4) Fetch Reel average watch time independently (failure here never blocks `views`)
        try:
            r_wt = requests.get(
                f"{base}/{ig_media_id}/insights",
                params={"metric": "ig_reels_avg_watch_time", "access_token": token},
                timeout=15,
            )
            if r_wt.ok:
                self._parse_insights_items(r_wt.json().get("data") or [], metrics)
        except Exception:
            pass

        return metrics, warnings

    def _backfill_missing_ig_media_ids(
        self,
        user_id: int,
        records: List[Dict[str, Any]],
        creds_list: List[Dict[str, str]],
    ) -> int:
        """Auto-match Posted/existing records missing `ig_media_id` against THIS user's connected IG account media."""
        missing = [r for r in records if not (r.get("ig_media_id") or "").strip()]
        if not missing or not creds_list:
            return 0

        media_items: List[Dict[str, Any]] = []
        for cred in creds_list:
            node = cred["ig_user_id"] if cred["meta_login"] == "UNIFIED" and cred["ig_user_id"] else "me"
            try:
                r = requests.get(
                    f"{cred['base']}/{node}/media",
                    params={
                        "fields": "id,caption,media_type,media_product_type,timestamp,permalink",
                        "limit": 50,
                        "access_token": cred["token"],
                    },
                    timeout=20,
                )
                if r.ok:
                    media_items = r.json().get("data") or []
                    if media_items:
                        break
            except Exception:
                continue

        if not media_items:
            return 0

        already_used = {(r.get("ig_media_id") or "").strip() for r in records if (r.get("ig_media_id") or "").strip()}
        linked = 0
        now = time.time()

        def _norm(s: str) -> str:
            return " ".join((s or "").lower().split())

        for rec in missing:
            title_norm = _norm(rec.get("title", ""))
            if len(title_norm) < 4:
                continue
            title_prefix = title_norm[:32]
            matched_id = ""
            for m in media_items:
                mid = str(m.get("id") or "").strip()
                if not mid or mid in already_used:
                    continue
                cap_norm = _norm(m.get("caption", ""))
                if title_prefix and (title_prefix in cap_norm or (cap_norm and cap_norm[:32] in title_norm)):
                    matched_id = mid
                    break
            if matched_id:
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE video_analytics SET ig_media_id=?, updated_at=? WHERE user_id=? AND video_id=?",
                        (matched_id, now, user_id, rec["video_id"]),
                    )
                rec["ig_media_id"] = matched_id
                already_used.add(matched_id)
                linked += 1
        return linked

    def _import_ig_account_reels(self, user_id: int, creds_list: List[Dict[str, str]]) -> int:
        """Auto-import recent Reels/Videos directly from THIS user's connected IG account so live IG posts appear on /analytics."""
        if not creds_list:
            return 0
        from datetime import datetime
        existing_ids = set()
        with self._conn() as conn:
            for r in conn.execute("SELECT ig_media_id FROM video_analytics WHERE user_id=? AND ig_media_id != ''", (user_id,)).fetchall():
                existing_ids.add(str(r["ig_media_id"]).strip())

        default_handle = self._default_channel_for_user(user_id)
        imported = 0
        now = time.time()

        for cred in creds_list:
            node = cred["ig_user_id"] if cred["meta_login"] == "UNIFIED" and cred["ig_user_id"] else "me"
            try:
                r = requests.get(
                    f"{cred['base']}/{node}/media",
                    params={
                        "fields": "id,caption,media_type,media_product_type,timestamp,permalink,like_count,comments_count",
                        "limit": 50,
                        "access_token": cred["token"],
                    },
                    timeout=20,
                )
                if not r.ok:
                    continue
                items = r.json().get("data") or []
            except Exception:
                continue

            for m in items:
                mid = str(m.get("id") or "").strip()
                if not mid or mid in existing_ids:
                    continue
                mtype = str(m.get("media_type") or "").upper()
                mprod = str(m.get("media_product_type") or "").upper()
                # Focus on Reels & Videos (skip plain static images unless no product type is set)
                if mtype and mtype not in ("VIDEO", "REELS") and mprod != "REELS":
                    continue

                raw_cap = (m.get("caption") or "").strip()
                first_line = raw_cap.splitlines()[0].strip() if raw_cap else ""
                title = (first_line[:110] or f"Instagram Reel {mid[-6:]}")

                pub_ts = now
                ts_str = (m.get("timestamp") or "").strip()
                if ts_str:
                    try:
                        # Meta timestamps look like 2026-12-10T12:30:00+0000
                        norm_ts = ts_str[:-5] + ts_str[-5:-2] + ":" + ts_str[-2:] if len(ts_str) >= 5 and ts_str[-5] in ("+", "-") and ":" not in ts_str[-5:] else ts_str.replace("Z", "+00:00")
                        pub_ts = datetime.fromisoformat(norm_ts).timestamp()
                    except Exception:
                        pub_ts = now

                vid = f"ig_{mid}"
                upload_date = format_iso_date(pub_ts)
                published_at = format_iso_datetime(pub_ts)
                upload_slot = infer_upload_slot(pub_ts)
                likes = safe_int(m.get("like_count"), 0)
                comments = safe_int(m.get("comments_count"), 0)
                permalink = (m.get("permalink") or "").strip()

                try:
                    with self._conn() as conn:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO video_analytics (
                                video_id, user_id, job_id, ig_media_id, channel_handle,
                                episode_number, title, upload_date, published_at, published_ts,
                                upload_slot, content_pillar, category, visual_theme, hook_type,
                                cover_style, comment_keyword, pdf_guide_used, status,
                                duration_sec, source_url, likes, comments, notes, created_at, updated_at
                            ) VALUES (?, ?, '', ?, ?, '', ?, ?, ?, ?, ?, 'Core Tech Repo', 'AI Tool', 'Default', 'Demo', 'Auto Frame', '', 'No', 'Posted', 0, ?, ?, ?, '', ?, ?)
                            """,
                            (
                                vid, user_id, mid, default_handle,
                                title, upload_date, published_at, pub_ts,
                                upload_slot, permalink, likes, comments, pub_ts, now,
                            ),
                        )
                    existing_ids.add(mid)
                    imported += 1
                except Exception:
                    continue
            if items:
                break
        return imported

    def sync_instagram_insights(
        self,
        user_id: int,
        uploader: Any,
        video_ids: Optional[List[str]] = None,
        only_due_windows: bool = False,
    ) -> Dict[str, Any]:
        """Sync live IG Insights for posted videos with ig_media_id using manual token or OAuth ig_accounts. Never overwrites manual skip_rate_3s_pct or non_follower_reach_pct."""
        creds_list = self._resolve_ig_credentials(user_id, uploader)
        if not creds_list:
            return {
                "ok": False,
                "synced": 0,
                "failed": 0,
                "skipped": 0,
                "linked_media_ids": 0,
                "error": "Connect your Instagram account via OAuth (Instagram Automation) or configure Instagram User ID & Meta Access Token in Integrations.",
                "results": [],
            }

        records = self.list_videos(user_id)
        linked_media_ids = 0
        imported_reels = 0
        if not only_due_windows:
            linked_media_ids = self._backfill_missing_ig_media_ids(user_id, records, creds_list)

        targets = [
            r for r in records
            if (r.get("ig_media_id") or "").strip()
            and (not video_ids or r["video_id"] in video_ids)
        ]
        now = time.time()
        synced = 0
        failed = 0
        skipped = 0
        results: List[Dict[str, Any]] = []

        for rec in targets:
            due_checkpoint = ""
            checkpoints = list(rec.get("sync_checkpoints") or [])
            if only_due_windows:
                pub_ts = float(rec.get("published_ts") or 0)
                if pub_ts <= 0:
                    skipped += 1
                    continue
                age = now - pub_ts
                for label, secs in AUTO_REFRESH_WINDOWS:
                    if age >= secs and label not in checkpoints:
                        due_checkpoint = label
                        break
                if not due_checkpoint:
                    skipped += 1
                    continue

            try:
                best_metrics: Dict[str, Any] = {}
                all_warnings: List[str] = []
                for cred in creds_list:
                    m, w = self.fetch_ig_media_insights(
                        uploader,
                        rec["ig_media_id"],
                        base_url=cred["base"],
                        access_token=cred["token"],
                    )
                    all_warnings.extend(w)
                    # Merge: prefer credential that actually returns views / more metrics
                    for k, v in m.items():
                        if k not in best_metrics or (isinstance(v, (int, float)) and v > (best_metrics.get(k) or 0)):
                            best_metrics[k] = v
                    if "views" in best_metrics:
                        break

                metrics = best_metrics
                warnings = all_warnings
                if not metrics and warnings:
                    failed += 1
                    results.append({
                        "video_id": rec["video_id"],
                        "ig_media_id": rec["ig_media_id"],
                        "ok": False,
                        "error": "; ".join(warnings),
                    })
                    continue

                # Never overwrite manual skip_rate_3s_pct or non_follower_reach_pct unless explicitly returned
                update_cols = {
                    k: v for k, v in metrics.items()
                    if k in ("views", "unique_viewers", "likes", "comments", "shares", "saves", "follows_gained", "avg_watch_time_sec")
                }
                if due_checkpoint and due_checkpoint not in checkpoints:
                    checkpoints.append(due_checkpoint)

                update_cols["last_synced_at"] = format_iso_datetime(now)
                update_cols["sync_checkpoints_json"] = json.dumps(checkpoints)
                update_cols["updated_at"] = now

                col_sql = ", ".join(f"{k}=?" for k in update_cols.keys())
                with self._conn() as conn:
                    conn.execute(
                        f"UPDATE video_analytics SET {col_sql} WHERE user_id=? AND video_id=?",
                        list(update_cols.values()) + [user_id, rec["video_id"]],
                    )
                synced += 1
                results.append({
                    "video_id": rec["video_id"],
                    "ig_media_id": rec["ig_media_id"],
                    "ok": True,
                    "updated_fields": list(metrics.keys()),
                    "warnings": warnings,
                })
            except Exception as exc:
                failed += 1
                results.append({
                    "video_id": rec["video_id"],
                    "ig_media_id": rec["ig_media_id"],
                    "ok": False,
                    "error": str(exc),
                })

        # After syncing existing targets, auto-import any live Reels from THIS user's connected IG account and sync their views too
        if not only_due_windows and not video_ids:
            imported_ids_before = {r["video_id"] for r in records}
            imported_reels = self._import_ig_account_reels(user_id, creds_list)
            if imported_reels:
                fresh_records = [
                    r for r in self.list_videos(user_id)
                    if r["video_id"] not in imported_ids_before and (r.get("ig_media_id") or "").strip()
                ]
                for rec in fresh_records:
                    try:
                        best_metrics: Dict[str, Any] = {}
                        all_warnings: List[str] = []
                        for cred in creds_list:
                            m, w = self.fetch_ig_media_insights(
                                uploader,
                                rec["ig_media_id"],
                                base_url=cred["base"],
                                access_token=cred["token"],
                            )
                            all_warnings.extend(w)
                            for k, v in m.items():
                                if k not in best_metrics or (isinstance(v, (int, float)) and v > (best_metrics.get(k) or 0)):
                                    best_metrics[k] = v
                            if "views" in best_metrics:
                                break
                        if best_metrics:
                            update_cols = {
                                k: v for k, v in best_metrics.items()
                                if k in ("views", "unique_viewers", "likes", "comments", "shares", "saves", "follows_gained", "avg_watch_time_sec")
                            }
                            update_cols["last_synced_at"] = format_iso_datetime(now)
                            update_cols["updated_at"] = now
                            col_sql = ", ".join(f"{k}=?" for k in update_cols.keys())
                            with self._conn() as conn:
                                conn.execute(
                                    f"UPDATE video_analytics SET {col_sql} WHERE user_id=? AND video_id=?",
                                    list(update_cols.values()) + [user_id, rec["video_id"]],
                                )
                            synced += 1
                            results.append({
                                "video_id": rec["video_id"],
                                "ig_media_id": rec["ig_media_id"],
                                "ok": True,
                                "updated_fields": list(best_metrics.keys()),
                                "warnings": all_warnings,
                            })
                    except Exception:
                        continue

        return {
            "ok": True,
            "synced": synced,
            "failed": failed,
            "skipped": skipped,
            "linked_media_ids": linked_media_ids,
            "imported_reels": imported_reels,
            "total_eligible": len(targets) + imported_reels,
            "results": results,
        }

    # --- AI-Ready Exports (UTF-8 with BOM) ---
    def export_videos_csv(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> bytes:
        records = self.list_videos(user_id, filters=filters)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for rec in records:
            row = {col: ("" if rec.get(col) is None else rec.get(col)) for col in CSV_COLUMNS}
            writer.writerow(row)
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_themes_csv(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> bytes:
        records = self.list_videos(user_id, filters=filters)
        buckets: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            key = (
                r.get("channel_handle") or "Unassigned",
                r.get("visual_theme") or "Default",
                r.get("cover_style") or "Auto Frame",
            )
            buckets[key].append(r)

        rows = []
        for (ch, theme, cover), items in buckets.items():
            n = len(items)
            tot_views = sum(safe_int(i.get("views")) for i in items)
            hook_counts = Counter((i.get("hook_type") or "Demo") for i in items)
            top_hook = hook_counts.most_common(1)[0][0] if hook_counts else "Demo"
            rows.append({
                "channel_handle": ch,
                "visual_theme": theme,
                "cover_style": cover,
                "reels_count": n,
                "total_views": tot_views,
                "avg_views": round(tot_views / n, 1) if n else 0.0,
                "avg_share_rate_pct": round(sum(float(i.get("share_rate_pct") or 0) for i in items) / n, 2),
                "avg_engagement_rate_pct": round(sum(float(i.get("engagement_rate_pct") or 0) for i in items) / n, 2),
                "avg_retention_pct": round(sum(float(i.get("retention_pct") or 0) for i in items) / n, 2),
                "avg_viral_score": round(sum(float(i.get("viral_score") or 0) for i in items) / n, 1),
                "top_hook_type": top_hook,
            })
        rows.sort(key=lambda x: (x["avg_viral_score"], x["avg_views"]), reverse=True)

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=THEME_CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def build_summary_json(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        records = self.list_videos(user_id, filters=filters)
        kpis = self.compute_kpis(records)
        breakdowns = self.compute_breakdowns(records)

        # (1) Recent 10 posted videos per channel
        by_channel: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            if r.get("status") == "Posted":
                by_channel[r.get("channel_handle") or "Unassigned"].append(r)
        recent_per_channel: Dict[str, List[Dict[str, Any]]] = {}
        for ch, items in by_channel.items():
            items.sort(key=lambda x: (float(x.get("published_ts") or 0), float(x.get("created_at") or 0)), reverse=True)
            recent_per_channel[ch] = [
                {
                    "video_id": i["video_id"],
                    "episode_number": i.get("episode_number", ""),
                    "title": i.get("title", ""),
                    "upload_date": i.get("upload_date", ""),
                    "visual_theme": i.get("visual_theme", ""),
                    "hook_type": i.get("hook_type", ""),
                    "cover_style": i.get("cover_style", ""),
                    "content_pillar": i.get("content_pillar", ""),
                    "views": i.get("views", 0),
                    "share_rate_pct": i.get("share_rate_pct", 0.0),
                    "retention_pct": i.get("retention_pct", 0.0),
                    "viral_score": i.get("viral_score", 0.0),
                }
                for i in items[:10]
            ]

        # (2) & (3) Winning & underperforming combos (visual_theme + hook_type + cover_style + content_pillar)
        combo_buckets: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            combo_key = (
                r.get("visual_theme") or "Default",
                r.get("hook_type") or "Demo",
                r.get("cover_style") or "Auto Frame",
                r.get("content_pillar") or "Core Tech Repo",
            )
            combo_buckets[combo_key].append(r)

        combos = []
        for (theme, hook, cover, pillar), items in combo_buckets.items():
            n = len(items)
            combos.append({
                "visual_theme": theme,
                "hook_type": hook,
                "cover_style": cover,
                "content_pillar": pillar,
                "reels_count": n,
                "avg_views": round(sum(safe_int(i.get("views")) for i in items) / n, 1),
                "avg_share_rate_pct": round(sum(float(i.get("share_rate_pct") or 0) for i in items) / n, 2),
                "avg_viral_score": round(sum(float(i.get("viral_score") or 0) for i in items) / n, 1),
            })

        combos_sorted = sorted(combos, key=lambda c: (c["avg_viral_score"], c["avg_share_rate_pct"], c["avg_views"]), reverse=True)
        top_3_combos = combos_sorted[:3]
        bottom_3_combos = list(reversed(combos_sorted[-3:])) if len(combos_sorted) > 1 else []

        # (4) Best performing posting slot & recommended next topic pillar
        best_slot = breakdowns["by_slot"][0] if breakdowns["by_slot"] else None
        best_pillar = breakdowns["by_pillar"][0] if breakdowns["by_pillar"] else None

        return {
            "generated_at": format_iso_datetime(time.time()),
            "kpis": kpis,
            "recent_posted_per_channel": recent_per_channel,
            "top_3_winning_combos": top_3_combos,
            "bottom_3_underperforming_patterns": bottom_3_combos,
            "best_posting_slot": best_slot,
            "recommended_next_pillar": best_pillar,
            "breakdowns": {
                "by_theme": breakdowns["by_theme"][:10],
                "by_hook": breakdowns["by_hook"],
                "by_cover": breakdowns["by_cover"],
                "by_pillar": breakdowns["by_pillar"],
            },
        }

    def build_ai_brief_markdown(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> str:
        s = self.build_summary_json(user_id, filters=filters)
        k = s["kpis"]
        lines = [
            f"# ViralOS Analytics AI Brief ({s['generated_at']})",
            "",
            "## KPI Snapshot",
            f"- Total Videos: {k['total_videos']} | Total Views: {k['total_views']:,} | Avg Views: {k['avg_views']:,.1f}",
            f"- Avg Share Rate: {k['avg_share_rate_pct']}% | Avg Engagement: {k['avg_engagement_rate_pct']}% | Avg Viral Score: {k['avg_viral_score']}/100",
            f"- Avg 3s Skip Rate: {str(k['avg_skip_rate_3s_pct']) + '%' if k['avg_skip_rate_3s_pct'] is not None else 'N/A'} | Best Theme: {k['best_theme']} | Best Cover: {k['best_cover_style']}",
            "",
            "## Top 3 Winning Combos (Theme + Hook + Cover + Pillar)",
        ]
        if s["top_3_winning_combos"]:
            for idx, c in enumerate(s["top_3_winning_combos"], 1):
                lines.append(
                    f"{idx}. **{c['visual_theme']}** + **{c['hook_type']}** + **{c['cover_style']}** ({c['content_pillar']}) "
                    f"— Viral Score {c['avg_viral_score']}, Share {c['avg_share_rate_pct']}%, Avg Views {c['avg_views']:,.0f} ({c['reels_count']} reels)"
                )
        else:
            lines.append("- No data yet.")

        lines.append("")
        lines.append("## Bottom 3 Underperforming Patterns")
        if s["bottom_3_underperforming_patterns"]:
            for idx, c in enumerate(s["bottom_3_underperforming_patterns"], 1):
                lines.append(
                    f"{idx}. {c['visual_theme']} + {c['hook_type']} + {c['cover_style']} ({c['content_pillar']}) "
                    f"— Viral Score {c['avg_viral_score']}, Share {c['avg_share_rate_pct']}%, Avg Views {c['avg_views']:,.0f}"
                )
        else:
            lines.append("- Not enough variety yet.")

        lines.append("")
        lines.append("## Optimal Slot & Recommended Next Pillar")
        bs = s.get("best_posting_slot")
        bp = s.get("recommended_next_pillar")
        lines.append(
            f"- Best Posting Slot: **{bs['label']}** (Avg Viral Score {bs['avg_viral_score']}, Avg Views {bs['avg_views']:,.0f})"
            if bs else "- Best Posting Slot: N/A"
        )
        lines.append(
            f"- Recommended Next Topic Pillar: **{bp['label']}** (Avg Viral Score {bp['avg_viral_score']}, Share {bp['avg_share_rate_pct']}%)"
            if bp else "- Recommended Next Topic Pillar: N/A"
        )

        lines.append("")
        lines.append("## Recent Posted Videos (up to 10 per channel)")
        if s["recent_posted_per_channel"]:
            for ch, items in s["recent_posted_per_channel"].items():
                lines.append(f"### {ch}")
                for it in items:
                    ep = f"[{it['episode_number']}] " if it.get("episode_number") else ""
                    lines.append(
                        f"- {ep}{it['title']} ({it['upload_date']}) | {it['visual_theme']} / {it['hook_type']} / {it['cover_style']} "
                        f"| Views: {it['views']:,} | Share: {it['share_rate_pct']}% | Ret: {it['retention_pct']}% | Viral: {it['viral_score']}"
                    )
        else:
            lines.append("- No posted videos yet.")

        return "\n".join(lines)

    LEGACY_HARDCODED_HANDLES = ("@spideyxtech", "@spidey_official_777", "@spideyxofficial777")

    def cleanup_stale_channel_handles(self, user_id: Optional[int] = None) -> int:
        """Rewrite any legacy hardcoded channel_handle rows that do NOT belong to that user's active OAuth IG accounts."""
        cleaned = 0
        try:
            with self._conn() as conn:
                if user_id is not None:
                    uids = [int(user_id)]
                else:
                    uids = [int(r["user_id"]) for r in conn.execute("SELECT DISTINCT user_id FROM video_analytics").fetchall()]
            for uid in uids:
                connected = self.get_connected_ig_accounts(uid)
                valid_lower = {a["handle"].lower() for a in connected if a.get("handle")}
                target_handle = connected[0]["handle"] if connected else ""
                with self._conn() as conn:
                    rows = conn.execute(
                        "SELECT video_id, channel_handle FROM video_analytics WHERE user_id=?",
                        (uid,),
                    ).fetchall()
                    for r in rows:
                        ch = (r["channel_handle"] or "").strip()
                        if ch.lower() in self.LEGACY_HARDCODED_HANDLES and ch.lower() not in valid_lower:
                            conn.execute(
                                "UPDATE video_analytics SET channel_handle=? WHERE user_id=? AND video_id=?",
                                (target_handle, uid, r["video_id"]),
                            )
                            cleaned += 1
        except Exception:
            pass
        return cleaned

    def _attach_dm_roi(self, user_id: int, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Attach per-Reel DM Automation ROI (dms_sent, leads_captured) strictly scoped to user_id."""
        if not records:
            return records
        dms_by_media: Dict[str, int] = defaultdict(int)
        leads_by_media: Dict[str, int] = defaultdict(int)
        try:
            with self._conn() as conn:
                t_claims = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ig_delivery_claims'").fetchone()
                t_camp = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ig_campaigns'").fetchone()
                if t_claims and t_camp:
                    for row in conn.execute(
                        """
                        SELECT c.media_id, COUNT(d.id) AS cnt
                        FROM ig_delivery_claims d
                        JOIN ig_campaigns c ON c.id = d.campaign_id
                        WHERE c.user_id = ? AND c.media_id != ''
                        GROUP BY c.media_id
                        """,
                        (user_id,),
                    ).fetchall():
                        dms_by_media[str(row["media_id"])] = int(row["cnt"] or 0)
                t_leads = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ig_leads'").fetchone()
                if t_leads and t_camp:
                    for row in conn.execute(
                        """
                        SELECT c.media_id, COUNT(l.id) AS cnt
                        FROM ig_leads l
                        JOIN ig_campaigns c ON c.id = l.campaign_id
                        WHERE l.user_id = ? AND c.media_id != ''
                        GROUP BY c.media_id
                        """,
                        (user_id,),
                    ).fetchall():
                        leads_by_media[str(row["media_id"])] = int(row["cnt"] or 0)
        except Exception:
            pass
        for rec in records:
            mid = str(rec.get("ig_media_id") or "").strip()
            rec["dms_sent"] = dms_by_media.get(mid, 0) if mid else 0
            rec["leads_captured"] = leads_by_media.get(mid, 0) if mid else 0
        return records

    def clear_user_records(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM video_analytics WHERE user_id=?", (user_id,))
            return int(cur.rowcount or 0)

    def admin_user_summary(self, user_id: int) -> Dict[str, Any]:
        recs = self.list_videos(user_id)
        connected = self.get_connected_ig_accounts(user_id)
        return {
            "count": len(recs),
            "total_views": sum(safe_int(r.get("views")) for r in recs),
            "total_dms_sent": sum(safe_int(r.get("dms_sent")) for r in recs),
            "total_leads": sum(safe_int(r.get("leads_captured")) for r in recs),
            "connected_handles": [a["handle"] for a in connected if a.get("handle")],
        }
