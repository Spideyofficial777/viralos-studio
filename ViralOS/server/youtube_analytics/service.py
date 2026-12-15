"""Dedicated YouTube Shorts Analytics persistence, YouTube Data API v3 sync, and AI exports."""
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

from googleapiclient.discovery import build

from ViralOS.server.youtube_analytics.models import (
    CATEGORIES,
    CHANNEL_HANDLES,
    CONTENT_PILLARS,
    HOOK_TYPES,
    STATUSES,
    THUMBNAIL_STYLES,
    UPLOAD_SLOTS,
    YT_CSV_COLUMNS,
    YT_THEME_CSV_COLUMNS,
    compute_yt_derived_metrics,
    extract_drive_yt_meta,
    extract_yt_video_id,
    format_iso_date,
    format_iso_datetime,
    infer_upload_slot,
    map_job_status,
    normalize_channel_handle,
    parse_iso8601_duration,
    safe_float,
    safe_int,
)

AUTO_REFRESH_WINDOWS = (
    ("1h", 3600),
    ("6h", 6 * 3600),
    ("24h", 24 * 3600),
    ("72h", 72 * 3600),
    ("7d", 7 * 24 * 3600),
)


class YouTubeAnalyticsService:
    """Self-contained SQLite-backed YouTube Shorts Analytics service (separate from Instagram)."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self):
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS youtube_analytics (
                    video_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    job_id TEXT DEFAULT '',
                    yt_video_id TEXT DEFAULT '',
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
                    thumbnail_style TEXT DEFAULT 'Auto Frame',
                    privacy TEXT DEFAULT 'public',
                    status TEXT DEFAULT 'Queued',
                    duration_sec REAL DEFAULT 0,
                    youtube_url TEXT DEFAULT '',
                    views INTEGER DEFAULT 0,
                    likes INTEGER DEFAULT 0,
                    comments INTEGER DEFAULT 0,
                    shares INTEGER DEFAULT 0,
                    subscribers_gained INTEGER DEFAULT 0,
                    avg_view_duration_sec REAL DEFAULT 0,
                    stayed_to_watch_pct REAL DEFAULT NULL,
                    impressions INTEGER DEFAULT 0,
                    ctr_pct REAL DEFAULT NULL,
                    last_synced_at TEXT DEFAULT '',
                    sync_checkpoints_json TEXT DEFAULT '[]',
                    notes TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_yta_user_id ON youtube_analytics(user_id);
                CREATE INDEX IF NOT EXISTS idx_yta_channel ON youtube_analytics(user_id, channel_handle);
                CREATE INDEX IF NOT EXISTS idx_yta_status ON youtube_analytics(user_id, status);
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
        return compute_yt_derived_metrics(d)

    def get_connected_yt_account(self, user_id: int) -> Dict[str, str]:
        """Return THIS user's OAuth-connected YouTube account info."""
        info = {"email": "", "handle": ""}
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT key, value FROM user_settings WHERE user_id=? AND key IN ('yt_connected_email', 'yt_channel_handle')",
                    (user_id,),
                ).fetchall()
                kv = {r["key"]: (r["value"] or "").strip() for r in rows}
                info["email"] = kv.get("yt_connected_email", "")
                if kv.get("yt_channel_handle"):
                    info["handle"] = normalize_channel_handle(kv["yt_channel_handle"])
                elif info["email"]:
                    info["handle"] = normalize_channel_handle(info["email"].split("@")[0])
        except Exception:
            pass
        return info

    def _default_channel_for_user(self, user_id: int) -> str:
        conn_yt = self.get_connected_yt_account(user_id)
        if conn_yt.get("handle"):
            return conn_yt["handle"]
        try:
            with self._conn() as conn:
                urow = conn.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
                if urow and (urow["username"] or "").strip():
                    return normalize_channel_handle(urow["username"])
        except Exception:
            pass
        return ""

    @staticmethod
    def _job_targets_youtube(job: Dict[str, Any]) -> bool:
        if (job.get("youtube_url") or "").strip():
            return True
        raw = job.get("platforms") or job.get("platforms_json") or ""
        if isinstance(raw, list):
            return any(str(p).strip().lower() == "youtube" for p in raw)
        try:
            parsed = json.loads(str(raw))
            if isinstance(parsed, list):
                return any(str(p).strip().lower() == "youtube" for p in parsed)
        except Exception:
            pass
        return "youtube" in str(raw).lower()

    def migrate_existing_jobs(self) -> int:
        """Idempotently migrate existing YouTube-targeted jobs into youtube_analytics on startup."""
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
                if not self._job_targets_youtube(jd):
                    continue
                if not self.get_video(int(jd["user_id"]), jd["job_id"]):
                    self.sync_from_job(jd)
                    migrated += 1
        except Exception:
            pass
        return migrated

    def sync_from_job(self, job: Dict[str, Any], extra_meta: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """Auto-create or update a youtube_analytics row from a ViralOS job targeting YouTube."""
        if not job or not job.get("job_id") or not self._job_targets_youtube(job):
            return None

        video_id = str(job["job_id"])
        user_id = int(job["user_id"])
        now = time.time()
        meta = extract_drive_yt_meta(extra_meta) if extra_meta else {}
        status = map_job_status(job.get("status", "queued"))
        created_ts = float(job.get("created_at") or now)
        updated_ts = float(job.get("updated_at") or now)
        scheduled_ts = float(job.get("scheduled_for") or 0)
        youtube_url = str(job.get("youtube_url") or "").strip()
        yt_video_id = extract_yt_video_id(youtube_url)
        duration_sec = max(
            0.0,
            safe_float(meta.get("duration_sec"), None)
            if meta.get("duration_sec") is not None
            else (safe_float(job.get("duration_sec"), 0.0) or 0.0),
        )
        privacy = str(job.get("privacy") or "public").strip()

        with self._conn() as conn:
            existing = conn.execute(
                "SELECT * FROM youtube_analytics WHERE video_id=?", (video_id,)
            ).fetchone()

            if existing:
                ex = dict(existing)
                published_ts = float(ex.get("published_ts") or 0)
                published_at = ex.get("published_at") or ""
                if status == "Posted" and published_ts <= 0:
                    published_ts = updated_ts or now
                    published_at = format_iso_datetime(published_ts)

                new_url = youtube_url or ex["youtube_url"]
                new_yt_id = yt_video_id or ex["yt_video_id"] or extract_yt_video_id(new_url)
                new_slot = meta.get("upload_slot") or ex["upload_slot"]
                if new_slot == "Custom" and (scheduled_ts > 0 or published_ts > 0):
                    new_slot = infer_upload_slot(published_ts or scheduled_ts)

                conn.execute(
                    """
                    UPDATE youtube_analytics SET
                        yt_video_id=?, channel_handle=?, episode_number=?, title=?,
                        published_at=?, published_ts=?, upload_slot=?,
                        content_pillar=?, category=?, visual_theme=?, hook_type=?,
                        thumbnail_style=?, privacy=?, status=?, duration_sec=?,
                        youtube_url=?, updated_at=?
                    WHERE video_id=?
                    """,
                    (
                        new_yt_id,
                        meta.get("channel_handle") or ex["channel_handle"],
                        meta.get("episode_number") if meta.get("episode_number") is not None else ex["episode_number"],
                        (job.get("title") or "").strip() or ex["title"],
                        published_at,
                        published_ts,
                        new_slot,
                        meta.get("content_pillar") or ex["content_pillar"],
                        meta.get("category") or ex["category"],
                        meta.get("visual_theme") or ex["visual_theme"],
                        meta.get("hook_type") or ex["hook_type"],
                        meta.get("thumbnail_style") or ex["thumbnail_style"],
                        privacy or ex["privacy"],
                        status,
                        duration_sec if duration_sec > 0 else float(ex.get("duration_sec") or 0),
                        new_url,
                        now,
                        video_id,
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
                    INSERT INTO youtube_analytics (
                        video_id, user_id, job_id, yt_video_id, channel_handle,
                        episode_number, title, upload_date, published_at, published_ts,
                        upload_slot, content_pillar, category, visual_theme, hook_type,
                        thumbnail_style, privacy, status, duration_sec, youtube_url,
                        notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        video_id,
                        user_id,
                        video_id,
                        yt_video_id,
                        channel_handle,
                        meta.get("episode_number", ""),
                        (job.get("title") or "Untitled Short").strip(),
                        upload_date,
                        published_at,
                        published_ts,
                        upload_slot,
                        meta.get("content_pillar", "Core Tech Repo"),
                        meta.get("category", "AI Tool"),
                        meta.get("visual_theme", "Default"),
                        meta.get("hook_type", "Demo"),
                        meta.get("thumbnail_style", "Auto Frame"),
                        privacy,
                        status,
                        duration_sec,
                        youtube_url,
                        meta.get("notes", ""),
                        created_ts,
                        now,
                    ),
                )
        return self.get_video(user_id, video_id)

    def create_manual_video(self, user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        video_id = (data.get("video_id") or "").strip() or f"yt_{secrets.token_hex(4)}"
        title = (data.get("title") or "Untitled Short").strip()
        status = (data.get("status") or "Posted").strip()
        if status not in STATUSES:
            status = map_job_status(status)
        upload_date = (data.get("upload_date") or format_iso_date(now)).strip()
        published_at = (data.get("published_at") or (format_iso_datetime(now) if status == "Posted" else "")).strip()
        published_ts = now if status == "Posted" else 0.0
        youtube_url = (data.get("youtube_url") or "").strip()
        yt_video_id = extract_yt_video_id(data.get("yt_video_id") or youtube_url)
        if yt_video_id and not youtube_url:
            youtube_url = f"https://youtube.com/shorts/{yt_video_id}"

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO youtube_analytics (
                    video_id, user_id, job_id, yt_video_id, channel_handle,
                    episode_number, title, upload_date, published_at, published_ts,
                    upload_slot, content_pillar, category, visual_theme, hook_type,
                    thumbnail_style, privacy, status, duration_sec, youtube_url,
                    views, likes, comments, shares, subscribers_gained,
                    avg_view_duration_sec, stayed_to_watch_pct, impressions, ctr_pct,
                    notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    video_id,
                    user_id,
                    (data.get("job_id") or "").strip(),
                    yt_video_id,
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
                    (data.get("thumbnail_style") or "Auto Frame").strip(),
                    (data.get("privacy") or "public").strip(),
                    status,
                    max(0.0, safe_float(data.get("duration_sec"), 0.0) or 0.0),
                    youtube_url,
                    safe_int(data.get("views"), 0),
                    safe_int(data.get("likes"), 0),
                    safe_int(data.get("comments"), 0),
                    safe_int(data.get("shares"), 0),
                    safe_int(data.get("subscribers_gained"), 0),
                    max(0.0, safe_float(data.get("avg_view_duration_sec"), 0.0) or 0.0),
                    safe_float(data.get("stayed_to_watch_pct"), None),
                    safe_int(data.get("impressions"), 0),
                    safe_float(data.get("ctr_pct"), None),
                    (data.get("notes") or "").strip(),
                    now,
                    now,
                ),
            )
        return self.get_video(user_id, video_id)  # type: ignore[return-value]

    def get_video(self, user_id: int, video_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM youtube_analytics WHERE user_id=? AND video_id=?",
                (user_id, video_id),
            ).fetchone()
        return self._row_to_dict(row)

    def update_video(self, user_id: int, video_id: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_video(user_id, video_id)
        if not existing:
            return None

        text_fields = {
            "episode_number", "title", "upload_date", "published_at", "upload_slot",
            "content_pillar", "category", "visual_theme", "hook_type",
            "thumbnail_style", "privacy", "status", "youtube_url", "notes",
        }
        int_fields = {"views", "likes", "comments", "shares", "subscribers_gained", "impressions"}
        float_fields = {"duration_sec", "avg_view_duration_sec"}
        nullable_pct_fields = {"stayed_to_watch_pct", "ctr_pct"}

        updates: Dict[str, Any] = {}
        for k, v in (patch or {}).items():
            if k == "channel_handle" and v is not None:
                updates[k] = normalize_channel_handle(v)
            elif k == "yt_video_id" and v is not None:
                updates[k] = extract_yt_video_id(str(v))
            elif k in text_fields and v is not None:
                updates[k] = str(v).strip()
            elif k in int_fields and v is not None:
                updates[k] = safe_int(v, 0)
            elif k in float_fields and v is not None:
                updates[k] = max(0.0, safe_float(v, 0.0) or 0.0)
            elif k in nullable_pct_fields:
                updates[k] = None if v in (None, "") else max(0.0, min(100.0, safe_float(v, 0.0) or 0.0))

        if "youtube_url" in updates and "yt_video_id" not in updates:
            parsed_id = extract_yt_video_id(updates["youtube_url"])
            if parsed_id:
                updates["yt_video_id"] = parsed_id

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
            conn.execute(f"UPDATE youtube_analytics SET {cols} WHERE user_id=? AND video_id=?", vals)
        return self.get_video(user_id, video_id)

    def delete_video(self, user_id: int, video_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM youtube_analytics WHERE user_id=? AND video_id=?",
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

        for col in ("channel_handle", "content_pillar", "status", "category", "visual_theme", "thumbnail_style", "hook_type", "upload_slot"):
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
            clauses.append("(lower(title) LIKE ? OR lower(visual_theme) LIKE ? OR lower(yt_video_id) LIKE ? OR lower(episode_number) LIKE ?)")
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q, like_q])

        where = " AND ".join(clauses)
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM youtube_analytics WHERE {where}", params).fetchall()

        records = [self._row_to_dict(r) for r in rows if r]
        valid_sort = {
            "views", "yt_viral_score", "avg_percentage_viewed", "stayed_to_watch_pct",
            "engagement_rate_pct", "likes", "subscribers_gained", "subs_per_1k_views",
            "upload_date", "created_at", "published_ts",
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

        records.sort(key=_sort_key, reverse=reverse)
        return records  # type: ignore[return-value]

    def get_filter_options(self, user_id: int) -> Dict[str, Any]:
        all_rows = self.list_videos(user_id)
        conn_yt = self.get_connected_yt_account(user_id)
        connected_handles = [conn_yt["handle"]] if conn_yt.get("handle") else []
        # Strictly show ONLY this logged-in user's active OAuth-connected YouTube account
        channels = list(dict.fromkeys(connected_handles))
        default_channel = connected_handles[0] if connected_handles else self._default_channel_for_user(user_id)
        return {
            "channels": channels,
            "connected_yt": conn_yt,
            "default_channel": default_channel,
            "pillars": sorted(set(CONTENT_PILLARS) | {r["content_pillar"] for r in all_rows if r.get("content_pillar")}),
            "categories": sorted(set(CATEGORIES) | {r["category"] for r in all_rows if r.get("category")}),
            "themes": sorted({r["visual_theme"] for r in all_rows if r.get("visual_theme")} or {"Default"}),
            "hooks": sorted(set(HOOK_TYPES) | {r["hook_type"] for r in all_rows if r.get("hook_type")}),
            "thumbnails": sorted(set(THUMBNAIL_STYLES) | {r["thumbnail_style"] for r in all_rows if r.get("thumbnail_style")}),
            "slots": sorted(set(UPLOAD_SLOTS) | {r["upload_slot"] for r in all_rows if r.get("upload_slot")}),
            "statuses": list(STATUSES),
        }

    def compute_kpis(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        total_videos = len(records)
        total_views = sum(safe_int(r.get("views")) for r in records)
        total_subs = sum(safe_int(r.get("subscribers_gained")) for r in records)
        avg_views = round(total_views / total_videos, 1) if total_videos else 0.0

        with_views = [r for r in records if safe_int(r.get("views")) > 0]
        avg_apv = (
            round(sum(float(r.get("avg_percentage_viewed") or 0) for r in with_views) / len(with_views), 1)
            if with_views else 0.0
        )
        avg_eng = (
            round(sum(float(r.get("engagement_rate_pct") or 0) for r in with_views) / len(with_views), 2)
            if with_views else 0.0
        )
        avg_score = (
            round(sum(float(r.get("yt_viral_score") or 0) for r in with_views) / len(with_views), 1)
            if with_views else 0.0
        )
        stayed_vals = [float(r["stayed_to_watch_pct"]) for r in records if r.get("stayed_to_watch_pct") is not None]
        avg_stayed = round(sum(stayed_vals) / len(stayed_vals), 1) if stayed_vals else None

        by_theme = self._group_metric(records, "visual_theme")
        best_theme = by_theme[0]["label"] if by_theme else "—"

        return {
            "total_videos": total_videos,
            "total_views": total_views,
            "avg_views": avg_views,
            "avg_percentage_viewed": avg_apv,
            "avg_stayed_to_watch_pct": avg_stayed,
            "avg_engagement_rate_pct": avg_eng,
            "total_subscribers_gained": total_subs,
            "avg_yt_viral_score": avg_score,
            "best_theme": best_theme,
            "viral_spikes_count": sum(1 for r in records if float(r.get("yt_viral_score") or 0) >= 70.0),
            "top_video": max(records, key=lambda r: (float(r.get("yt_viral_score") or 0), safe_int(r.get("views"))), default=None),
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
            tot_subs = sum(safe_int(i.get("subscribers_gained")) for i in items)
            stayed_vals = [float(i["stayed_to_watch_pct"]) for i in items if i.get("stayed_to_watch_pct") is not None]
            out.append({
                "label": label,
                "shorts_count": n,
                "total_views": tot_views,
                "avg_views": round(tot_views / n, 1) if n else 0.0,
                "avg_percentage_viewed": round(sum(float(i.get("avg_percentage_viewed") or 0) for i in items) / n, 1),
                "avg_stayed_to_watch_pct": round(sum(stayed_vals) / len(stayed_vals), 1) if stayed_vals else None,
                "avg_engagement_rate_pct": round(sum(float(i.get("engagement_rate_pct") or 0) for i in items) / n, 2),
                "total_subscribers_gained": tot_subs,
                "avg_yt_viral_score": round(sum(float(i.get("yt_viral_score") or 0) for i in items) / n, 1),
            })
        out.sort(key=lambda x: (x["avg_yt_viral_score"], x["avg_views"], x["shorts_count"]), reverse=True)
        return out

    def compute_breakdowns(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        chron = sorted(records, key=lambda r: (r.get("upload_date") or "", float(r.get("created_at") or 0)))
        trend = [
            {
                "label": (r.get("episode_number") or r.get("upload_date") or r.get("video_id", "")[:8]),
                "title": r.get("title", ""),
                "upload_date": r.get("upload_date", ""),
                "views": safe_int(r.get("views")),
                "yt_viral_score": float(r.get("yt_viral_score") or 0),
                "avg_percentage_viewed": float(r.get("avg_percentage_viewed") or 0),
            }
            for r in chron[-30:]
        ]
        return {
            "by_theme": self._group_metric(records, "visual_theme"),
            "by_hook": self._group_metric(records, "hook_type"),
            "by_thumbnail": self._group_metric(records, "thumbnail_style"),
            "by_pillar": self._group_metric(records, "content_pillar"),
            "by_slot": self._group_metric(records, "upload_slot"),
            "trend": trend,
        }

    @staticmethod
    def _fetch_public_yt_stats(yt_video_id: str) -> Optional[Dict[str, Any]]:
        """Public metadata fallback via yt-dlp when YouTube OAuth token only has youtube.upload scope (403 insufficientPermissions)."""
        try:
            import yt_dlp
            opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "socket_timeout": 15,
            }
            url = f"https://www.youtube.com/watch?v={yt_video_id}"
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                return None
            stats: Dict[str, Any] = {}
            if info.get("view_count") is not None:
                stats["viewCount"] = int(info["view_count"])
            if info.get("like_count") is not None:
                stats["likeCount"] = int(info["like_count"])
            if info.get("comment_count") is not None:
                stats["commentCount"] = int(info["comment_count"])
            dur_s = int(info.get("duration") or 0)
            details = {"duration": f"PT{dur_s}S"} if dur_s > 0 else {}
            return {"id": yt_video_id, "statistics": stats, "contentDetails": details} if stats else None
        except Exception:
            return None

    # --- Live YouTube Data API v3 Sync ---
    def sync_youtube_stats(
        self,
        user_id: int,
        uploader: Any,
        video_ids: Optional[List[str]] = None,
        only_due_windows: bool = False,
    ) -> Dict[str, Any]:
        """Fetch live views/likes/comments/duration via YouTube Data API v3. Never overwrites manual stayed_to_watch_pct or subscribers_gained."""
        if not getattr(uploader, "youtube_ready", False):
            return {
                "ok": False,
                "synced": 0,
                "failed": 0,
                "skipped": 0,
                "error": "YouTube Google account is not connected in Integrations.",
                "results": [],
            }

        records = self.list_videos(user_id)
        targets = [
            r for r in records
            if (r.get("yt_video_id") or "").strip()
            and (not video_ids or r["video_id"] in video_ids)
        ]

        now = time.time()
        due_map: Dict[str, Tuple[Dict[str, Any], str]] = {}
        skipped = 0
        for rec in targets:
            due_cp = ""
            if only_due_windows:
                pub_ts = float(rec.get("published_ts") or 0)
                if pub_ts <= 0:
                    skipped += 1
                    continue
                age = now - pub_ts
                cps = list(rec.get("sync_checkpoints") or [])
                for label, secs in AUTO_REFRESH_WINDOWS:
                    if age >= secs and label not in cps:
                        due_cp = label
                        break
                if not due_cp:
                    skipped += 1
                    continue
            due_map[rec["yt_video_id"]] = (rec, due_cp)

        if not due_map:
            return {
                "ok": True,
                "synced": 0,
                "failed": 0,
                "skipped": skipped,
                "total_eligible": len(targets),
                "results": [],
            }

        try:
            creds = uploader._youtube_creds()
            yt_client = build("youtube", "v3", credentials=creds, cache_discovery=False)
        except Exception as exc:
            return {
                "ok": False,
                "synced": 0,
                "failed": len(due_map),
                "skipped": skipped,
                "error": f"YouTube auth failed: {exc}",
                "results": [],
            }

        synced = 0
        failed = 0
        results: List[Dict[str, Any]] = []
        yt_ids = list(due_map.keys())

        for i in range(0, len(yt_ids), 50):
            chunk = yt_ids[i:i + 50]
            items_by_id: Dict[str, Any] = {}
            api_err = ""
            try:
                resp = yt_client.videos().list(
                    part="statistics,contentDetails",
                    id=",".join(chunk),
                ).execute()
                items_by_id = {it["id"]: it for it in (resp.get("items") or []) if it.get("id")}
            except Exception as exc:
                api_err = str(exc)
                # Fallback to public metadata via yt-dlp when OAuth token lacks `youtube.readonly` (403 insufficientPermissions)
                for yid in chunk:
                    pub_item = self._fetch_public_yt_stats(yid)
                    if pub_item:
                        items_by_id[yid] = pub_item
                if not items_by_id:
                    for yid in chunk:
                        rec, _ = due_map[yid]
                        failed += 1
                        results.append({"video_id": rec["video_id"], "yt_video_id": yid, "ok": False, "error": api_err})
                    continue

            for yid in chunk:
                rec, due_cp = due_map[yid]
                item = items_by_id.get(yid)
                if not item:
                    failed += 1
                    results.append({"video_id": rec["video_id"], "yt_video_id": yid, "ok": False, "error": "Video not found on YouTube"})
                    continue

                stats = item.get("statistics") or {}
                details = item.get("contentDetails") or {}
                upd: Dict[str, Any] = {}
                if "viewCount" in stats:
                    upd["views"] = safe_int(stats["viewCount"])
                if "likeCount" in stats:
                    upd["likes"] = safe_int(stats["likeCount"])
                if "commentCount" in stats:
                    upd["comments"] = safe_int(stats["commentCount"])
                dur_s = parse_iso8601_duration(details.get("duration") or "")
                if dur_s > 0 and float(rec.get("duration_sec") or 0) <= 0:
                    upd["duration_sec"] = dur_s

                cps = list(rec.get("sync_checkpoints") or [])
                if due_cp and due_cp not in cps:
                    cps.append(due_cp)
                upd["last_synced_at"] = format_iso_datetime(now)
                upd["sync_checkpoints_json"] = json.dumps(cps)
                upd["updated_at"] = now

                col_sql = ", ".join(f"{k}=?" for k in upd.keys())
                with self._conn() as conn:
                    conn.execute(
                        f"UPDATE youtube_analytics SET {col_sql} WHERE user_id=? AND video_id=?",
                        list(upd.values()) + [user_id, rec["video_id"]],
                    )
                synced += 1
                results.append({"video_id": rec["video_id"], "yt_video_id": yid, "ok": True, "updated_fields": list(upd.keys())})

        return {
            "ok": True,
            "synced": synced,
            "failed": failed,
            "skipped": skipped,
            "total_eligible": len(targets),
            "results": results,
        }

    # --- AI-Ready Exports (UTF-8 with BOM) ---
    def export_videos_csv(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> bytes:
        records = self.list_videos(user_id, filters=filters)
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=YT_CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for rec in records:
            writer.writerow({col: ("" if rec.get(col) is None else rec.get(col)) for col in YT_CSV_COLUMNS})
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_themes_csv(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> bytes:
        records = self.list_videos(user_id, filters=filters)
        buckets: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            buckets[(
                r.get("channel_handle") or "Unassigned",
                r.get("visual_theme") or "Default",
                r.get("thumbnail_style") or "Auto Frame",
            )].append(r)

        rows = []
        for (ch, theme, thumb), items in buckets.items():
            n = len(items)
            tot_views = sum(safe_int(i.get("views")) for i in items)
            stayed_vals = [float(i["stayed_to_watch_pct"]) for i in items if i.get("stayed_to_watch_pct") is not None]
            top_hook = Counter((i.get("hook_type") or "Demo") for i in items).most_common(1)[0][0]
            rows.append({
                "channel_handle": ch,
                "visual_theme": theme,
                "thumbnail_style": thumb,
                "shorts_count": n,
                "total_views": tot_views,
                "avg_views": round(tot_views / n, 1) if n else 0.0,
                "avg_percentage_viewed": round(sum(float(i.get("avg_percentage_viewed") or 0) for i in items) / n, 1),
                "avg_stayed_to_watch_pct": round(sum(stayed_vals) / len(stayed_vals), 1) if stayed_vals else "",
                "avg_engagement_rate_pct": round(sum(float(i.get("engagement_rate_pct") or 0) for i in items) / n, 2),
                "total_subscribers_gained": sum(safe_int(i.get("subscribers_gained")) for i in items),
                "avg_yt_viral_score": round(sum(float(i.get("yt_viral_score") or 0) for i in items) / n, 1),
                "top_hook_type": top_hook,
            })
        rows.sort(key=lambda x: (x["avg_yt_viral_score"], x["avg_views"]), reverse=True)

        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=YT_THEME_CSV_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def build_summary_json(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        records = self.list_videos(user_id, filters=filters)
        kpis = self.compute_kpis(records)
        breakdowns = self.compute_breakdowns(records)

        by_channel: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            if r.get("status") == "Posted":
                by_channel[r.get("channel_handle") or "Unassigned"].append(r)
        recent_per_channel = {}
        for ch, items in by_channel.items():
            items.sort(key=lambda x: (float(x.get("published_ts") or 0), float(x.get("created_at") or 0)), reverse=True)
            recent_per_channel[ch] = [
                {
                    "video_id": i["video_id"],
                    "yt_video_id": i.get("yt_video_id", ""),
                    "title": i.get("title", ""),
                    "upload_date": i.get("upload_date", ""),
                    "visual_theme": i.get("visual_theme", ""),
                    "hook_type": i.get("hook_type", ""),
                    "views": i.get("views", 0),
                    "avg_percentage_viewed": i.get("avg_percentage_viewed", 0.0),
                    "subscribers_gained": i.get("subscribers_gained", 0),
                    "yt_viral_score": i.get("yt_viral_score", 0.0),
                }
                for i in items[:10]
            ]

        combo_buckets: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = defaultdict(list)
        for r in records:
            combo_buckets[(
                r.get("visual_theme") or "Default",
                r.get("hook_type") or "Demo",
                r.get("thumbnail_style") or "Auto Frame",
                r.get("content_pillar") or "Core Tech Repo",
            )].append(r)

        combos = []
        for (theme, hook, thumb, pillar), items in combo_buckets.items():
            n = len(items)
            combos.append({
                "visual_theme": theme,
                "hook_type": hook,
                "thumbnail_style": thumb,
                "content_pillar": pillar,
                "shorts_count": n,
                "avg_views": round(sum(safe_int(i.get("views")) for i in items) / n, 1),
                "avg_percentage_viewed": round(sum(float(i.get("avg_percentage_viewed") or 0) for i in items) / n, 1),
                "avg_yt_viral_score": round(sum(float(i.get("yt_viral_score") or 0) for i in items) / n, 1),
            })
        combos_sorted = sorted(combos, key=lambda c: (c["avg_yt_viral_score"], c["avg_views"]), reverse=True)

        return {
            "platform": "youtube_shorts",
            "generated_at": format_iso_datetime(time.time()),
            "kpis": kpis,
            "recent_posted_per_channel": recent_per_channel,
            "top_3_winning_combos": combos_sorted[:3],
            "bottom_3_underperforming_patterns": list(reversed(combos_sorted[-3:])) if len(combos_sorted) > 1 else [],
            "best_posting_slot": breakdowns["by_slot"][0] if breakdowns["by_slot"] else None,
            "recommended_next_pillar": breakdowns["by_pillar"][0] if breakdowns["by_pillar"] else None,
        }

    def build_ai_brief_markdown(self, user_id: int, filters: Optional[Dict[str, str]] = None) -> str:
        s = self.build_summary_json(user_id, filters=filters)
        k = s["kpis"]
        lines = [
            f"# ViralOS YouTube Shorts AI Brief ({s['generated_at']})",
            "",
            "## KPI Snapshot",
            f"- Total Shorts: {k['total_videos']} | Total Views: {k['total_views']:,} | Avg Views: {k['avg_views']:,.1f}",
            f"- Avg % Viewed: {k['avg_percentage_viewed']}% | Stayed to Watch: {str(k['avg_stayed_to_watch_pct']) + '%' if k['avg_stayed_to_watch_pct'] is not None else 'N/A'} | Subs Gained: {k['total_subscribers_gained']:,}",
            f"- Avg YT Viral Score: {k['avg_yt_viral_score']}/100 | Best Theme: {k['best_theme']}",
            "",
            "## Top 3 Winning Combos",
        ]
        for idx, c in enumerate(s["top_3_winning_combos"], 1):
            lines.append(
                f"{idx}. **{c['visual_theme']}** + **{c['hook_type']}** + **{c['thumbnail_style']}** ({c['content_pillar']}) "
                f"— YT Viral Score {c['avg_yt_viral_score']}, APV {c['avg_percentage_viewed']}%, Avg Views {c['avg_views']:,.0f}"
            )
        if not s["top_3_winning_combos"]:
            lines.append("- No data yet.")

        lines.append("")
        lines.append("## Optimal Slot & Recommended Next Pillar")
        bs = s.get("best_posting_slot")
        bp = s.get("recommended_next_pillar")
        lines.append(f"- Best Slot: **{bs['label']}** (Score {bs['avg_yt_viral_score']})" if bs else "- Best Slot: N/A")
        lines.append(f"- Recommended Pillar: **{bp['label']}** (Score {bp['avg_yt_viral_score']})" if bp else "- Recommended Pillar: N/A")
        return "\n".join(lines)

    LEGACY_HARDCODED_HANDLES = ("@spideyxtech", "@spidey_official_777", "@spideyxofficial777")

    def cleanup_stale_channel_handles(self, user_id: Optional[int] = None) -> int:
        cleaned = 0
        try:
            with self._conn() as conn:
                if user_id is not None:
                    uids = [int(user_id)]
                else:
                    uids = [int(r["user_id"]) for r in conn.execute("SELECT DISTINCT user_id FROM youtube_analytics").fetchall()]
            for uid in uids:
                conn_yt = self.get_connected_yt_account(uid)
                valid_handle = (conn_yt.get("handle") or "").strip()
                with self._conn() as conn:
                    rows = conn.execute(
                        "SELECT video_id, channel_handle FROM youtube_analytics WHERE user_id=?",
                        (uid,),
                    ).fetchall()
                    for r in rows:
                        ch = (r["channel_handle"] or "").strip()
                        if ch.lower() in self.LEGACY_HARDCODED_HANDLES and ch.lower() != valid_handle.lower():
                            conn.execute(
                                "UPDATE youtube_analytics SET channel_handle=? WHERE user_id=? AND video_id=?",
                                (valid_handle, uid, r["video_id"]),
                            )
                            cleaned += 1
        except Exception:
            pass
        return cleaned

    def clear_user_records(self, user_id: int) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM youtube_analytics WHERE user_id=?", (user_id,))
            return int(cur.rowcount or 0)

    def admin_user_summary(self, user_id: int) -> Dict[str, Any]:
        recs = self.list_videos(user_id)
        conn_yt = self.get_connected_yt_account(user_id)
        return {
            "count": len(recs),
            "total_views": sum(safe_int(r.get("views")) for r in recs),
            "total_subs": sum(safe_int(r.get("subscribers_gained")) for r in recs),
            "connected_email": conn_yt.get("email", ""),
            "connected_handle": conn_yt.get("handle", ""),
        }
