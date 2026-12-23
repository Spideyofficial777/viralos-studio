"""SQLite schema & thread-safe per-user / per-account isolated persistence for Zero-Touch Campaigns."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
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
    "click_tracking_enabled": True,
    "default_revenue_per_click": 0.0,
    "currency": "INR",
}

ALLOWED_CURRENCIES = ("INR", "USD", "EUR", "GBP")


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
                    click_tracking_enabled INTEGER NOT NULL DEFAULT 1,
                    default_revenue_per_click REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'INR',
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
                    any_comment_dm INTEGER NOT NULL DEFAULT 0,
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
                    click_tracking_enabled INTEGER NOT NULL DEFAULT 1,
                    revenue_per_click REAL NOT NULL DEFAULT 0.0,
                    manual_revenue REAL NOT NULL DEFAULT 0.0,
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
                    click_token TEXT NOT NULL DEFAULT '',
                    link_clicks INTEGER NOT NULL DEFAULT 0,
                    first_clicked_at REAL,
                    last_clicked_at REAL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(campaign_id, ig_user_id),
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_dm_states_camp_status ON campaign_dm_states(campaign_id, status);
                CREATE INDEX IF NOT EXISTS idx_dm_states_fallback ON campaign_dm_states(status, opening_read_at);

                CREATE TABLE IF NOT EXISTS campaign_click_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id INTEGER NOT NULL,
                    state_id INTEGER,
                    user_id INTEGER NOT NULL,
                    ig_account_id TEXT NOT NULL DEFAULT '',
                    ig_user_id TEXT NOT NULL DEFAULT '',
                    click_token TEXT NOT NULL,
                    destination_url TEXT NOT NULL,
                    referrer TEXT NOT NULL DEFAULT '',
                    user_agent TEXT NOT NULL DEFAULT '',
                    ip_hash TEXT NOT NULL DEFAULT '',
                    is_unique INTEGER NOT NULL DEFAULT 1,
                    clicked_at REAL NOT NULL,
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_click_events_camp_ts ON campaign_click_events(campaign_id, clicked_at DESC);
                CREATE INDEX IF NOT EXISTS idx_click_events_user_acct_ts ON campaign_click_events(user_id, ig_account_id, clicked_at DESC);

                CREATE TABLE IF NOT EXISTS campaign_counted_comments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id INTEGER NOT NULL,
                    comment_id TEXT NOT NULL,
                    counted_at REAL NOT NULL,
                    UNIQUE(campaign_id, comment_id),
                    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_counted_comments_camp ON campaign_counted_comments(campaign_id);
                """
            )
            # Safe additive migrations for existing databases
            self._ensure_column(c, "campaign_settings", "click_tracking_enabled", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(c, "campaign_settings", "default_revenue_per_click", "REAL NOT NULL DEFAULT 0.0")
            self._ensure_column(c, "campaign_settings", "currency", "TEXT NOT NULL DEFAULT 'INR'")

            self._ensure_column(c, "campaigns", "click_tracking_enabled", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(c, "campaigns", "revenue_per_click", "REAL NOT NULL DEFAULT 0.0")
            self._ensure_column(c, "campaigns", "manual_revenue", "REAL NOT NULL DEFAULT 0.0")
            self._ensure_column(c, "campaigns", "any_comment_dm", "INTEGER NOT NULL DEFAULT 0")

            self._ensure_column(c, "campaign_dm_states", "fallback_triggered", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "follow_retry_count", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "follow_verified", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "click_token", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(c, "campaign_dm_states", "link_clicks", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "campaign_dm_states", "first_clicked_at", "REAL")
            self._ensure_column(c, "campaign_dm_states", "last_clicked_at", "REAL")

            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_dm_states_click_token ON campaign_dm_states(click_token) WHERE click_token != ''"
            )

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
        d["any_comment_dm"] = bool(d.get("any_comment_dm", 0))
        d["follow_required"] = bool(d.get("follow_required"))
        d["opening_dm_enabled"] = bool(d.get("opening_dm_enabled"))
        d["auto_live_threshold"] = int(d.get("auto_live_threshold") if d.get("auto_live_threshold") is not None else 10)
        d["opening_dm_fallback_minutes"] = int(d.get("opening_dm_fallback_minutes") or 5)
        d["click_tracking_enabled"] = bool(d.get("click_tracking_enabled", 1))
        d["default_revenue_per_click"] = round(float(d.get("default_revenue_per_click") or 0.0), 2)
        cur = str(d.get("currency") or "INR").upper()
        d["currency"] = cur if cur in ALLOWED_CURRENCIES else "INR"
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
                    dm_button_title, webhook_verify_token,
                    click_tracking_enabled, default_revenue_per_click, currency,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if DEFAULT_SETTINGS["click_tracking_enabled"] else 0,
                    float(DEFAULT_SETTINGS["default_revenue_per_click"]),
                    DEFAULT_SETTINGS["currency"],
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

        click_track = current["click_tracking_enabled"]
        if "click_tracking_enabled" in updates:
            click_track = bool(updates["click_tracking_enabled"])

        rev_per_click = current["default_revenue_per_click"]
        if "default_revenue_per_click" in updates and updates["default_revenue_per_click"] is not None:
            try:
                rev_per_click = max(0.0, round(float(updates["default_revenue_per_click"]), 2))
            except (TypeError, ValueError):
                pass

        currency = current["currency"]
        if "currency" in updates and updates["currency"]:
            cand = str(updates["currency"]).strip().upper()
            if cand in ALLOWED_CURRENCIES:
                currency = cand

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
                    click_tracking_enabled = ?,
                    default_revenue_per_click = ?,
                    currency = ?,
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
                    1 if click_track else 0,
                    rev_per_click,
                    currency,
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
        d["click_tracking_enabled"] = bool(d.get("click_tracking_enabled", 1))
        d["any_comment_dm"] = bool(d.get("any_comment_dm", 0))
        d["revenue_per_click"] = round(float(d.get("revenue_per_click") or 0.0), 2)
        d["manual_revenue"] = round(float(d.get("manual_revenue") or 0.0), 2)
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
        click_track = 1 if data.get("click_tracking_enabled", True) else 0
        rev_per_click = max(0.0, round(float(data.get("revenue_per_click") or 0.0), 2))
        manual_rev = max(0.0, round(float(data.get("manual_revenue") or 0.0), 2))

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
                    SET post_title = ?, comment_keyword = ?, any_comment_dm = ?, source_url = ?, dm_message = ?,
                        dm_button_title = ?, public_replies_json = ?, follow_required = ?,
                        opening_dm_enabled = ?, opening_dm_text = ?, opening_dm_button = ?,
                        opening_dm_fallback_minutes = ?, auto_live_threshold = ?,
                        click_tracking_enabled = ?, revenue_per_click = ?, manual_revenue = ?,
                        ig_username = ?, updated_at = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (
                        str(data.get("post_title") or ""),
                        str(data.get("comment_keyword") or "").strip(),
                        1 if data.get("any_comment_dm") else 0,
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
                        click_track,
                        rev_per_click,
                        manual_rev,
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
                    comment_keyword, any_comment_dm, source_url, dm_message, dm_button_title,
                    public_replies_json, follow_required, opening_dm_enabled,
                    opening_dm_text, opening_dm_button, opening_dm_fallback_minutes,
                    auto_live_threshold, current_comment_count, status,
                    last_reply_index, click_tracking_enabled, revenue_per_click, manual_revenue,
                    created_at, went_live_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, -1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    ig_account_id,
                    str(data.get("ig_username") or "").strip().lstrip("@"),
                    media_id,
                    str(data.get("post_title") or ""),
                    str(data.get("comment_keyword") or "").strip(),
                    1 if data.get("any_comment_dm") else 0,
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
                    click_track,
                    rev_per_click,
                    manual_rev,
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
                camp["stats"] = self.get_campaign_stats(camp["id"], campaign=camp)
                items.append(camp)
            return items

    def list_active_campaigns_all(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Return all LIVE or WAITING_THRESHOLD campaigns across all users for background comment polling."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                """
                SELECT * FROM campaigns
                WHERE status IN ('LIVE', 'WAITING_THRESHOLD')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_campaign(r) for r in rows]

    def update_campaign(self, campaign_id: int, user_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        camp = self.get_campaign(campaign_id, user_id=user_id)
        if not camp:
            return None
        allowed_fields: Dict[str, Any] = {}
        if "media_id" in updates:
            new_mid = str(updates["media_id"] or "").strip()
            if new_mid and new_mid != camp["media_id"]:
                allowed_fields["media_id"] = new_mid
        if "post_title" in updates:
            allowed_fields["post_title"] = str(updates["post_title"] or "").strip()
        if "comment_keyword" in updates:
            allowed_fields["comment_keyword"] = str(updates["comment_keyword"] or "").strip()
        if "any_comment_dm" in updates:
            allowed_fields["any_comment_dm"] = 1 if updates["any_comment_dm"] else 0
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
        if "click_tracking_enabled" in updates:
            allowed_fields["click_tracking_enabled"] = 1 if updates["click_tracking_enabled"] else 0
        if "revenue_per_click" in updates and updates["revenue_per_click"] is not None:
            allowed_fields["revenue_per_click"] = max(0.0, round(float(updates["revenue_per_click"]), 2))
        if "manual_revenue" in updates and updates["manual_revenue"] is not None:
            allowed_fields["manual_revenue"] = max(0.0, round(float(updates["manual_revenue"]), 2))
        if "add_manual_revenue" in updates and updates["add_manual_revenue"] is not None:
            delta = max(0.0, float(updates["add_manual_revenue"]))
            allowed_fields["manual_revenue"] = round(float(camp.get("manual_revenue") or 0.0) + delta, 2)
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

    def increment_comment_count(self, campaign_id: int, comment_id: str = "") -> int:
        cid = str(comment_id or "").strip()
        now = time.time()
        with self._lock, self._conn() as c:
            should_inc = True
            if cid:
                cur = c.execute(
                    "INSERT OR IGNORE INTO campaign_counted_comments (campaign_id, comment_id, counted_at) VALUES (?, ?, ?)",
                    (int(campaign_id), cid, now),
                )
                should_inc = cur.rowcount > 0
            if should_inc:
                c.execute(
                    "UPDATE campaigns SET current_comment_count = current_comment_count + 1, updated_at = ? WHERE id = ?",
                    (now, int(campaign_id)),
                )
            row = c.execute("SELECT current_comment_count FROM campaigns WHERE id = ?", (int(campaign_id),)).fetchone()
            return int(row["current_comment_count"]) if row else 0

    def sync_comment_count_floor(self, campaign_id: int, min_count: int) -> int:
        floor_val = max(0, int(min_count or 0))
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                """
                UPDATE campaigns
                SET current_comment_count = CASE
                    WHEN current_comment_count < ? THEN ?
                    ELSE current_comment_count
                END,
                updated_at = ?
                WHERE id = ?
                """,
                (floor_val, floor_val, now, int(campaign_id)),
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

    def get_dm_state_by_comment_id(self, campaign_id: int, comment_id: str) -> Optional[Dict[str, Any]]:
        cid = str(comment_id or "").strip()
        if not cid:
            return None
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM campaign_dm_states WHERE campaign_id = ? AND comment_id = ? ORDER BY id DESC LIMIT 1",
                (int(campaign_id), cid),
            ).fetchone()
            return dict(row) if row else None

    def get_dm_state_by_username(self, campaign_id: int, ig_username: str) -> Optional[Dict[str, Any]]:
        uname = str(ig_username or "").strip().lstrip("@").lower()
        if not uname:
            return None
        with self._lock, self._conn() as c:
            row = c.execute(
                """
                SELECT * FROM campaign_dm_states
                WHERE campaign_id = ?
                  AND (LOWER(ig_username) = ? OR LOWER(ig_user_id) = ?)
                ORDER BY id DESC LIMIT 1
                """,
                (int(campaign_id), uname, f"user:{uname}"),
            ).fetchone()
            return dict(row) if row else None

    def rebind_dm_state_user_id(
        self,
        state_id: int,
        new_ig_user_id: str,
        ig_username: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Migrate a synthetic ig_user_id (user:... / comment:...) to the real numeric IGSID from a DM webhook."""
        new_uid = str(new_ig_user_id or "").strip()
        if not new_uid:
            return None
        uname = str(ig_username or "").strip().lstrip("@")
        now = time.time()
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM campaign_dm_states WHERE id = ?", (int(state_id),)).fetchone()
            if not row:
                return None
            if str(row["ig_user_id"] or "").strip() == new_uid:
                if uname and not str(row["ig_username"] or "").strip():
                    c.execute(
                        "UPDATE campaign_dm_states SET ig_username = ?, updated_at = ? WHERE id = ?",
                        (uname, now, int(state_id)),
                    )
                    row = c.execute("SELECT * FROM campaign_dm_states WHERE id = ?", (int(state_id),)).fetchone()
                return dict(row) if row else None
            try:
                if uname and not str(row["ig_username"] or "").strip():
                    c.execute(
                        "UPDATE campaign_dm_states SET ig_user_id = ?, ig_username = ?, updated_at = ? WHERE id = ?",
                        (new_uid, uname, now, int(state_id)),
                    )
                else:
                    c.execute(
                        "UPDATE campaign_dm_states SET ig_user_id = ?, updated_at = ? WHERE id = ?",
                        (new_uid, now, int(state_id)),
                    )
                updated = c.execute("SELECT * FROM campaign_dm_states WHERE id = ?", (int(state_id),)).fetchone()
                return dict(updated) if updated else None
            except sqlite3.IntegrityError:
                existing = c.execute(
                    "SELECT * FROM campaign_dm_states WHERE campaign_id = ? AND ig_user_id = ?",
                    (int(row["campaign_id"]), new_uid),
                ).fetchone()
                return dict(existing) if existing else dict(row)

    def find_pending_dm_states_for_account(
        self,
        ig_account_id: str,
        ig_user_id: str = "",
        ig_username: str = "",
    ) -> List[Dict[str, Any]]:
        """Find active OPENING_SENT / WAITING_FOLLOW states for a user on an IG account (by real ID or username)."""
        acct = str(ig_account_id or "").strip()
        uid = str(ig_user_id or "").strip()
        uname = str(ig_username or "").strip().lstrip("@").lower()
        if not acct or (not uid and not uname):
            return []
        clauses = []
        params: List[Any] = [acct]
        if uid:
            clauses.append("s.ig_user_id = ?")
            params.append(uid)
        if uname:
            clauses.append("LOWER(s.ig_username) = ?")
            params.append(uname)
            clauses.append("LOWER(s.ig_user_id) = ?")
            params.append(f"user:{uname}")
        where_user = " OR ".join(clauses)
        with self._lock, self._conn() as c:
            rows = c.execute(
                f"""
                SELECT s.*
                FROM campaign_dm_states s
                JOIN campaigns c ON c.id = s.campaign_id
                WHERE s.ig_account_id = ?
                  AND s.status IN ('OPENING_SENT', 'WAITING_FOLLOW')
                  AND c.status = 'LIVE'
                  AND ({where_user})
                ORDER BY s.updated_at DESC, s.id DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def find_recent_completed_dm_state_for_account(
        self,
        ig_account_id: str,
        ig_user_id: str = "",
        ig_username: str = "",
        within_seconds: int = 7 * 86400,
    ) -> Optional[Dict[str, Any]]:
        """Find the most recent COMPLETED DM state for a user on an IG account (by real ID or username)."""
        acct = str(ig_account_id or "").strip()
        uid = str(ig_user_id or "").strip()
        uname = str(ig_username or "").strip().lstrip("@").lower()
        if not acct or (not uid and not uname):
            return None
        clauses = []
        params: List[Any] = [acct]
        if uid:
            clauses.append("s.ig_user_id = ?")
            params.append(uid)
        if uname:
            clauses.append("LOWER(s.ig_username) = ?")
            params.append(uname)
            clauses.append("LOWER(s.ig_user_id) = ?")
            params.append(f"user:{uname}")
        where_user = " OR ".join(clauses)
        cutoff = time.time() - max(60, int(within_seconds))
        params.append(cutoff)
        with self._lock, self._conn() as c:
            row = c.execute(
                f"""
                SELECT s.*
                FROM campaign_dm_states s
                JOIN campaigns c ON c.id = s.campaign_id
                WHERE s.ig_account_id = ?
                  AND s.status = 'COMPLETED'
                  AND c.status = 'LIVE'
                  AND ({where_user})
                  AND COALESCE(s.completed_at, s.updated_at, 0) >= ?
                ORDER BY COALESCE(s.completed_at, s.updated_at) DESC, s.id DESC
                LIMIT 1
                """,
                params,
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

    # ------------------------------------------------------------------
    # Click Tracking (/c/<click_token>) & DM-to-Revenue Attribution
    # ------------------------------------------------------------------
    def ensure_click_token(self, state_id: int) -> str:
        """Return existing or newly minted unique short click token for a DM state row."""
        with self._lock, self._conn() as c:
            row = c.execute("SELECT click_token FROM campaign_dm_states WHERE id = ?", (int(state_id),)).fetchone()
            if row and (row["click_token"] or "").strip():
                return str(row["click_token"]).strip()
            for _ in range(8):
                token = secrets.token_urlsafe(7).replace("-", "").replace("_", "")[:10]
                if len(token) < 8:
                    token = secrets.token_hex(5)
                try:
                    c.execute(
                        "UPDATE campaign_dm_states SET click_token = ?, updated_at = ? WHERE id = ?",
                        (token, time.time(), int(state_id)),
                    )
                    return token
                except sqlite3.IntegrityError:
                    continue
            token = secrets.token_hex(8)
            c.execute(
                "UPDATE campaign_dm_states SET click_token = ?, updated_at = ? WHERE id = ?",
                (token, time.time(), int(state_id)),
            )
            return token

    def record_click_by_token(
        self,
        click_token: str,
        referrer: str = "",
        user_agent: str = "",
        remote_addr: str = "",
        clicked_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically record a tracked DM button click and return destination_url + metadata."""
        tok = str(click_token or "").strip()
        if not tok:
            return None
        now = float(clicked_at if clicked_at is not None else time.time())
        ip_hash = hashlib.sha256(str(remote_addr or "").encode("utf-8")).hexdigest()[:16] if remote_addr else ""

        with self._lock, self._conn() as c:
            row = c.execute(
                """
                SELECT s.id AS state_id, s.campaign_id, s.user_id, s.ig_account_id,
                       s.ig_user_id, s.ig_username, s.link_clicks,
                       c.source_url, c.post_title
                FROM campaign_dm_states s
                JOIN campaigns c ON c.id = s.campaign_id
                WHERE s.click_token = ?
                LIMIT 1
                """,
                (tok,),
            ).fetchone()
            if not row:
                return None

            dest_url = str(row["source_url"] or "").strip()
            is_unique = 1 if int(row["link_clicks"] or 0) == 0 else 0

            c.execute(
                """
                UPDATE campaign_dm_states
                SET link_clicks = link_clicks + 1,
                    first_clicked_at = COALESCE(first_clicked_at, ?),
                    last_clicked_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (now, now, now, int(row["state_id"])),
            )
            c.execute(
                """
                INSERT INTO campaign_click_events (
                    campaign_id, state_id, user_id, ig_account_id, ig_user_id,
                    click_token, destination_url, referrer, user_agent, ip_hash,
                    is_unique, clicked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(row["campaign_id"]),
                    int(row["state_id"]),
                    int(row["user_id"]),
                    str(row["ig_account_id"] or ""),
                    str(row["ig_user_id"] or ""),
                    tok,
                    dest_url,
                    str(referrer or "")[:500],
                    str(user_agent or "")[:300],
                    ip_hash,
                    is_unique,
                    now,
                ),
            )
            return {
                "campaign_id": int(row["campaign_id"]),
                "state_id": int(row["state_id"]),
                "user_id": int(row["user_id"]),
                "ig_account_id": str(row["ig_account_id"] or ""),
                "destination_url": dest_url,
                "is_unique": bool(is_unique),
                "total_user_clicks": int(row["link_clicks"] or 0) + 1,
            }

    # ------------------------------------------------------------------
    # Per-Campaign & Account-Wide Funnel + Revenue Analytics
    # ------------------------------------------------------------------
    def get_campaign_stats(self, campaign_id: int, campaign: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock, self._conn() as c:
            if campaign is None:
                crow = c.execute(
                    "SELECT revenue_per_click, manual_revenue FROM campaigns WHERE id = ?",
                    (int(campaign_id),),
                ).fetchone()
                rev_per_click = float(crow["revenue_per_click"] or 0.0) if crow else 0.0
                manual_rev = float(crow["manual_revenue"] or 0.0) if crow else 0.0
            else:
                rev_per_click = float(campaign.get("revenue_per_click") or 0.0)
                manual_rev = float(campaign.get("manual_revenue") or 0.0)

            rows = c.execute(
                """
                SELECT status,
                       COUNT(*) AS cnt,
                       SUM(CASE WHEN public_reply_sent = 1 THEN 1 ELSE 0 END) AS replies,
                       SUM(CASE WHEN opening_sent_at IS NOT NULL THEN 1 ELSE 0 END) AS opening_ever_sent,
                       SUM(CASE WHEN opening_read_at IS NOT NULL THEN 1 ELSE 0 END) AS opening_read,
                       SUM(CASE WHEN follow_verified = 1 THEN 1 ELSE 0 END) AS follow_conv,
                       SUM(CASE WHEN fallback_triggered = 1 THEN 1 ELSE 0 END) AS fallbacks,
                       SUM(CASE WHEN link_clicks > 0 THEN 1 ELSE 0 END) AS unique_clicks,
                       SUM(COALESCE(link_clicks, 0)) AS total_clicks
                FROM campaign_dm_states
                WHERE campaign_id = ?
                GROUP BY status
                """,
                (int(campaign_id),),
            ).fetchall()

        stats: Dict[str, Any] = {
            "buffered": 0,
            "opening_sent": 0,
            "opening_ever_sent": 0,
            "opening_read": 0,
            "waiting_follow": 0,
            "completed": 0,
            "failed": 0,
            "total_users": 0,
            "public_replies_sent": 0,
            "follow_conversions": 0,
            "fallback_triggered": 0,
            "unique_clicks": 0,
            "total_clicks": 0,
            "ctr_pct": 0.0,
            "click_revenue": 0.0,
            "manual_revenue": round(manual_rev, 2),
            "estimated_revenue": 0.0,
            "revenue_per_dm": 0.0,
        }
        for r in rows:
            st = (r["status"] or "").upper()
            cnt = int(r["cnt"] or 0)
            stats["total_users"] += cnt
            stats["public_replies_sent"] += int(r["replies"] or 0)
            stats["opening_ever_sent"] += int(r["opening_ever_sent"] or 0)
            stats["opening_read"] += int(r["opening_read"] or 0)
            stats["follow_conversions"] += int(r["follow_conv"] or 0)
            stats["fallback_triggered"] += int(r["fallbacks"] or 0)
            stats["unique_clicks"] += int(r["unique_clicks"] or 0)
            stats["total_clicks"] += int(r["total_clicks"] or 0)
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

        delivered = stats["completed"]
        uniq = stats["unique_clicks"]
        stats["ctr_pct"] = round((uniq / delivered) * 100.0, 1) if delivered > 0 else 0.0
        click_rev = round(uniq * rev_per_click, 2)
        total_rev = round(click_rev + manual_rev, 2)
        stats["click_revenue"] = click_rev
        stats["estimated_revenue"] = total_rev
        stats["revenue_per_dm"] = round(total_rev / delivered, 2) if delivered > 0 else 0.0
        return stats

    def get_funnel_analytics(self, user_id: int, ig_account_id: str, days: int = 14) -> Dict[str, Any]:
        """Strictly isolated per-(user_id, ig_account_id) DM-to-Revenue Funnel & Click Analytics."""
        uid = int(user_id)
        acct = str(ig_account_id or "").strip()
        settings = self.get_settings(uid, acct)
        camps = self.list_campaigns(uid, ig_account_id=acct)

        total_comments = sum(int(c.get("current_comment_count") or 0) for c in camps)
        matched_users = sum(int(c["stats"]["total_users"]) for c in camps)
        opening_sent = sum(int(c["stats"]["opening_ever_sent"]) for c in camps)
        opening_read = sum(int(c["stats"]["opening_read"]) for c in camps)
        follow_verified = sum(int(c["stats"]["follow_conversions"]) for c in camps)
        dms_delivered = sum(int(c["stats"]["completed"]) for c in camps)
        unique_clicks = sum(int(c["stats"]["unique_clicks"]) for c in camps)
        total_clicks = sum(int(c["stats"]["total_clicks"]) for c in camps)
        click_revenue = round(sum(float(c["stats"]["click_revenue"]) for c in camps), 2)
        manual_revenue = round(sum(float(c["stats"]["manual_revenue"]) for c in camps), 2)
        estimated_revenue = round(click_revenue + manual_revenue, 2)

        def _pct(num: int, den: int) -> float:
            return round((num / den) * 100.0, 1) if den > 0 else 0.0

        base_top = max(total_comments, matched_users, 1)
        stages = [
            {"key": "comments", "label": "Total Comments", "count": total_comments, "pct_of_top": _pct(total_comments, base_top)},
            {"key": "matched", "label": "Keyword Matched", "count": matched_users, "pct_of_top": _pct(matched_users, base_top)},
            {"key": "opening_read", "label": "Opening DM Read", "count": opening_read, "pct_of_top": _pct(opening_read, base_top)},
            {"key": "follow_verified", "label": "Follow-Gate Verified", "count": follow_verified, "pct_of_top": _pct(follow_verified, base_top)},
            {"key": "dms_delivered", "label": "Link DMs Delivered", "count": dms_delivered, "pct_of_top": _pct(dms_delivered, base_top)},
            {"key": "unique_clicks", "label": "Unique Link Clicks", "count": unique_clicks, "pct_of_top": _pct(unique_clicks, base_top)},
        ]

        # Top converting campaigns ranked by revenue, then unique clicks, then delivered DMs
        top_campaigns = sorted(
            [
                {
                    "id": c["id"],
                    "post_title": c["post_title"] or f"Reel {c['media_id'][-6:]}",
                    "comment_keyword": c["comment_keyword"],
                    "status": c["status"],
                    "comments": c["current_comment_count"],
                    "dms_delivered": c["stats"]["completed"],
                    "unique_clicks": c["stats"]["unique_clicks"],
                    "total_clicks": c["stats"]["total_clicks"],
                    "ctr_pct": c["stats"]["ctr_pct"],
                    "revenue_per_click": c["revenue_per_click"],
                    "manual_revenue": c["manual_revenue"],
                    "estimated_revenue": c["stats"]["estimated_revenue"],
                }
                for c in camps
            ],
            key=lambda x: (x["estimated_revenue"], x["unique_clicks"], x["dms_delivered"]),
            reverse=True,
        )[:10]

        # Daily click trend + recent click events strictly scoped to (user_id, ig_account_id)
        days = max(1, min(90, int(days or 14)))
        cutoff = time.time() - (days * 86400)
        with self._lock, self._conn() as c:
            ev_rows = c.execute(
                """
                SELECT e.id, e.campaign_id, e.ig_user_id, e.click_token, e.is_unique,
                       e.clicked_at, e.referrer,
                       cp.post_title, cp.comment_keyword, s.ig_username
                FROM campaign_click_events e
                JOIN campaigns cp ON cp.id = e.campaign_id
                LEFT JOIN campaign_dm_states s ON s.id = e.state_id
                WHERE e.user_id = ? AND e.ig_account_id = ? AND e.clicked_at >= ?
                ORDER BY e.clicked_at DESC
                LIMIT 200
                """,
                (uid, acct, cutoff),
            ).fetchall()

        day_buckets: Dict[str, Dict[str, int]] = {}
        recent_clicks: List[Dict[str, Any]] = []
        for idx, r in enumerate(ev_rows):
            dt_str = datetime.fromtimestamp(float(r["clicked_at"]), tz=timezone.utc).strftime("%Y-%m-%d")
            bucket = day_buckets.setdefault(dt_str, {"total": 0, "unique": 0})
            bucket["total"] += 1
            if int(r["is_unique"] or 0) == 1:
                bucket["unique"] += 1
            if idx < 15:
                recent_clicks.append(
                    {
                        "campaign_id": int(r["campaign_id"]),
                        "post_title": r["post_title"] or f"Campaign #{r['campaign_id']}",
                        "comment_keyword": r["comment_keyword"] or "",
                        "ig_username": r["ig_username"] or "",
                        "is_unique": bool(r["is_unique"]),
                        "clicked_at": float(r["clicked_at"]),
                    }
                )

        daily_trend = [
            {"date": d, "total_clicks": vals["total"], "unique_clicks": vals["unique"]}
            for d, vals in sorted(day_buckets.items())
        ]

        return {
            "currency": settings["currency"],
            "summary": {
                "total_comments": total_comments,
                "matched_users": matched_users,
                "opening_sent": opening_sent,
                "opening_read": opening_read,
                "follow_verified": follow_verified,
                "dms_delivered": dms_delivered,
                "unique_clicks": unique_clicks,
                "total_clicks": total_clicks,
                "ctr_pct": _pct(unique_clicks, dms_delivered),
                "comment_to_dm_pct": _pct(dms_delivered, matched_users),
                "click_revenue": click_revenue,
                "manual_revenue": manual_revenue,
                "estimated_revenue": estimated_revenue,
                "revenue_per_dm": round(estimated_revenue / dms_delivered, 2) if dms_delivered > 0 else 0.0,
            },
            "stages": stages,
            "top_campaigns": top_campaigns,
            "daily_trend": daily_trend,
            "recent_clicks": recent_clicks,
        }
