"""Multi-user SQLite persistence layer for ViralOS Studio v3 (Auth + Per-User Isolation + Admin OTP)."""
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from werkzeug.security import check_password_hash, generate_password_hash


class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """Commit on success, roll back on error, and ALWAYS close the connection.

        sqlite3's own context manager only commits/rolls back; it never closes the
        handle, so every query used to leak a file descriptor.
        """
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self):
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT DEFAULT 'user',           -- 'user' | 'admin'
                    is_verified INTEGER DEFAULT 0,
                    is_active INTEGER DEFAULT 1,
                    api_secret TEXT UNIQUE NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS otp_codes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    purpose TEXT NOT NULL,              -- 'email_verify' | 'admin_otp'
                    code_hash TEXT NOT NULL,
                    target_email TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    used INTEGER DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    source_key TEXT NOT NULL,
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
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, source_key)
                );

                CREATE TABLE IF NOT EXISTS caption_templates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    creator TEXT DEFAULT 'General',
                    yt_title_prefix TEXT DEFAULT '',
                    yt_description TEXT DEFAULT '',
                    ig_caption TEXT DEFAULT '',
                    hashtags TEXT DEFAULT '#gta6 #shorts #reels #indiangaming'
                );

                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    PRIMARY KEY (user_id, key)
                );

                CREATE TABLE IF NOT EXISTS fetched_segments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    video_id TEXT NOT NULL,
                    creator TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    start_sec INTEGER DEFAULT 0,
                    end_sec INTEGER DEFAULT 0,
                    drive_file_id TEXT DEFAULT '',
                    drive_filename TEXT DEFAULT '',
                    status TEXT DEFAULT 'done',
                    error TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS activity_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER DEFAULT 0,
                    level TEXT DEFAULT 'INFO',
                    event TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "username" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN username TEXT DEFAULT ''")
            if "blocked_until" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN blocked_until REAL DEFAULT 0")
            if "block_reason" not in cols:
                conn.execute("ALTER TABLE users ADD COLUMN block_reason TEXT DEFAULT ''")
            # Backfill missing usernames for existing accounts
            for row in conn.execute("SELECT id, email, username FROM users").fetchall():
                if not (row["username"] or "").strip():
                    base = re.sub(r"[^a-z0-9_]", "_", row["email"].split("@")[0].lower())[:18] or f"user{row['id']}"
                    cand = base if len(base) >= 3 else f"{base}_{row['id']}"
                    taken = conn.execute("SELECT 1 FROM users WHERE lower(username)=? AND id!=?", (cand, row["id"])).fetchone()
                    if taken:
                        cand = f"{cand[:18]}_{row['id']}"
                    conn.execute("UPDATE users SET username=? WHERE id=?", (cand, row["id"]))

    # --- Users & Auth ---
    def ensure_default_admin(self, email: str, password: str, name: str = "Super Admin") -> Dict[str, Any]:
        email = email.strip().lower()
        existing = self.get_user_by_email(email)
        if existing:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE users SET name=?, role='admin', is_verified=1, is_active=1 WHERE id=?",
                    (name, existing["id"]),
                )
            return self.get_user_by_id(existing["id"])
        uid = self.create_user(name=name, email=email, password=password, role="admin", is_verified=True, username="spidey")
        return self.get_user_by_id(uid)

    def create_user(self, name: str, email: str, password: str, role: str = "user",
                    is_verified: bool = False, username: str = "") -> int:
        email = email.strip().lower()
        uname = re.sub(r"[^a-z0-9_]", "", (username or "").strip().lower().lstrip("@"))[:24]
        if len(uname) < 3:
            uname = re.sub(r"[^a-z0-9_]", "_", email.split("@")[0].lower())[:18] or f"user_{secrets.token_hex(3)}"
            if len(uname) < 3:
                uname = f"usr_{uname}"
        if not self.is_username_available(uname):
            uname = f"{uname[:18]}_{secrets.token_hex(2)}"
        api_secret = f"vos_{secrets.token_urlsafe(24)}"
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO users (name, username, email, password_hash, role, is_verified, is_active, blocked_until, block_reason, api_secret, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, 0, '', ?, ?)
                """,
                (name.strip(), uname, email, generate_password_hash(password), role, 1 if is_verified else 0, api_secret, time.time()),
            )
            uid = int(cur.lastrowid)
        self._seed_user_templates(uid)
        return uid

    def _seed_user_templates(self, user_id: int):
        with self._conn() as conn:
            conn.executemany(
                """
                INSERT INTO caption_templates (user_id, name, creator, yt_title_prefix, yt_description, ig_caption, hashtags)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        user_id,
                        "Shreeman Legend GTA 6 Viral",
                        "Shreeman Legend Live",
                        "Shreeman Legend GTA 6 😂🔥 | ",
                        "Shreeman Legend's funniest GTA 6 moment! Subscribe for daily viral clips.",
                        "Shreeman Legend going full desi mode in Vice City! 😂🔥 Comment below 👇",
                        "#gta6 #gtavi #shreemanlegend #indiangaming #shorts #reelsindia",
                    ),
                    (
                        user_id,
                        "CarryisLive GTA 6 Roast",
                        "CarryisLive",
                        "CarryMinati GTA 6 💀🔥 | ",
                        "CarryisLive savage moment from GTA 6 livestream! Daily viral gaming clips.",
                        "Carry in GTA 6 is pure chaos 💀😂 Tag a Carry fan 👇",
                        "#gta6 #gtavi #carryminati #carryislive #indiangaming #shorts #reelsindia",
                    ),
                ],
            )

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        u = (username or "").strip().lower().lstrip("@")
        if not u:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE lower(username) = ?", (u,)).fetchone()
            return dict(row) if row else None

    def get_user_by_identifier(self, ident: str) -> Optional[Dict[str, Any]]:
        raw = (ident or "").strip().lower()
        if "@" in raw and not raw.startswith("@"):
            return self.get_user_by_email(raw)
        return self.get_user_by_username(raw) or self.get_user_by_email(raw)

    def is_username_available(self, username: str) -> bool:
        return self.get_user_by_username(username) is None

    def set_user_block(self, user_id: int, blocked_until: float = 0.0, reason: str = "", permanent: bool = False):
        with self._conn() as conn:
            if permanent:
                conn.execute("UPDATE users SET is_active=0, blocked_until=0, block_reason=? WHERE id=?", (reason.strip(), user_id))
            elif blocked_until > time.time():
                conn.execute("UPDATE users SET is_active=1, blocked_until=?, block_reason=? WHERE id=?", (float(blocked_until), reason.strip(), user_id))
            else:
                conn.execute("UPDATE users SET is_active=1, blocked_until=0, block_reason='' WHERE id=?", (user_id,))

    def reset_user_password(self, user_id: int, new_password: str):
        with self._conn() as conn:
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), user_id))

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_api_secret(self, secret: str) -> Optional[Dict[str, Any]]:
        if not secret:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE api_secret = ? AND is_active = 1", (secret,)).fetchone()
            return dict(row) if row else None

    def verify_password(self, user: Dict[str, Any], password: str) -> bool:
        return check_password_hash(user["password_hash"], password)

    def mark_user_verified(self, user_id: int):
        with self._conn() as conn:
            conn.execute("UPDATE users SET is_verified = 1 WHERE id = ?", (user_id,))

    def list_users_admin(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT u.id, u.name, u.username, u.email, u.role, u.is_verified, u.is_active, u.blocked_until, u.block_reason, u.created_at,
                       (SELECT COUNT(*) FROM jobs j WHERE j.user_id = u.id) AS total_jobs,
                       (SELECT COUNT(*) FROM jobs j WHERE j.user_id = u.id AND j.status = 'done') AS done_jobs
                FROM users u ORDER BY u.id ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_user_admin(self, user_id: int, **fields):
        allowed = {k: v for k, v in fields.items() if k in ("role", "is_verified", "is_active")}
        if not allowed:
            return
        cols = ", ".join(f"{k} = ?" for k in allowed)
        with self._conn() as conn:
            conn.execute(f"UPDATE users SET {cols} WHERE id = ?", list(allowed.values()) + [user_id])

    def delete_user_admin(self, user_id: int):
        with self._conn() as conn:
            conn.execute("DELETE FROM jobs WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM caption_templates WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM user_settings WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM otp_codes WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    # --- OTP / Email Verification Codes ---
    def create_otp(self, user_id: int, purpose: str, target_email: str, ttl_seconds: int = 600) -> str:
        code = f"{secrets.randbelow(900000) + 100000}"
        now = time.time()
        with self._conn() as conn:
            # Invalidate previous unused codes for same user & purpose
            conn.execute("UPDATE otp_codes SET used = 1 WHERE user_id = ? AND purpose = ? AND used = 0", (user_id, purpose))
            conn.execute(
                """
                INSERT INTO otp_codes (user_id, purpose, code_hash, target_email, expires_at, used, created_at)
                VALUES (?, ?, ?, ?, ?, 0, ?)
                """,
                (user_id, purpose, generate_password_hash(code), target_email, now + ttl_seconds, now),
            )
        return code

    def verify_otp(self, user_id: int, purpose: str, code: str) -> bool:
        now = time.time()
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, code_hash, expires_at FROM otp_codes
                WHERE user_id = ? AND purpose = ? AND used = 0
                ORDER BY id DESC LIMIT 1
                """,
                (user_id, purpose),
            ).fetchone()
            if not row or row["expires_at"] < now:
                return False
            if not check_password_hash(row["code_hash"], code.strip()):
                return False
            conn.execute("UPDATE otp_codes SET used = 1 WHERE id = ?", (row["id"],))
            return True

    # --- Per-User Settings ---
    def get_setting(self, user_id: int, key: str, default: str = "") -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM user_settings WHERE user_id = ? AND key = ?", (user_id, key)).fetchone()
            return row["value"] if row else default

    def set_setting(self, user_id: int, key: str, value: str):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
                (user_id, key, str(value)),
            )

    # --- Activity Logs (Scoped per User, or Global for Admin) ---
    def log_event(self, event: str, detail: str = "", level: str = "INFO", user_id: int = 0):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO activity_logs (user_id, level, event, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, level, event, detail[:1000], time.time()),
            )

    def recent_logs(self, user_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if user_id is not None:
                rows = conn.execute(
                    "SELECT id, user_id, level, event, detail, created_at FROM activity_logs "
                    "WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                    (user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, user_id, level, event, detail, created_at FROM activity_logs "
                    "ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # --- Per-User Templates ---
    def list_templates(self, user_id: int) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM caption_templates WHERE user_id = ? ORDER BY id DESC", (user_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def add_template(self, user_id: int, name: str, creator: str, yt_prefix: str,
                     yt_desc: str, ig_cap: str, hashtags: str) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO caption_templates (user_id, name, creator, yt_title_prefix, yt_description, ig_caption, hashtags) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, name, creator, yt_prefix, yt_desc, ig_cap, hashtags),
            )
            return int(cur.lastrowid)

    def delete_template(self, user_id: int, tpl_id: int):
        with self._conn() as conn:
            conn.execute("DELETE FROM caption_templates WHERE id = ? AND user_id = ?", (tpl_id, user_id))

    # --- Per-User Jobs ---
    def is_source_processed(self, user_id: int, source_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT status FROM jobs WHERE user_id = ? AND source_key = ?", (user_id, source_key)
            ).fetchone()
            return row is not None and row["status"] in ("queued", "scheduled", "running", "pending_approval", "done")

    def source_has_job(self, user_id: int, source_key: str) -> bool:
        """True if ANY job (any status, including failed) already uses this source.

        Used by the Drive poller so a clip that failed is not silently re-queued every
        poll cycle; failed clips are retried manually from the Queue.
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE user_id = ? AND source_key = ? LIMIT 1", (user_id, source_key)
            ).fetchone()
            return row is not None

    def create_job(self, job: Dict[str, Any]):
        now = time.time()
        with self._conn() as conn:
            # A previously failed attempt for the same source is replaced by this new job,
            # so re-submitting a failed clip no longer hits the UNIQUE constraint (HTTP 500).
            conn.execute(
                "DELETE FROM jobs WHERE user_id = ? AND source_key = ? AND status = 'failed'",
                (int(job["user_id"]), job["source_key"]),
            )
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, user_id, source_key, title, yt_description, ig_caption, tags_json, platforms_json,
                    privacy, source_type, source_ref, status, scheduled_for, max_retries, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job["job_id"],
                    int(job["user_id"]),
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
        with self._conn() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE job_id = ?", list(fields.values()) + [job_id])

    def get_job(self, job_id: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            if user_id is not None:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, user_id)).fetchone()
            else:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def delete_job(self, job_id: str, user_id: Optional[int] = None):
        with self._conn() as conn:
            if user_id is not None:
                conn.execute("DELETE FROM jobs WHERE job_id = ? AND user_id = ?", (job_id, user_id))
            else:
                conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))

    def list_jobs(self, user_id: Optional[int] = None, status_filter: str = "", limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            clauses, params = [], []
            if user_id is not None:
                clauses.append("j.user_id = ?")
                params.append(user_id)
            if status_filter and status_filter != "all":
                clauses.append("j.status = ?")
                params.append(status_filter)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                f"SELECT j.*, u.email AS user_email FROM jobs j LEFT JOIN users u ON j.user_id = u.id "
                f"{where} ORDER BY j.created_at DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["platforms"] = json.loads(d.get("platforms_json") or "[]")
                d["tags"] = json.loads(d.get("tags_json") or "[]")
                out.append(d)
            return out

    def due_scheduled_jobs(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'scheduled' AND scheduled_for <= ? ORDER BY scheduled_for ASC",
                (time.time(),),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self, user_id: Optional[int] = None) -> Dict[str, Any]:
        since_24h = time.time() - 86400
        with self._conn() as conn:
            if user_id is not None:
                total = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=?", (user_id,)).fetchone()[0]
                done = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status='done'", (user_id,)).fetchone()[0]
                failed = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status='failed'", (user_id,)).fetchone()[0]
                active = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status IN ('queued','scheduled','running')", (user_id,)).fetchone()[0]
                today_done = conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND status='done' AND updated_at>=?", (user_id, since_24h)).fetchone()[0]
            else:
                total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
                done = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='done'").fetchone()[0]
                failed = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='failed'").fetchone()[0]
                active = conn.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','scheduled','running')").fetchone()[0]
                today_done = conn.execute("SELECT COUNT(*) FROM jobs WHERE status='done' AND updated_at>=?", (since_24h,)).fetchone()[0]
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            verified_users = conn.execute("SELECT COUNT(*) FROM users WHERE is_verified=1").fetchone()[0]
        finished = done + failed
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "active": active,
            "today_done": today_done,
            "daily_goal": 6,
            "success_rate": round((done / finished) * 100, 1) if finished else 100.0,
            "total_users": total_users,
            "verified_users": verified_users,
        }

    # ---------- Fetched Raw Segments (Zero-Duplicate Registry) ----------
    def has_fetched_segment(self, user_id: int, video_id: str, start_sec: int, tolerance_sec: int = 90) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM fetched_segments WHERE user_id=? AND video_id=? AND status='done' AND ABS(start_sec - ?) <= ? LIMIT 1",
                (user_id, video_id, int(start_sec), int(tolerance_sec)),
            ).fetchone()
            return row is not None

    def record_fetched_segment(
        self,
        user_id: int,
        video_id: str,
        creator: str,
        title: str,
        start_sec: int,
        end_sec: int,
        drive_file_id: str,
        drive_filename: str,
        status: str = "done",
        error: str = "",
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO fetched_segments (user_id, video_id, creator, title, start_sec, end_sec, drive_file_id, drive_filename, status, error, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, video_id, creator, title, int(start_sec), int(end_sec), drive_file_id, drive_filename, status, error, time.time()),
            )
            return int(cur.lastrowid)

    def list_fetched_segments(self, user_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM fetched_segments WHERE user_id=? ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_fetched_segment(self, seg_id: int, user_id: int):
        with self._conn() as conn:
            conn.execute("DELETE FROM fetched_segments WHERE id=? AND user_id=?", (seg_id, user_id))
