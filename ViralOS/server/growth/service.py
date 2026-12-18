"""ViralOS Growth & Health Engine.

Implements:
1. Auto Disk Guard & Token/Cookie Expiry Health Alerts
2. Analytics-Based Smart Peak-Time Auto-Scheduler
3. Winner Clip Auto Cross-Post & Evergreen Repost Engine
4. Auto Hook & Hashtag A/B Insights
5. Automated Daily Performance & Health Digest
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("viralos.growth")

DEFAULT_PEAK_HOURS = [8, 19, 21]  # Proven IST morning + evening peaks
URGENCY_WORDS = re.compile(
    r"\b(wait|secret|insane|clutch|never|stop|watch|crazy|shocking|hack|viral|1v\d|op|broken|wtf|omg)\b",
    re.IGNORECASE,
)
HASHTAG_RE = re.compile(r"#([A-Za-z0-9_]{2,40})")


class GrowthService:
    """Centralized growth automation, health monitoring, smart scheduling, and hook analytics."""

    def __init__(
        self,
        db: Any,
        ig_store: Any,
        storage_cleaner: Any,
        data_dir: Path,
        get_user_uploaders: Callable[[int], Any],
        get_user_mailsetu: Callable[[int], Any],
        spawn_job_fn: Optional[Callable[[str], None]] = None,
    ):
        self.db = db
        self.ig_store = ig_store
        self.storage_cleaner = storage_cleaner
        self.data_dir = Path(data_dir)
        self.get_user_uploaders = get_user_uploaders
        self.get_user_mailsetu = get_user_mailsetu
        self.spawn_job_fn = spawn_job_fn

    # ------------------------------------------------------------------
    # Settings Helpers
    # ------------------------------------------------------------------
    def get_settings(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        return {
            "auto_disk_guard": self.db.get_setting(uid, "auto_disk_guard", "true") == "true",
            "disk_limit_mb": float(self.db.get_setting(uid, "disk_limit_mb", "500") or 500),
            "smart_peak_scheduling": self.db.get_setting(uid, "smart_peak_scheduling", "false") == "true",
            "tz_offset_min": int(float(self.db.get_setting(uid, "tz_offset_min", "330") or 330)),
            "yt_auto_comment_enabled": self.db.get_setting(uid, "yt_auto_comment_enabled", "false") == "true",
            "yt_auto_comment_text": self.db.get_setting(uid, "yt_auto_comment_text", "") or "",
            "auto_crosspost_winners": self.db.get_setting(uid, "auto_crosspost_winners", "false") == "true",
            "daily_digest_enabled": self.db.get_setting(uid, "daily_digest_enabled", "false") == "true",
            "health_alerts_enabled": self.db.get_setting(uid, "health_alerts_enabled", "true") == "true",
        }

    def save_settings(self, user_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        uid = int(user_id)
        bool_keys = (
            "auto_disk_guard",
            "smart_peak_scheduling",
            "yt_auto_comment_enabled",
            "auto_crosspost_winners",
            "daily_digest_enabled",
            "health_alerts_enabled",
        )
        for k in bool_keys:
            if k in payload:
                val = payload[k]
                is_true = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
                self.db.set_setting(uid, k, "true" if is_true else "false")
        if "yt_auto_comment_text" in payload:
            self.db.set_setting(uid, "yt_auto_comment_text", str(payload["yt_auto_comment_text"] or "").strip()[:1000])
        if "disk_limit_mb" in payload:
            try:
                v = max(0.0, min(100000.0, float(payload["disk_limit_mb"] or 0)))
                self.db.set_setting(uid, "disk_limit_mb", str(int(v)))
            except (TypeError, ValueError):
                pass
        if "tz_offset_min" in payload:
            try:
                tz = max(-720, min(840, int(float(payload["tz_offset_min"]))))
                self.db.set_setting(uid, "tz_offset_min", str(tz))
            except (TypeError, ValueError):
                pass
        return self.get_settings(uid)

    # ------------------------------------------------------------------
    # 1. Auto Disk Guard + Token & Cookie Health Alerts
    # ------------------------------------------------------------------
    def get_health_report(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        settings = self.get_settings(uid)
        disk = self.storage_cleaner.disk_usage_snapshot(limit_mb=settings["disk_limit_mb"])

        alerts: List[str] = []
        if disk["status"] == "critical":
            alerts.append(
                f"Critical storage usage: {disk['used_mb']} MB / {disk['total_mb']} MB ({disk['used_pct']}%). "
                "Clean unused files to prevent auto-post crashes."
            )
        elif disk["status"] == "warning":
            alerts.append(
                f"High storage usage: {disk['used_mb']} MB / {disk['total_mb']} MB ({disk['used_pct']}%)."
            )

        # Check expiring Instagram tokens (within 5 days)
        expiring_ig: List[Dict[str, Any]] = []
        if self.ig_store is not None:
            try:
                all_exp = self.ig_store.list_accounts_expiring_soon(days_before_expiry=5)
                now = time.time()
                for acc in all_exp:
                    if int(acc.get("user_id") or 0) != uid:
                        continue
                    exp_ts = float(acc.get("token_expires_at") or 0)
                    days_left = max(0.0, (exp_ts - now) / 86400.0) if exp_ts else 0.0
                    expiring_ig.append({
                        "username": acc.get("username") or acc.get("instagram_id") or "",
                        "days_left": round(days_left, 1),
                    })
                    alerts.append(
                        f"Instagram account @{acc.get('username') or acc.get('instagram_id')} token expires in {days_left:.1f} day(s)."
                    )
            except Exception as exc:
                log.warning("IG expiry check warning (uid=%s): %s", uid, exc)

        # Check yt_cookies_<uid>.txt age
        cookie_path = self.data_dir / f"yt_cookies_{uid}.txt"
        cookie_info: Dict[str, Any] = {"present": cookie_path.exists(), "age_days": None, "status": "ok"}
        if cookie_path.exists():
            try:
                age_days = (time.time() - cookie_path.stat().st_mtime) / 86400.0
                cookie_info["age_days"] = round(age_days, 1)
                if age_days >= 14.0:
                    cookie_info["status"] = "warning"
                    alerts.append(
                        f"YouTube cookies file (yt_cookies_{uid}.txt) is {age_days:.0f} days old — refresh soon to avoid fetcher errors."
                    )
            except OSError:
                pass
        else:
            cookie_info["status"] = "missing"

        # Failed jobs count
        failed_jobs = self.db.list_jobs(user_id=uid, status_filter="failed", limit=100)
        if failed_jobs:
            alerts.append(f"{len(failed_jobs)} failed clip(s) waiting in Studio queue — use Retry All Failed.")

        overall = "ok"
        if disk["status"] == "critical" or any("expires in 0." in a for a in alerts):
            overall = "critical"
        elif alerts:
            overall = "warning"

        return {
            "overall": overall,
            "disk": disk,
            "expiring_ig_accounts": expiring_ig,
            "yt_cookies": cookie_info,
            "failed_jobs_count": len(failed_jobs),
            "alerts": alerts,
        }

    def maybe_run_health_alerts(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        settings = self.get_settings(uid)
        disk_action: Dict[str, Any] = {"action_taken": False}
        if settings["auto_disk_guard"]:
            disk_action = self.storage_cleaner.run_disk_guard(limit_mb=settings["disk_limit_mb"])
            if disk_action.get("action_taken"):
                self.db.log_event(
                    "growth.disk_guard",
                    f"Auto Disk Guard reclaimed space: {disk_action['before']['used_mb']} MB -> {disk_action['after']['used_mb']} MB",
                    user_id=uid,
                )

        report = self.get_health_report(uid)
        if not settings["health_alerts_enabled"] or not report["alerts"]:
            return {"report": report, "disk_action": disk_action, "email_sent": False}

        now = time.time()
        last_sent = float(self.db.get_setting(uid, "growth_last_health_alert_ts", "0") or 0)
        if now - last_sent < 86400:
            return {"report": report, "disk_action": disk_action, "email_sent": False}

        recipient = self._resolve_user_email(uid)
        if not recipient:
            return {"report": report, "disk_action": disk_action, "email_sent": False}

        try:
            mail = self.get_user_mailsetu(uid)
            if mail and mail.configured():
                mail.send_health_alert(report["alerts"], disk_info=report["disk"], recipient=recipient)
                self.db.set_setting(uid, "growth_last_health_alert_ts", str(int(now)))
                self.db.log_event("growth.health_alert", f"Sent health alert ({len(report['alerts'])} warning(s))", user_id=uid)
                return {"report": report, "disk_action": disk_action, "email_sent": True}
        except Exception as exc:
            log.warning("Health alert email warning (uid=%s): %s", uid, exc)

        return {"report": report, "disk_action": disk_action, "email_sent": False}

    # ------------------------------------------------------------------
    # Analytics Data Helper (reads jobs + ig_posts + yt_videos safely)
    # ------------------------------------------------------------------
    def _load_job_metrics(self, user_id: int) -> List[Dict[str, Any]]:
        uid = int(user_id)
        jobs = self.db.list_jobs(user_id=uid, status_filter="done", limit=300)
        ig_views_by_media: Dict[str, Dict[str, float]] = {}
        yt_views_by_vid: Dict[str, Dict[str, float]] = {}

        db_path = getattr(self.db, "db_path", None)
        if db_path and Path(db_path).exists():
            try:
                conn = sqlite3.connect(str(db_path), timeout=10)
                conn.row_factory = sqlite3.Row
                try:
                    tables = {
                        r[0]
                        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                    if "ig_posts" in tables:
                        for r in conn.execute(
                            "SELECT ig_media_id, views, likes, comments, shares, saves FROM ig_posts WHERE user_id = ?",
                            (uid,),
                        ).fetchall():
                            mid = str(r["ig_media_id"] or "")
                            if mid:
                                ig_views_by_media[mid] = {
                                    "views": float(r["views"] or 0),
                                    "likes": float(r["likes"] or 0),
                                    "comments": float(r["comments"] or 0),
                                    "shares": float(r["shares"] or 0),
                                    "saves": float(r["saves"] or 0),
                                }
                    if "yt_videos" in tables:
                        for r in conn.execute(
                            "SELECT youtube_video_id, views, likes, comments FROM yt_videos WHERE user_id = ?",
                            (uid,),
                        ).fetchall():
                            vid = str(r["youtube_video_id"] or "")
                            if vid:
                                yt_views_by_vid[vid] = {
                                    "views": float(r["views"] or 0),
                                    "likes": float(r["likes"] or 0),
                                    "comments": float(r["comments"] or 0),
                                }
                finally:
                    conn.close()
            except Exception as exc:
                log.warning("Growth metrics read warning (uid=%s): %s", uid, exc)

        enriched: List[Dict[str, Any]] = []
        for j in jobs:
            ig_id = str(j.get("instagram_id") or "")
            yt_url = str(j.get("youtube_url") or "")
            yt_vid = ""
            for marker in ("/shorts/", "v=", "youtu.be/"):
                if marker in yt_url:
                    yt_vid = yt_url.split(marker, 1)[1].split("?", 1)[0].split("&", 1)[0].split("/", 1)[0]
                    break
            ig_m = ig_views_by_media.get(ig_id, {})
            yt_m = yt_views_by_vid.get(yt_vid, {})
            total_views = ig_m.get("views", 0.0) + yt_m.get("views", 0.0)
            total_eng = (
                ig_m.get("likes", 0.0)
                + ig_m.get("comments", 0.0) * 2.0
                + ig_m.get("shares", 0.0) * 3.0
                + ig_m.get("saves", 0.0) * 2.0
                + yt_m.get("likes", 0.0)
                + yt_m.get("comments", 0.0) * 2.0
            )
            score = total_views + total_eng * 5.0
            row = dict(j)
            row["total_views"] = int(total_views)
            row["ig_views"] = int(ig_m.get("views", 0.0))
            row["yt_views"] = int(yt_m.get("views", 0.0))
            row["engagement_score"] = round(score, 1)
            enriched.append(row)
        return enriched

    # ------------------------------------------------------------------
    # 2. Analytics-Based Smart Peak-Time Auto-Scheduler
    # ------------------------------------------------------------------
    def recommend_peak_slots(self, user_id: int, tz_offset_min: Optional[int] = None) -> Dict[str, Any]:
        uid = int(user_id)
        if tz_offset_min is None:
            tz_offset_min = self.get_settings(uid)["tz_offset_min"]
        tz = timezone(timedelta(minutes=int(tz_offset_min)))

        enriched = self._load_job_metrics(uid)
        hour_scores: Dict[int, List[float]] = {}
        for item in enriched:
            ts = float(item.get("updated_at") or item.get("created_at") or 0)
            if ts <= 0:
                continue
            hr = datetime.fromtimestamp(ts, tz=tz).hour
            # Weight by score (min 1.0 so publishing cadence counts even before insights arrive)
            val = max(1.0, float(item.get("engagement_score") or 0.0))
            hour_scores.setdefault(hr, []).append(val)

        if len(enriched) >= 5 and len(hour_scores) >= 2:
            ranked = sorted(
                (
                    {
                        "hour": hr,
                        "label": f"{hr:02d}:00",
                        "avg_score": round(sum(vals) / len(vals), 1),
                        "posts": len(vals),
                    }
                    for hr, vals in hour_scores.items()
                ),
                key=lambda x: (x["avg_score"], x["posts"]),
                reverse=True,
            )
            top_slots = ranked[:3]
            source = "analytics"
        else:
            top_slots = [
                {"hour": h, "label": f"{h:02d}:00", "avg_score": 0.0, "posts": len(hour_scores.get(h, []))}
                for h in DEFAULT_PEAK_HOURS
            ]
            source = "default_ist_peaks"

        next_ts = self.compute_next_smart_slot(uid, tz_offset_min=tz_offset_min, _cached_slots=top_slots)
        return {
            "source": source,
            "tz_offset_min": int(tz_offset_min),
            "peak_slots": top_slots,
            "next_slot_ts": next_ts,
            "next_slot_local": datetime.fromtimestamp(next_ts, tz=tz).strftime("%Y-%m-%d %H:%M"),
        }

    def compute_next_smart_slot(
        self,
        user_id: int,
        min_gap_sec: int = 3600,
        tz_offset_min: Optional[int] = None,
        _cached_slots: Optional[List[Dict[str, Any]]] = None,
    ) -> float:
        uid = int(user_id)
        if tz_offset_min is None:
            tz_offset_min = self.get_settings(uid)["tz_offset_min"]
        tz = timezone(timedelta(minutes=int(tz_offset_min)))

        if _cached_slots is None:
            slots = self.recommend_peak_slots(uid, tz_offset_min=tz_offset_min)["peak_slots"]
        else:
            slots = _cached_slots
        peak_hours = sorted({int(s["hour"]) for s in slots}) or list(DEFAULT_PEAK_HOURS)

        existing_sched = [
            float(j.get("scheduled_for") or 0)
            for j in self.db.list_jobs(user_id=uid, status_filter="scheduled", limit=200)
            if float(j.get("scheduled_for") or 0) > time.time() - min_gap_sec
        ]

        now_dt = datetime.now(tz=tz)
        now_ts = now_dt.timestamp()
        # Search up to 14 days ahead for the earliest non-clashing peak slot
        for day_offset in range(0, 14):
            base_day = (now_dt + timedelta(days=day_offset)).replace(minute=0, second=0, microsecond=0)
            for hr in peak_hours:
                cand_dt = base_day.replace(hour=hr)
                cand_ts = cand_dt.timestamp()
                if cand_ts < now_ts + 120:  # at least 2 minutes in the future
                    continue
                if any(abs(cand_ts - ex) < min_gap_sec for ex in existing_sched):
                    continue
                return cand_ts

        # Fallback: 1 hour after the latest scheduled job
        latest = max(existing_sched, default=now_ts)
        return max(now_ts + 300, latest + min_gap_sec)

    # ------------------------------------------------------------------
    # 3. Winner Clip Cross-Post & Evergreen Repost Engine
    # ------------------------------------------------------------------
    def find_crosspost_candidates(self, user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        uid = int(user_id)
        enriched = self._load_job_metrics(uid)
        candidates: List[Dict[str, Any]] = []
        for j in enriched:
            if not (j.get("source_ref") or "").strip():
                continue
            has_yt = bool((j.get("youtube_url") or "").strip())
            has_ig = bool((j.get("instagram_id") or "").strip())
            if has_yt and not has_ig:
                candidates.append({
                    "job_id": j["job_id"],
                    "title": j.get("title") or "Untitled Clip",
                    "missing_platform": "instagram",
                    "youtube_url": j.get("youtube_url") or "",
                    "total_views": j["total_views"],
                    "engagement_score": j["engagement_score"],
                })
            elif has_ig and not has_yt:
                candidates.append({
                    "job_id": j["job_id"],
                    "title": j.get("title") or "Untitled Clip",
                    "missing_platform": "youtube",
                    "instagram_id": j.get("instagram_id") or "",
                    "total_views": j["total_views"],
                    "engagement_score": j["engagement_score"],
                })
        candidates.sort(key=lambda x: (x["engagement_score"], x["total_views"]), reverse=True)
        return candidates[:limit]

    def find_evergreen_repost_candidates(
        self,
        user_id: int,
        min_age_days: int = 30,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        uid = int(user_id)
        cutoff = time.time() - (max(1, int(min_age_days)) * 86400)
        enriched = self._load_job_metrics(uid)
        out: List[Dict[str, Any]] = []
        for j in enriched:
            if not (j.get("source_ref") or "").strip():
                continue
            if str(j.get("source_key") or "").startswith("repost:"):
                continue
            created = float(j.get("created_at") or 0)
            if created <= 0 or created > cutoff:
                continue
            age_days = round((time.time() - created) / 86400.0, 1)
            out.append({
                "job_id": j["job_id"],
                "title": j.get("title") or "Untitled Clip",
                "age_days": age_days,
                "total_views": j["total_views"],
                "engagement_score": j["engagement_score"],
                "youtube_url": j.get("youtube_url") or "",
                "instagram_id": j.get("instagram_id") or "",
            })
        out.sort(key=lambda x: (x["engagement_score"], x["total_views"], x["age_days"]), reverse=True)
        return out[:limit]

    def trigger_evergreen_repost(
        self,
        user_id: int,
        orig_job_id: str,
        *,
        new_title: Optional[str] = None,
        new_ig_caption: Optional[str] = None,
        platforms: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        uid = int(user_id)
        orig = self.db.get_job(orig_job_id, user_id=uid)
        if not orig:
            raise ValueError("Original clip not found.")
        if not (orig.get("source_ref") or "").strip():
            raise ValueError("Original clip has no reusable source reference.")

        new_job_id = uuid.uuid4().hex[:16]
        source_key = f"repost:{orig_job_id}:{int(time.time())}"
        plats = [p for p in (platforms or json.loads(orig.get("platforms_json") or '["youtube","instagram"]')) if p in ("youtube", "instagram")]
        if not plats:
            plats = ["youtube", "instagram"]
        tags = json.loads(orig.get("tags_json") or '["shorts","reels","gaming"]')
        sched_ts = self.compute_next_smart_slot(uid)

        self.db.create_job({
            "job_id": new_job_id,
            "user_id": uid,
            "source_key": source_key,
            "title": (new_title or orig.get("title") or "Repost Clip").strip()[:100],
            "yt_description": orig.get("yt_description") or "",
            "ig_caption": (new_ig_caption or orig.get("ig_caption") or "").strip(),
            "tags": tags,
            "platforms": plats,
            "privacy": orig.get("privacy") or "public",
            "source_type": orig.get("source_type") or "drive",
            "source_ref": orig.get("source_ref") or "",
            "cover_ref": orig.get("cover_ref") or "",
            "campaign_meta_json": orig.get("campaign_meta_json") or "",
            "status": "scheduled",
            "scheduled_for": sched_ts,
            "max_retries": int(orig.get("max_retries") or 3),
        })
        self.db.log_event(
            "growth.evergreen_repost",
            f"Scheduled evergreen repost {new_job_id} from {orig_job_id} for {','.join(plats)}",
            user_id=uid,
        )
        return {
            "job_id": new_job_id,
            "original_job_id": orig_job_id,
            "status": "scheduled",
            "scheduled_for": sched_ts,
            "platforms": plats,
        }

    def run_auto_crosspost_winners(self, user_id: int, max_per_run: int = 2) -> Dict[str, Any]:
        uid = int(user_id)
        up = self.get_user_uploaders(uid)
        candidates = self.find_crosspost_candidates(uid, limit=10)
        queued: List[str] = []
        for c in candidates:
            if len(queued) >= max_per_run:
                break
            target_plat = c["missing_platform"]
            if target_plat == "instagram" and not getattr(up, "instagram_ready", False):
                continue
            if target_plat == "youtube" and not getattr(up, "youtube_ready", False):
                continue
            job = self.db.get_job(c["job_id"], user_id=uid)
            if not job:
                continue
            plats = json.loads(job.get("platforms_json") or "[]")
            if target_plat not in plats:
                plats.append(target_plat)
            self.db.update_job(
                c["job_id"],
                platforms_json=json.dumps(plats),
                status="scheduled",
                scheduled_for=time.time() + (len(queued) * 30) + 10,
                error=f"Auto cross-posting winner to {target_plat}...",
            )
            queued.append(c["job_id"])
            self.db.log_event(
                "growth.auto_crosspost",
                f"Queued winner {c['job_id']} for {target_plat} cross-post",
                user_id=uid,
            )
        return {"queued": queued, "count": len(queued)}

    # ------------------------------------------------------------------
    # 4. Auto Hook & Hashtag A/B Insights
    # ------------------------------------------------------------------
    def compute_hook_insights(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        enriched = self._load_job_metrics(uid)

        buckets: Dict[str, List[float]] = {
            "Question Hook (?)": [],
            "Number / Stat Hook (1v4, Top 3)": [],
            "Urgency / Power Word (!, Clutch, Wait)": [],
            "Short Punchy Title (<=45 chars)": [],
            "Detailed Title (>45 chars)": [],
        }
        hashtag_perf: Dict[str, List[float]] = {}

        for j in enriched:
            title = (j.get("title") or "").strip()
            caption = f"{title} {j.get('ig_caption') or ''} {j.get('yt_description') or ''}"
            views = float(j.get("total_views") or 0)

            if "?" in title:
                buckets["Question Hook (?)"].append(views)
            if re.search(r"\d", title):
                buckets["Number / Stat Hook (1v4, Top 3)"].append(views)
            if "!" in title or URGENCY_WORDS.search(title):
                buckets["Urgency / Power Word (!, Clutch, Wait)"].append(views)
            if len(title) <= 45:
                buckets["Short Punchy Title (<=45 chars)"].append(views)
            else:
                buckets["Detailed Title (>45 chars)"].append(views)

            seen_tags = set()
            for m in HASHTAG_RE.findall(caption):
                tag = "#" + m.lower()
                if tag not in seen_tags:
                    seen_tags.add(tag)
                    hashtag_perf.setdefault(tag, []).append(views)

        hook_rows = []
        for label, vals in buckets.items():
            if not vals:
                continue
            hook_rows.append({
                "style": label,
                "clips": len(vals),
                "avg_views": round(sum(vals) / len(vals), 1),
                "max_views": int(max(vals)),
            })
        hook_rows.sort(key=lambda x: (x["avg_views"], x["clips"]), reverse=True)

        top_hashtags = sorted(
            (
                {
                    "tag": tag,
                    "clips": len(vals),
                    "avg_views": round(sum(vals) / len(vals), 1),
                }
                for tag, vals in hashtag_perf.items()
            ),
            key=lambda x: (x["avg_views"], x["clips"]),
            reverse=True,
        )[:10]

        best_style = hook_rows[0]["style"] if hook_rows else "Publish 3+ clips to unlock hook A/B insights"
        return {
            "total_analyzed_clips": len(enriched),
            "best_hook_style": best_style,
            "hook_styles": hook_rows,
            "top_hashtags": top_hashtags,
        }

    # ------------------------------------------------------------------
    # 5. Automated Daily Performance & Health Digest
    # ------------------------------------------------------------------
    def _resolve_user_email(self, user_id: int) -> str:
        uid = int(user_id)
        notify_to = (self.db.get_setting(uid, "notify_email_to", "") or "").strip()
        if notify_to:
            return notify_to
        user = self.db.get_user_by_id(uid)
        return (user or {}).get("email") or ""

    def build_daily_digest_payload(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        stats = self.db.stats(user_id=uid)
        recent = self.db.list_jobs(user_id=uid, limit=10)
        health = self.get_health_report(uid)
        enriched = self._load_job_metrics(uid)
        top_clip = max(enriched, key=lambda x: x["total_views"], default=None)

        dm_leads = 0
        if self.ig_store is not None:
            try:
                dm_leads = len(self.ig_store.list_leads(uid, limit=500))
            except Exception:
                pass

        return {
            "stats": stats,
            "recent_jobs": recent,
            "growth_summary": {
                "disk_used_mb": health["disk"]["used_mb"],
                "disk_total_mb": health["disk"]["total_mb"],
                "disk_used_pct": health["disk"]["used_pct"],
                "alerts_count": len(health["alerts"]),
                "alerts": health["alerts"],
                "top_clip_title": (top_clip or {}).get("title") or "—",
                "top_clip_views": (top_clip or {}).get("total_views") or 0,
                "ig_leads_total": dm_leads,
            },
        }

    def maybe_send_daily_digest(self, user_id: int, force: bool = False) -> Dict[str, Any]:
        uid = int(user_id)
        settings = self.get_settings(uid)
        if not force and not settings["daily_digest_enabled"]:
            return {"sent": False, "reason": "disabled"}

        now = time.time()
        last_ts = float(self.db.get_setting(uid, "growth_last_digest_ts", "0") or 0)
        if not force and (now - last_ts < 86400):
            return {"sent": False, "reason": "cooldown"}

        recipient = self._resolve_user_email(uid)
        if not recipient:
            return {"sent": False, "reason": "no_recipient"}

        payload = self.build_daily_digest_payload(uid)
        mail = self.get_user_mailsetu(uid)
        if not mail or not mail.configured():
            return {"sent": False, "reason": "mail_not_configured"}

        mail.send_daily_digest(
            payload["stats"],
            payload["recent_jobs"],
            recipient=recipient,
            growth_summary=payload["growth_summary"],
        )
        self.db.set_setting(uid, "growth_last_digest_ts", str(int(now)))
        self.db.log_event("growth.daily_digest", f"Sent daily health & performance digest to {recipient}", user_id=uid)
        return {"sent": True, "recipient": recipient, "summary": payload["growth_summary"]}

    # ------------------------------------------------------------------
    # Periodic Background Tick (called every ~30 min per active user)
    # ------------------------------------------------------------------
    def run_periodic_checks(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        out: Dict[str, Any] = {}
        try:
            out["health"] = self.maybe_run_health_alerts(uid)
        except Exception as exc:
            log.warning("Growth periodic health check error (uid=%s): %s", uid, exc)
        try:
            if self.get_settings(uid)["auto_crosspost_winners"]:
                out["crosspost"] = self.run_auto_crosspost_winners(uid, max_per_run=1)
        except Exception as exc:
            log.warning("Growth auto-crosspost error (uid=%s): %s", uid, exc)
        try:
            out["digest"] = self.maybe_send_daily_digest(uid, force=False)
        except Exception as exc:
            log.warning("Growth daily digest error (uid=%s): %s", uid, exc)
        return out
