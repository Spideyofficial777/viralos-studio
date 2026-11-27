"""SQLite persistence layer for ViralOS Flask Pro."""
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path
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
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    source_key TEXT UNIQUE,
                    title TEXT NOT NULL,
                    yt_description TEXT DEFAULT '',
                    ig_caption TEXT DEFAULT '',
                    tags_json TEXT DEFAULT '[]',
                    platforms_json TEXT DEFAULT '["youtube","instagram"]',
                    privacy TEXT DEFAULT 'public',
                    source_type TEXT DEFAULT 'api',
                    source_ref TEXT DEFAULT '',
                    thumbnail TEXT DEFAULT '',
                    duration_sec REAL DEFAULT 0,
                    status TEXT DEFAULT 'queued',
                    scheduled_for REAL DEFAULT 0,
                    retry_count INTEGER DEFAULT 0,
                    max_retries INTEGER DEFAULT 3,
                    youtube_url TEXT DEFAULT '',
                    instagram_id TEXT DEFAULT '',
                    error TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS caption_templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    creator TEXT DEFAULT 'General',
                    yt_title_prefix TEXT DEFAULT '',
                    yt_description TEXT DEFAULT '',
                    ig_caption TEXT DEFAULT '',
                    hashtags TEXT DEFAULT '#gta6 #shorts #reels #indiangaming'
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT DEFAULT 'INFO',
                    event TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )
            # Seed starter creator templates if empty
            cnt = conn.execute("SELECT COUNT(*) FROM caption_templates").fetchone()[0]
            if cnt == 0:
                conn.executemany(
                    """
                    INSERT INTO caption_templates (name, creator, yt_title_prefix, yt_description, ig_caption, hashtags)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            "Shreeman Legend GTA 6 Viral",
                            "Shreeman Legend Live",
                            "Shreeman Legend GTA 6 😂🔥 | ",
                            "Shreeman Legend's funniest GTA 6 moment! Subscribe for daily viral clips.",
                            "Shreeman Legend going full desi mode in Vice City! 😂🔥 Comment your favorite moment 👇",
                            "#gta6 #gtavi #shreemanlegend #indiangaming #shorts #reelsindia",
                        ),
                        (
                            "CarryisLive GTA 6 Roast",
                            "CarryisLive",
                            "CarryMinati GTA 6 💀🔥 | ",
                            "CarryisLive savage moment from GTA 6 livestream! Daily viral gaming clips.",
                            "Carry in GTA 6 is pure chaos 💀😂 Tag a Carry fan 👇",
                            "#gta6 #gtavi #carryminati #carryislive #indiangaming #shorts #reelsindia",
                        ),
                        (
                            "General Gaming Viral Short",
                            "General",
                            "Insane GTA 6 Moment 🔥 | ",
                            "Daily top viral GTA 6 clips in 1080p vertical format!",
                            "Watch till the end! 🔥🎮 Follow for 6 daily viral gaming clips 👇",
                            "#gta6 #gaming #viralclips #shorts #reels",
                        ),
                    ],
                )

    # --- Settings ---
    def get_setting(self, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def get_all_settings(self) -> Dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    # --- Activity Logs ---
    def log_event(self, event: str, detail: str = "", level: str = "INFO"):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO activity_logs (level, event, detail, created_at) VALUES (?, ?, ?, ?)",
                (level, event, detail[:1000], time.time()),
            )

    def recent_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, level, event, detail, created_at FROM activity_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Templates ---
    def list_templates(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM caption_templates ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def add_template(self, name: str, creator: str, yt_prefix: str, yt_desc: str, ig_cap: str, hashtags: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO caption_templates (name, creator, yt_title_prefix, yt_description, ig_caption, hashtags) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (name, creator, yt_prefix, yt_desc, ig_cap, hashtags),
            )
            return int(cur.lastrowid)

    def delete_template(self, tpl_id: int):
        with self._conn() as conn:
            conn.execute("DELETE FROM caption_templates WHERE id = ?", (tpl_id,))

    # --- Jobs ---
    def is_source_processed(self, source_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE source_key = ?", (source_key,)).fetchone()
            return row is not None and row["status"] in ("queued", "scheduled", "running", "done")

    def create_job(self, job: Dict[str, Any]):
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, source_key, title, yt_description, ig_caption, tags_json, platforms_json,
                    privacy, source_type, source_ref, status, scheduled_for, max_retries, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["job_id"],
                    job["source_key"],
                    job["title"],
                    job.get("yt_description", ""),
                    job.get("ig_caption", ""),
                    json.dumps(job.get("tags", ["gta6", "shorts", "gaming"])),
                    json.dumps(job.get("platforms", ["youtube", "instagram"])),
                    job.get("privacy", "public"),
                    job.get("source_type", "api"),
                    job.get("source_ref", ""),
                    job.get("status", "queued"),
                    float(job.get("scheduled_for", 0) or 0),
                    int(job.get("max_retries", 3)),
                    now,
                    now,
                ),
            )

    def update_job(self, job_id: str, **fields):
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self._conn() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE job_id = ?", vals)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def delete_job(self, job_id: str):
        with self._conn() as conn:
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))

    def list_jobs(self, status_filter: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if status_filter and status_filter != "all":
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status_filter, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["platforms"] = json.loads(d.get("platforms_json") or "[]")
                d["tags"] = json.loads(d.get("tags_json") or "[]")
                out.append(d)
            return out

    def due_scheduled_jobs(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'scheduled' AND scheduled_for <= ? ORDER BY scheduled_for ASC",
                (now,),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> Dict[str, Any]:
        since_24h = time.time() - 86400
        with self._conn() as conn:
            total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            done = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'done'").fetchone()[0]
            failed = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'failed'").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','scheduled','running')").fetchone()[0]
            today_done = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'done' AND updated_at >= ?", (since_24h,)
            ).fetchone()[0]
        finished = done + failed
        rate = round((done / finished) * 100, 1) if finished else 100.0
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "active": active,
            "today_done": today_done,
            "daily_goal": 6,
            "success_rate": rate,
        }
