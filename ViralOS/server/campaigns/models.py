"""SQLite schema & thread-safe per-user / per-account isolated persistence for Zero-Touch Campaigns."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_PUBLIC_REPLIES: List[str] = [
    "Sent to your DM! Check your inbox 🚀",
    "Just dropped the link in your DMs! 🔥",
    "Check your messages — sent it right over ⚡",
    "Link is waiting in your DM! 🙌",
    "Done! Sent the link to your inbox 📩",
    "Just shared it with you in DM! ✨",
]

DEFAULT_SETTINGS: Dict[str, Any] = {
    "auto_live_threshold": 10,
    "follow_required": True,
    "opening_dm_enabled": True,
    "opening_dm_text": "Hey! Tap the button below so I can send you the link right away 👇",
    "opening_dm_button": "Send me the link",
    "opening_dm_fallback_minutes": 5,
    "default_public_replies": list(DEFAULT_PUBLIC_REPLIES),
    "dm_button_title": "Get Free Access",
}


class CampaignStore:
    """Thread-safe SQLite store for Zero-Touch Comment-to-DM Campaigns with strict per-user & per-IG-account isolation."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def init_schema(self) -> None:
        with self._lock, self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS campaign_settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ig_account_id TEXT NOT NULL DEFAULT '',
                    auto_live_threshold INTEGER NOT NULL DEFAULT 10,
                    follow_required INTEGER NOT NULL DEFAULT 1,
                    opening_dm_enabled INTEGER NOT NULL DEFAULT 1,
                    opening_dm_text TEXT NOT NULL DEFAULT 'Hey! Tap the button below so I can send you the link right away 👇',
                    opening_dm_button TEXT NOT NULL DEFAULT 'Send me the link',
                    opening_dm_fallback_minutes INTEGER NOT NULL DEFAULT 5,
                    default_public_replies TEXT NOT NULL DEFAULT '[]',
                    dm_button_title TEXT NOT NULL DEFAULT 'Get Free Access',
                    webhook_verify_token TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, ig_account_id)
                );

                CREATE TABLE IF NOT EXISTS campaigns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    ig_account_id TEXT NOT NULL DEFAULT '',
                    ig_username TEXT NOT NULL DEFAULT '',
                    media_id TEXT NOT NULL,
                    post_title TEXT NOT NULL DEFAULT '',
                    comment_keyword TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    dm_message TEXT NOT NULL DEFAULT '',
                    dm_button_title TEXT NOT NULL DEFAULT 'Get Link',
                    public_replies_json TEXT NOT NULL DEFAULT '[]',
                    follow_required INTEGER NOT NULL DEFAULT 1,
                    opening_dm_enabled INTEGER NOT NULL DEFAULT 1,
                    opening_dm_text TEXT NOT NULL DEFAULT 'Hey! Tap the button below so I can send you the link right away 👇',
                    opening_dm_button TEXT NOT NULL DEFAULT 'Send me the link',
                    opening_dm_fallback_minutes INTEGER NOT NULL DEFAULT 5,
                    auto_live_threshold INTEGER NOT NULL DEFAULT 10,
                    current_comment_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'WAITING_THRESHOLD',
                    last_reply_index INTEGER NOT NULL DEFAULT -1,
                    created_at REAL NOT NULL,
                    went_live_at REAL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, ig_account_id, media_id)
                );
                CREATE INDEX IF NOT EXISTS idx_campaigns_user_acct ON campaigns(user_id, ig_account_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_campaigns_acct_media ON campaigns(ig_account_id, media_id);

                CREATE TABLE IF NOT EXISTS campaign_dm_states (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    ig_account_id TEXT NOT NULL DEFAULT '',
                    ig_user_id TEXT NOT NULL,
                    ig_username TEXT NOT NULL DEFAULT '',
                    comment_id TEXT NOT NULL DEFAULT '',
                    comment_text TEXT NOT NULL DEFAULT '',
                    public_reply_sent INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'BUFFERED',
                    opening_sent_at REAL,
                    opening_read_at REAL,
                    fallback_triggered INTEGER NOT NULL DEFAULT 0,
                    follow_retry_count INTEGER NOT NULL DEFAULT 0,
                    follow_verified INTEGER NOT NULL DEFAULT 0,
                    completed_at REAL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(campaign_id, ig_user_id),
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_dm_states_camp_status ON campaign_dm_states(campaign_id, status);
                CREATE INDEX IF NOT EXISTS idx_dm_states_fallback ON campaign_dm_states(status, opening_read_at);
                """
            )
            # Safe additive migrations for forward compatibility
            self._ensure_column(c, "campaign_dm_states", "fallback_triggered", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "follow_retry_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "follow_verified", "INTEGER NOT NULL DEFAULT 0")

    # ------------------------------------------------------------------
    # Per-User & Per-Account Settings (Strictly Isolated)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_settings(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            replies = json.loads(d.get("default_public_replies") or "[]")
            if not isinstance(replies, list) or not replies:
                replies = list(DEFAULT_PUBLIC_REPLIES)
        except Exception:
            replies = list(DEFAULT_PUBLIC_REPLIES)
        d["default_public_replies"] = [str(r).strip() for r in replies if str(r).strip()]
        d["follow_required"] = bool(d.get("follow_required"))
        d["opening_dm_enabled"] = bool(d.get("opening_dm_enabled"))
        d["auto_live_threshold"] = int(d.get("auto_live_threshold") if d.get("auto_live_threshold") is not None else 10)
        d["opening_dm_fallback_minutes"] = int(d.get("opening_dm_fallback_minutes") or 5)
        return d

    def get_settings(self, user_id: int, ig_account_id: str = "", default_verify_token: str = "") -> Dict[str, Any]:
        acct = str(ig_account_id or "").strip()
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM campaign_settings WHERE user_id = ? AND ig_account_id = ?",
                (int(user_id), acct),
            ).fetchone()
            if row:
                return self._row_to_settings(row)

            # Seed clean isolated defaults for this (user_id, ig_account_id)
            now = time.time()
            verify_tok = (default_verify_token or "").strip() or f"vos_wh_{secrets.token_hex(12)}"
            c.execute(
                """
                INSERT INTO campaign_settings (
                    user_id, ig_account_id, auto_live_threshold, follow_required,
                    opening_dm_enabled, opening_dm_text, opening_dm_button,
                    opening_dm_fallback_minutes, default_public_replies,
                    dm_button_title, webhook_verify_token, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(user_id),
                    acct,
                    DEFAULT_SETTINGS["auto_live_threshold"],
                    1 if DEFAULT_SETTINGS["follow_required"] else 0,
                    1 if DEFAULT_SETTINGS["opening_dm_enabled"] else 0,
                    DEFAULT_SETTINGS["opening_dm_text"],
                    DEFAULT_SETTINGS["opening_dm_button"],
                    DEFAULT_SETTINGS["opening_dm_fallback_minutes"],
                    json.dumps(DEFAULT_SETTINGS["default_public_replies"]),
                    DEFAULT_SETTINGS["dm_button_title"],
                    verify_tok,
                    now,
                    now,
                ),
            )
            row = c.execute(
                "SELECT * FROM campaign_settings WHERE user_id = ? AND ig_account_id = ?",
                (int(user_id), acct),
            ).fetchone()
            return self._row_to_settings(row)

    def update_settings(self, user_id: int, ig_account_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        acct = str(ig_account_id or "").strip()
        current = self.get_settings(user_id, acct)

        threshold = current["auto_live_threshold"]
        if "auto_live_threshold" in updates and updates["auto_live_threshold"] is not None:
            threshold = max(0, min(10000, int(updates["auto_live_threshold"])))

        follow_req = current["follow_required"]
        if "follow_required" in updates:
            follow_req = bool(updates["follow_required"])

        opening_on = current["opening_dm_enabled"]
        if "opening_dm_enabled" in updates:
            opening_on = bool(updates["opening_dm_enabled"])

        opening_text = str(updates.get("opening_dm_text", current["opening_dm_text"]) or "").strip() or DEFAULT_SETTINGS["opening_dm_text"]
        opening_btn = str(updates.get("opening_dm_button", current["opening_dm_button"]) or "").strip()[:20] or DEFAULT_SETTINGS["opening_dm_button"]

        fallback_mins = current["opening_dm_fallback_minutes"]
        if "opening_dm_fallback_minutes" in updates and updates["opening_dm_fallback_minutes"] is not None:
            fallback_mins = max(1, min(1440, int(updates["opening_dm_fallback_minutes"])))

        replies = current["default_public_replies"]
        if "default_public_replies" in updates:
            raw_r = updates["default_public_replies"]
            if isinstance(raw_r, str):
                raw_r = [ln.strip() for ln in raw_r.splitlines() if ln.strip()]
            if isinstance(raw_r, list):
                cleaned = [str(x).strip() for x in raw_r if str(x).strip()]
                if cleaned:
                    replies = cleaned

        btn_title = str(updates.get("dm_button_title", current["dm_button_title"]) or "").strip()[:20] or "Get Link"
        verify_tok = str(updates.get("webhook_verify_token", current["webhook_verify_token"]) or "").strip() or current["webhook_verify_token"]

        with self._lock, self._conn() as c:
            c.execute(
                """
                UPDATE campaign_settings
                SET auto_live_threshold = ?,
                    follow_required = ?,
                    opening_dm_enabled = ?,
                    opening_dm_text = ?,
                    opening_dm_button = ?,
                    opening_dm_fallback_minutes = ?,
                    default_public_replies = ?,
                    dm_button_title = ?,
                    webhook_verify_token = ?,
                    updated_at = ?
                WHERE user_id = ? AND ig_account_id = ?
                """,
                (
                    threshold,
                    1 if follow_req else 0,
                    1 if opening_on else 0,
                    opening_text,
                    opening_btn,
                    fallback_mins,
                    json.dumps(replies),
                    btn_title,
                    verify_tok,
                    time.time(),
                    int(user_id),
                    acct,
                ),
            )
        return self.get_settings(user_id, acct)

    def has_verify_token(self, token: str) -> bool:
        tok = (token or "").strip()
        if not tok:
            return False
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM campaign_settings WHERE webhook_verify_token = ? LIMIT 1",
                (tok,),
            ).fetchone()
            return row is not None

    # ------------------------------------------------------------------
    # Campaigns CRUD (Strictly Scoped by user_id & ig_account_id)
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_campaign(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            replies = json.loads(d.get("public_replies_json") or "[]")
            if not isinstance(replies, list):
                replies = []
        except Exception:
            replies = []
        d["public_replies"] = [str(r).strip() for r in replies if str(r).strip()]
        d["follow_required"] = bool(d.get("follow_required"))
        d["opening_dm_enabled"] = bool(d.get("opening_dm_enabled"))
        d["auto_live_threshold"] = int(d.get("auto_live_threshold") if d.get("auto_live_threshold") is not None else 10)
        d["current_comment_count"] = int(d.get("current_comment_count") or 0)
        d["opening_dm_fallback_minutes"] = int(d.get("opening_dm_fallback_minutes") or 5)
        d["last_reply_index"] = int(d.get("last_reply_index") if d.get("last_reply_index") is not None else -1)
        return d

    def create_campaign(self, data: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        user_id = int(data["user_id"])
        ig_account_id = str(data.get("ig_account_id") or "").strip()
        media_id = str(data["media_id"]).strip()
        threshold = max(0, int(data.get("auto_live_threshold") if data.get("auto_live_threshold") is not None else 10))
        status = str(data.get("status") or ("LIVE" if threshold == 0 else "WAITING_THRESHOLD")).upper()
        went_live_at = now if status == "LIVE" else None
        replies = data.get("public_replies") or []
        if isinstance(replies, str):
            replies = [ln.strip() for ln in replies.splitlines() if ln.strip()]
        replies = [str(x).strip() for x in replies if str(x).strip()]

        with self._lock, self._conn() as c:
            existing = c.execute(
                "SELECT id FROM campaigns WHERE user_id = ? AND ig_account_id = ? AND media_id = ?",
                (user_id, ig_account_id, media_id),
            ).fetchone()
            if existing:
                cid = int(existing["id"])
                c.execute(
                    """
                    UPDATE campaigns
                    SET post_title = ?, comment_keyword = ?, source_url = ?, dm_message = ?,
                        dm_button_title = ?, public_replies_json = ?, follow_required = ?,
                        opening_dm_enabled = ?, opening_dm_text = ?, opening_dm_button = ?,
                        opening_dm_fallback_minutes = ?, auto_live_threshold = ?,
                        ig_username = ?, updated_at = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (
                        str(data.get("post_title") or ""),
                        str(data.get("comment_keyword") or "").strip(),
                        str(data.get("source_url") or "").strip(),
                        str(data.get("dm_message") or "").strip(),
                        str(data.get("dm_button_title") or "Get Link").strip()[:20],
                        json.dumps(replies),
                        1 if data.get("follow_required", True) else 0,
                        1 if data.get("opening_dm_enabled", True) else 0,
                        str(data.get("opening_dm_text") or DEFAULT_SETTINGS["opening_dm_text"]).strip(),
                        str(data.get("opening_dm_button") or DEFAULT_SETTINGS["opening_dm_button"]).strip()[:20],
                        max(1, int(data.get("opening_dm_fallback_minutes") or 5)),
                        threshold,
                        str(data.get("ig_username") or "").strip().lstrip("@"),
                        now,
                        cid,
                        user_id,
                    ),
                )
                return self.get_campaign(cid, user_id=user_id)  # type: ignore[return-value]

            cur = c.execute(
                """
                INSERT INTO campaigns (
                    user_id, ig_account_id, ig_username, media_id, post_title,
                    comment_keyword, source_url, dm_message, dm_button_title,
                    public_replies_json, follow_required, opening_dm_enabled,
                    opening_dm_text, opening_dm_button, opening_dm_fallback_minutes,
                    auto_live_threshold, current_comment_count, status,
                    last_reply_index, created_at, went_live_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, -1, ?, ?, ?)
                """,
                (
                    user_id,
                    ig_account_id,
                    str(data.get("ig_username") or "").strip().lstrip("@"),
                    media_id,
                    str(data.get("post_title") or ""),
                    str(data.get("comment_keyword") or "").strip(),
                    str(data.get("source_url") or "").strip(),
                    str(data.get("dm_message") or "").strip(),
                    str(data.get("dm_button_title") or "Get Link").strip()[:20],
                    json.dumps(replies),
                    1 if data.get("follow_required", True) else 0,
                    1 if data.get("opening_dm_enabled", True) else 0,
                    str(data.get("opening_dm_text") or DEFAULT_SETTINGS["opening_dm_text"]).strip(),
                    str(data.get("opening_dm_button") or DEFAULT_SETTINGS["opening_dm_button"]).strip()[:20],
                    max(1, int(data.get("opening_dm_fallback_minutes") or 5)),
                    threshold,
                    status,
                    now,
                    went_live_at,
                    now,
                ),
            )
            cid = int(cur.lastrowid)
        return self.get_campaign(cid, user_id=user_id)  # type: ignore[return-value]

    def get_campaign(self, campaign_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            if user_id is not None:
                row = c.execute(
                    "SELECT * FROM campaigns WHERE id = ? AND user_id = ?",
                    (int(campaign_id), int(user_id)),
                ).fetchone()
            else:
                row = c.execute("SELECT * FROM campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
            return self._row_to_campaign(row) if row else None

    def get_campaign_by_media(self, ig_account_id: str, media_id: str) -> Optional[Dict[str, Any]]:
        """Lookup campaign strictly by (ig_account_id, media_id) so webhooks never cross accounts."""
        acct = str(ig_account_id or "").strip()
        mid = str(media_id or "").strip()
        if not mid:
            return None
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM campaigns WHERE ig_account_id = ? AND media_id = ? ORDER BY id DESC LIMIT 1",
                (acct, mid),
            ).fetchone()
            return self._row_to_campaign(row) if row else None

    def list_campaigns(self, user_id: int, ig_account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            if ig_account_id is not None:
                rows = c.execute(
                    "SELECT * FROM campaigns WHERE user_id = ? AND ig_account_id = ? ORDER BY created_at DESC",
                    (int(user_id), str(ig_account_id).strip()),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM campaigns WHERE user_id = ? ORDER BY created_at DESC",
                    (int(user_id),),
                ).fetchall()
            items = []
            for r in rows:
                camp = self._row_to_campaign(r)
                camp["stats"] = self.get_campaign_stats(camp["id"])
                items.append(camp)
            return items

    def update_campaign(self, campaign_id: int, user_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        camp = self.get_campaign(campaign_id, user_id=user_id)
        if not camp:
            return None
        allowed_fields: Dict[str, Any] = {}
        if "post_title" in updates:
            allowed_fields["post_title"] = str(updates["post_title"] or "").strip()
        if "comment_keyword" in updates:
            allowed_fields["comment_keyword"] = str(updates["comment_keyword"] or "").strip()
        if "source_url" in updates:
            allowed_fields["source_url"] = str(updates["source_url"] or "").strip()
        if "dm_message" in updates:
            allowed_fields["dm_message"] = str(updates["dm_message"] or "").strip()
        if "dm_button_title" in updates:
            allowed_fields["dm_button_title"] = str(updates["dm_button_title"] or "Get Link").strip()[:20]
        if "public_replies" in updates:
            raw_r = updates["public_replies"]
            if isinstance(raw_r, str):
                raw_r = [ln.strip() for ln in raw_r.splitlines() if ln.strip()]
            if isinstance(raw_r, list):
                allowed_fields["public_replies_json"] = json.dumps([str(x).strip() for x in raw_r if str(x).strip()])
        if "follow_required" in updates:
            allowed_fields["follow_required"] = 1 if updates["follow_required"] else 0
        if "opening_dm_enabled" in updates:
            allowed_fields["opening_dm_enabled"] = 1 if updates["opening_dm_enabled"] else 0
        if "opening_dm_text" in updates:
            allowed_fields["opening_dm_text"] = str(updates["opening_dm_text"] or "").strip()
        if "opening_dm_button" in updates:
            allowed_fields["opening_dm_button"] = str(updates["opening_dm_button"] or "").strip()[:20]
        if "opening_dm_fallback_minutes" in updates and updates["opening_dm_fallback_minutes"] is not None:
            allowed_fields["opening_dm_fallback_minutes"] = max(1, min(1440, int(updates["opening_dm_fallback_minutes"])))
        if "auto_live_threshold" in updates and updates["auto_live_threshold"] is not None:
            allowed_fields["auto_live_threshold"] = max(0, min(10000, int(updates["auto_live_threshold"])))
        if "status" in updates and updates["status"] in ("WAITING_THRESHOLD", "LIVE", "PAUSED"):
            allowed_fields["status"] = updates["status"]
            if updates["status"] == "LIVE" and not camp.get("went_live_at"):
                allowed_fields["went_live_at"] = time.time()
        if not allowed_fields:
            return camp

        allowed_fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in allowed_fields)
        with self._lock, self._conn() as c:
            c.execute(
                f"UPDATE campaigns SET {cols} WHERE id = ? AND user_id = ?",
                list(allowed_fields.values()) + [int(campaign_id), int(user_id)],
            )
        return self.get_campaign(campaign_id, user_id=user_id)

    def delete_campaign(self, campaign_id: int, user_id: int) -> bool:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "DELETE FROM campaigns WHERE id = ? AND user_id = ?",
                (int(campaign_id), int(user_id)),
            )
            return cur.rowcount > 0

    def increment_comment_count(self, campaign_id: int) -> int:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE campaigns SET current_comment_count = current_comment_count + 1, updated_at = ? WHERE id = ?",
                (time.time(), int(campaign_id)),
            )
            row = c.execute("SELECT current_comment_count FROM campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
            return int(row["current_comment_count"]) if row else 0

    def set_campaign_status(self, campaign_id: int, status: str) -> None:
        now = time.time()
        with self._lock, self._conn() as c:
            if status == "LIVE":
                c.execute(
                    "UPDATE campaigns SET status = 'LIVE', went_live_at = COALESCE(went_live_at, ?), updated_at = ? WHERE id = ?",
                    (now, now, int(campaign_id)),
                )
            else:
                c.execute(
                    "UPDATE campaigns SET status = ?, updated_at = ? WHERE id = ?",
                    (status, now, int(campaign_id)),
                )

    def set_last_reply_index(self, campaign_id: int, idx: int) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE campaigns SET last_reply_index = ?, updated_at = ? WHERE id = ?",
                (int(idx), time.time(), int(campaign_id)),
            )

    # ------------------------------------------------------------------
    # Per-User DM States & Deduplication
    # ------------------------------------------------------------------
    def create_dm_state_if_new(
        self,
        campaign_id: int,
        user_id: int,
        ig_account_id: str,
        ig_user_id: str,
        ig_username: str,
        comment_id: str,
        comment_text: str,
        status: str = "BUFFERED",
    ) -> Optional[Dict[str, Any]]:
        """Atomically insert state if (campaign_id, ig_user_id) has not been seen yet. Returns None if duplicate."""
        now = time.time()
        with self._lock, self._conn() as c:
            try:
                cur = c.execute(
                    """
                    INSERT INTO campaign_dm_states (
                        campaign_id, user_id, ig_account_id, ig_user_id, ig_username,
                        comment_id, comment_text, public_reply_sent, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (
                        int(campaign_id),
                        int(user_id),
                        str(ig_account_id or "").strip(),
                        str(ig_user_id).strip(),
                        str(ig_username or "").strip().lstrip("@"),
                        str(comment_id or "").strip(),
                        str(comment_text or "")[:1000],
                        status,
                        now,
                        now,
                    ),
                )
                row = c.execute("SELECT * FROM campaign_dm_states WHERE id = ?", (int(cur.lastrowid),)).fetchone()
                return dict(row) if row else None
            except sqlite3.IntegrityError:
                return None

    def get_dm_state(self, campaign_id: int, ig_user_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM campaign_dm_states WHERE campaign_id = ? AND ig_user_id = ?",
                (int(campaign_id), str(ig_user_id).strip()),
            ).fetchone()
            return dict(row) if row else None

    def update_dm_state(self, state_id: int, **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            return None
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._lock, self._conn() as c:
            c.execute(
                f"UPDATE campaign_dm_states SET {cols} WHERE id = ?",
                list(fields.values()) + [int(state_id)],
            )
            row = c.execute("SELECT * FROM campaign_dm_states WHERE id = ?", (int(state_id),)).fetchone()
            return dict(row) if row else None

    def list_buffered_states(self, campaign_id: int) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM campaign_dm_states WHERE campaign_id = ? AND status = 'BUFFERED' ORDER BY id ASC",
                (int(campaign_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_opening_read_receipt(self, ig_account_id: str, ig_user_id: str, watermark_ts: float, read_at: Optional[float] = None) -> int:
        """Record opening_read_at on OPENING_SENT rows for this (ig_account_id, ig_user_id) up to watermark."""
        ts = float(read_at if read_at is not None else time.time())
        wm = float(watermark_ts)
        # Normalize millisecond watermarks from Meta to epoch seconds
        if wm > 1e12:
            wm = wm / 1000.0
        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                UPDATE campaign_dm_states
                SET opening_read_at = ?, updated_at = ?
                WHERE ig_account_id = ?
                  AND ig_user_id = ?
                  AND status = 'OPENING_SENT'
                  AND opening_read_at IS NULL
                  AND (opening_sent_at IS NULL OR opening_sent_at <= ?)
                """,
                (ts, ts, str(ig_account_id or "").strip(), str(ig_user_id).strip(), wm + 5.0),
            )
            return cur.rowcount

    def find_due_opening_fallbacks(self, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        """Return OPENING_SENT rows where opening_read_at IS NOT NULL and elapsed >= campaign fallback minutes."""
        now = float(now_ts if now_ts is not None else time.time())
        with self._lock, self._conn() as c:
            rows = c.execute(
                """
                SELECT s.*, c.opening_dm_fallback_minutes
                FROM campaign_dm_states s
                JOIN campaigns c ON c.id = s.campaign_id
                WHERE s.status = 'OPENING_SENT'
                  AND s.opening_read_at IS NOT NULL
                  AND c.status = 'LIVE'
                  AND (? - s.opening_read_at) >= (c.opening_dm_fallback_minutes * 60.0)
                ORDER BY s.opening_read_at ASC
                """,
                (now,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_campaign_stats(self, campaign_id: int) -> Dict[str, int]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                """
                SELECT status,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN public_reply_sent = 1 THEN 1 ELSE 0 END) AS replies,
                       SUM(CASE WHEN follow_verified = 1 THEN 1 ELSE 0 END) AS follow_conv,
                       SUM(CASE WHEN fallback_triggered = 1 THEN 1 ELSE 0 END) AS fallbacks
                FROM campaign_dm_states
                WHERE campaign_id = ?
                GROUP BY status
                """,
                (int(campaign_id),),
            ).fetchall()
        stats = {
            "buffered": 0,
            "opening_sent": 0,
            "waiting_follow": 0,
            "completed": 0,
            "failed": 0,
            "total_users": 0,
            "public_replies_sent": 0,
            "follow_conversions": 0,
            "fallback_triggered": 0,
        }
        for r in rows:
            st = (r["status"] or "").upper()
            cnt = int(r["cnt"] or 0)
            stats["total_users"] += cnt
            stats["public_replies_sent"] += int(r["replies"] or 0)
            stats["follow_conversions"] += int(r["follow_conv"] or 0)
            stats["fallback_triggered"] += int(r["fallbacks"] or 0)
            if st == "BUFFERED":
                stats["buffered"] = cnt
            elif st == "OPENING_SENT":
                stats["opening_sent"] = cnt
            elif st == "WAITING_FOLLOW":
                stats["waiting_follow"] = cnt
            elif st == "COMPLETED":
                stats["completed"] = cnt
            elif st == "FAILED":
                stats["failed"] = cnt
        return stats
