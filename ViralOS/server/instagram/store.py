"""SQLite persistence layer for ViralOS Instagram OAuth accounts, Comment-to-DM campaigns, leads, links, and durable queue."""
import json
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .crypto import decrypt_token, encrypt_token


def _parse_iso_ts(iso_str: Optional[str]) -> Optional[float]:
    if not iso_str or not str(iso_str).strip():
        return None
    s = str(iso_str).strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class InstagramStore:
    """Thread-safe SQLite store sharing ViralOS's viralos.db."""

    def __init__(self, db_path: Path, encryption_key_hex: Optional[str] = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.encryption_key_hex = encryption_key_hex
        self._fallback_key_path = self.db_path.parent / ".ig_enc_key"
        self._lock = threading.RLock()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str):
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _init_schema(self):
        with self._lock, self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS ig_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    instagram_id TEXT NOT NULL,
                    username TEXT DEFAULT '',
                    name TEXT DEFAULT '',
                    profile_picture_url TEXT DEFAULT '',
                    meta_login TEXT NOT NULL DEFAULT 'INSTAGRAM',
                    access_token_enc TEXT NOT NULL,
                    token_expires_at REAL,
                    page_id TEXT DEFAULT '',
                    page_name TEXT DEFAULT '',
                    webhook_subscribed INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    dm_blocked_until REAL NOT NULL DEFAULT 0,
                    dm_block_reason TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(user_id, instagram_id)
                );

                CREATE TABLE IF NOT EXISTS ig_campaigns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    account_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    trigger_type TEXT NOT NULL DEFAULT 'any_post',
                    target_media_id TEXT DEFAULT '',
                    target_media_caption TEXT DEFAULT '',
                    keyword_mode TEXT NOT NULL DEFAULT 'specific',
                    keywords_json TEXT NOT NULL DEFAULT '[]',
                    match_mode TEXT NOT NULL DEFAULT 'whole_word',
                    dm_trigger_enabled INTEGER NOT NULL DEFAULT 0,
                    public_reply_enabled INTEGER NOT NULL DEFAULT 0,
                    public_replies_json TEXT NOT NULL DEFAULT '[]',
                    opening_dm_enabled INTEGER NOT NULL DEFAULT 0,
                    opening_dm_text TEXT DEFAULT '',
                    opening_dm_button_label TEXT DEFAULT 'Send me the link',
                    opening_dm_fallback_minutes INTEGER NOT NULL DEFAULT 5,
                    follow_gate_enabled INTEGER NOT NULL DEFAULT 0,
                    follow_gate_text TEXT DEFAULT 'Follow our account first, then tap below to unlock your link!',
                    follow_gate_visit_profile INTEGER NOT NULL DEFAULT 1,
                    follow_gate_visit_label TEXT DEFAULT 'Visit profile',
                    follow_gate_button_label TEXT DEFAULT 'I''m following',
                    lead_capture_enabled INTEGER NOT NULL DEFAULT 0,
                    lead_capture_type TEXT NOT NULL DEFAULT 'email',
                    lead_capture_prompt TEXT DEFAULT 'Reply with your best email address to unlock your link!',
                    lead_capture_invalid_msg TEXT DEFAULT 'That doesn''t look valid — please reply with a valid email or phone number.',
                    lead_capture_send_welcome_email INTEGER NOT NULL DEFAULT 0,
                    lead_capture_email_template TEXT NOT NULL DEFAULT 'welcome',
                    lead_capture_email_subject TEXT DEFAULT '',
                    lead_capture_email_body TEXT DEFAULT '',
                    lead_capture_email_attachment_url TEXT DEFAULT '',
                    lead_capture_email_cta_label TEXT DEFAULT 'Collect Material',
                    reward_dm_text TEXT NOT NULL DEFAULT 'Here is your link!',
                    buttons_json TEXT NOT NULL DEFAULT '[]',
                    followup_dm_enabled INTEGER NOT NULL DEFAULT 0,
                    followup_dm_delay_minutes INTEGER NOT NULL DEFAULT 0,
                    followup_dm_text TEXT DEFAULT '',
                    non_clicker_reminder_enabled INTEGER NOT NULL DEFAULT 0,
                    non_clicker_reminder_hours INTEGER NOT NULL DEFAULT 4,
                    non_clicker_reminder_text TEXT DEFAULT '',
                    scheduled_start_at TEXT DEFAULT '',
                    scheduled_end_at TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ig_tracked_links (
                    slug TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    campaign_id INTEGER NOT NULL,
                    button_index INTEGER NOT NULL DEFAULT 0,
                    label TEXT NOT NULL DEFAULT 'Open Link',
                    target_url TEXT NOT NULL,
                    clicks INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ig_link_clicks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug TEXT NOT NULL,
                    campaign_id INTEGER NOT NULL,
                    clicked_at REAL NOT NULL,
                    ip_hash TEXT DEFAULT '',
                    user_agent TEXT DEFAULT '',
                    recipient_hash TEXT DEFAULT '',
                    referrer TEXT DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_ig_clicks_camp_ts ON ig_link_clicks(campaign_id, clicked_at);

                CREATE TABLE IF NOT EXISTS ig_delivery_claims (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id INTEGER NOT NULL,
                    account_id INTEGER NOT NULL,
                    comment_id TEXT NOT NULL,
                    recipient_ig_id TEXT NOT NULL,
                    recipient_username TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'claimed',
                    public_reply_sent INTEGER NOT NULL DEFAULT 0,
                    dm_delivery_unconfirmed INTEGER NOT NULL DEFAULT 0,
                    fallback_scheduled INTEGER NOT NULL DEFAULT 0,
                    error TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(campaign_id, comment_id)
                );

                CREATE TABLE IF NOT EXISTS ig_pending_leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    account_id INTEGER NOT NULL,
                    campaign_id INTEGER NOT NULL,
                    recipient_ig_id TEXT NOT NULL,
                    recipient_username TEXT DEFAULT '',
                    comment_id TEXT DEFAULT '',
                    capture_type TEXT NOT NULL DEFAULT 'email',
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(account_id, recipient_ig_id)
                );

                CREATE TABLE IF NOT EXISTS ig_leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    account_id INTEGER NOT NULL,
                    campaign_id INTEGER NOT NULL,
                    recipient_ig_id TEXT NOT NULL,
                    recipient_username TEXT DEFAULT '',
                    email TEXT DEFAULT '',
                    phone TEXT DEFAULT '',
                    source_comment_id TEXT DEFAULT '',
                    welcome_email_sent INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ig_dm_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_type TEXT NOT NULL,
                    user_id INTEGER NOT NULL DEFAULT 0,
                    account_id INTEGER NOT NULL DEFAULT 0,
                    campaign_id INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    run_after REAL NOT NULL DEFAULT 0,
                    last_error TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ig_queue_status_run ON ig_dm_queue(status, run_after);

                CREATE TABLE IF NOT EXISTS ig_rate_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ig_rate_acc_ts ON ig_rate_events(account_id, event_type, created_at);

                CREATE TABLE IF NOT EXISTS ig_block_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    commenter_ig_id TEXT NOT NULL,
                    error_code INTEGER NOT NULL,
                    error_subcode INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ig_worker_heartbeat (
                    worker_name TEXT PRIMARY KEY,
                    last_seen_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    details_json TEXT DEFAULT '{}'
                );
                """
            )
            # Safe additive migrations for existing SQLite databases
            self._ensure_column(c, "ig_campaigns", "target_media_caption", "TEXT DEFAULT ''")
            self._ensure_column(c, "ig_campaigns", "opening_dm_fallback_minutes", "INTEGER NOT NULL DEFAULT 5")
            self._ensure_column(c, "ig_campaigns", "follow_gate_visit_profile", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(c, "ig_campaigns", "follow_gate_visit_label", "TEXT DEFAULT 'Visit profile'")
            self._ensure_column(c, "ig_campaigns", "follow_gate_button_label", "TEXT DEFAULT 'I''m following'")
            self._ensure_column(c, "ig_campaigns", "non_clicker_reminder_enabled", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "ig_campaigns", "non_clicker_reminder_hours", "INTEGER NOT NULL DEFAULT 4")
            self._ensure_column(c, "ig_campaigns", "non_clicker_reminder_text", "TEXT DEFAULT ''")
            self._ensure_column(c, "ig_campaigns", "lead_capture_email_template", "TEXT NOT NULL DEFAULT 'welcome'")
            self._ensure_column(c, "ig_campaigns", "lead_capture_email_cta_label", "TEXT DEFAULT 'Collect Material'")
            self._ensure_column(c, "ig_link_clicks", "recipient_hash", "TEXT DEFAULT ''")
            self._ensure_column(c, "ig_link_clicks", "referrer", "TEXT DEFAULT ''")
            self._ensure_column(c, "ig_delivery_claims", "recipient_username", "TEXT DEFAULT ''")
            self._ensure_column(c, "ig_delivery_claims", "public_reply_sent", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "ig_delivery_claims", "dm_delivery_unconfirmed", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(c, "ig_delivery_claims", "fallback_scheduled", "INTEGER NOT NULL DEFAULT 0")

    def _enc(self, plaintext: str) -> str:
        return encrypt_token(plaintext, key_hex=self.encryption_key_hex, fallback_seed_path=self._fallback_key_path)

    def _dec(self, ciphertext: str) -> str:
        return decrypt_token(ciphertext, key_hex=self.encryption_key_hex, fallback_seed_path=self._fallback_key_path)

    # ---------- ACCOUNTS ----------
    def upsert_account(
        self,
        user_id: int,
        instagram_id: str,
        access_token: str,
        meta_login: str = "INSTAGRAM",
        username: str = "",
        name: str = "",
        profile_picture_url: str = "",
        token_expires_at: Optional[float] = None,
        page_id: str = "",
        page_name: str = "",
        webhook_subscribed: bool = False,
    ) -> Dict[str, Any]:
        now = time.time()
        enc_tok = self._enc(access_token)
        with self._lock, self._conn() as c:
            c.execute(
                """
                INSERT INTO ig_accounts (
                    user_id, instagram_id, username, name, profile_picture_url,
                    meta_login, access_token_enc, token_expires_at, page_id, page_name,
                    webhook_subscribed, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(user_id, instagram_id) DO UPDATE SET
                    username = excluded.username,
                    name = excluded.name,
                    profile_picture_url = excluded.profile_picture_url,
                    meta_login = excluded.meta_login,
                    access_token_enc = excluded.access_token_enc,
                    token_expires_at = excluded.token_expires_at,
                    page_id = excluded.page_id,
                    page_name = excluded.page_name,
                    webhook_subscribed = excluded.webhook_subscribed,
                    is_active = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id, str(instagram_id), username, name, profile_picture_url,
                    meta_login.upper(), enc_tok, token_expires_at, page_id, page_name,
                    1 if webhook_subscribed else 0, now, now,
                ),
            )
            row = c.execute(
                "SELECT * FROM ig_accounts WHERE user_id=? AND instagram_id=?",
                (user_id, str(instagram_id)),
            ).fetchone()
            return self._account_row(row, include_token=False)

    def _account_row(self, row: Optional[sqlite3.Row], include_token: bool = False) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        d = dict(row)
        enc = d.pop("access_token_enc", "")
        if include_token:
            d["access_token"] = self._dec(enc) if enc else ""
        d["webhook_subscribed"] = bool(d.get("webhook_subscribed"))
        d["is_active"] = bool(d.get("is_active"))
        d["is_dm_blocked"] = float(d.get("dm_blocked_until") or 0) > time.time()
        return d

    def list_accounts(self, user_id: Optional[int] = None, active_only: bool = True, include_token: bool = False) -> List[Dict[str, Any]]:
        q = "SELECT * FROM ig_accounts WHERE 1=1"
        params: List[Any] = []
        if user_id is not None:
            q += " AND user_id=?"
            params.append(user_id)
        if active_only:
            q += " AND is_active=1"
        q += " ORDER BY updated_at DESC"
        with self._lock, self._conn() as c:
            rows = c.execute(q, params).fetchall()
            return [self._account_row(r, include_token=include_token) for r in rows]

    def get_active_account(self, user_id: int, include_token: bool = False) -> Optional[Dict[str, Any]]:
        """Return the most recently updated active Instagram account for a user, or None."""
        accs = self.list_accounts(user_id=int(user_id), active_only=True, include_token=include_token)
        return accs[0] if accs else None

    def get_account(self, account_id: int, user_id: Optional[int] = None, include_token: bool = False) -> Optional[Dict[str, Any]]:
        q = "SELECT * FROM ig_accounts WHERE id=?"
        params: List[Any] = [account_id]
        if user_id is not None:
            q += " AND user_id=?"
            params.append(user_id)
        with self._lock, self._conn() as c:
            row = c.execute(q, params).fetchone()
            return self._account_row(row, include_token=include_token)

    def get_accounts_by_instagram_id(self, instagram_id: str, include_token: bool = True) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT * FROM ig_accounts WHERE instagram_id=? AND is_active=1",
                (str(instagram_id),),
            ).fetchall()
            return [self._account_row(r, include_token=include_token) for r in rows]

    def disconnect_account(self, account_id: int, user_id: int) -> bool:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE ig_accounts SET is_active=0, updated_at=? WHERE id=? AND user_id=?",
                (time.time(), account_id, user_id),
            )
            return cur.rowcount > 0

    def disconnect_other_accounts(self, user_id: int, keep_account_id: int) -> int:
        """Enforce 1 active Instagram account per ViralOS user login by deactivating any other accounts."""
        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE ig_accounts SET is_active=0, updated_at=? WHERE user_id=? AND id!=? AND is_active=1",
                (time.time(), user_id, keep_account_id),
            )
            return cur.rowcount

    def set_account_webhook_subscribed(self, account_id: int, subscribed: bool):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_accounts SET webhook_subscribed=?, updated_at=? WHERE id=?",
                (1 if subscribed else 0, time.time(), account_id),
            )

    def list_accounts_expiring_soon(self, days_before_expiry: int = 10) -> List[Dict[str, Any]]:
        """Return active INSTAGRAM-login accounts whose token expires within days_before_expiry days."""
        cutoff = time.time() + max(1, int(days_before_expiry)) * 86400
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT * FROM ig_accounts
                   WHERE is_active=1
                     AND meta_login='INSTAGRAM'
                     AND token_expires_at IS NOT NULL
                     AND token_expires_at <= ?""",
                (cutoff,),
            ).fetchall()
            return [self._account_row(r, include_token=True) for r in rows]

    def update_account_token(self, account_id: int, access_token: str, token_expires_at: Optional[float]):
        enc = encrypt_token(access_token, key_hex=self.encryption_key_hex, fallback_seed_path=self._fallback_key_path)
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_accounts SET access_token_enc=?, token_expires_at=?, updated_at=? WHERE id=?",
                (enc, token_expires_at, time.time(), account_id),
            )

    def set_account_dm_block(self, account_id: int, blocked_until: float, reason: str = ""):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_accounts SET dm_blocked_until=?, dm_block_reason=?, updated_at=? WHERE id=?",
                (blocked_until, reason[:400], time.time(), account_id),
            )

    # ---------- CAMPAIGNS ----------
    def _campaign_row(self, row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        d = dict(row)
        d["keywords"] = json.loads(d.pop("keywords_json", "[]") or "[]")
        d["public_replies"] = json.loads(d.pop("public_replies_json", "[]") or "[]")
        d["buttons"] = json.loads(d.pop("buttons_json", "[]") or "[]")
        for bcol in (
            "dm_trigger_enabled", "public_reply_enabled", "opening_dm_enabled",
            "follow_gate_enabled", "follow_gate_visit_profile", "lead_capture_enabled",
            "lead_capture_send_welcome_email", "followup_dm_enabled",
            "non_clicker_reminder_enabled",
        ):
            d[bcol] = bool(d.get(bcol))
        d["schedule_badge"] = self.compute_schedule_badge(d)
        return d

    @staticmethod
    def compute_schedule_badge(campaign: Dict[str, Any], now: Optional[float] = None) -> str:
        if campaign.get("status") == "paused":
            return "Paused"
        cur = now if now is not None else time.time()
        start_ts = _parse_iso_ts(campaign.get("scheduled_start_at"))
        end_ts = _parse_iso_ts(campaign.get("scheduled_end_at"))
        if end_ts is not None and cur > end_ts:
            return "Ended"
        if start_ts is not None and cur < start_ts:
            return "Scheduled"
        return "Active"

    @staticmethod
    def validate_schedule_window(start_iso: Optional[str], end_iso: Optional[str]):
        start_ts = _parse_iso_ts(start_iso)
        end_ts = _parse_iso_ts(end_iso)
        if start_ts is not None and end_ts is not None and end_ts <= start_ts:
            raise ValueError("scheduled_end_at must be strictly after scheduled_start_at.")

    def create_campaign(self, user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
        start_iso = (data.get("scheduled_start_at") or "").strip()
        end_iso = (data.get("scheduled_end_at") or "").strip()
        self.validate_schedule_window(start_iso, end_iso)

        followup_delay = int(data.get("followup_dm_delay_minutes") or 0)
        if followup_delay < 0 or followup_delay > 1440:
            raise ValueError("followup_dm_delay_minutes must be between 0 and 1440.")

        non_clicker_hours = max(1, min(20, int(data.get("non_clicker_reminder_hours") or 4)))

        raw_buttons = data.get("buttons") or []
        if len(raw_buttons) > 3:
            raise ValueError("At most 3 tracked link buttons are allowed per campaign.")

        now = time.time()
        keywords = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()]
        public_replies = [str(r).strip() for r in (data.get("public_replies") or []) if str(r).strip()]

        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO ig_campaigns (
                    user_id, account_id, name, status, trigger_type, target_media_id, target_media_caption,
                    keyword_mode, keywords_json, match_mode, dm_trigger_enabled,
                    public_reply_enabled, public_replies_json,
                    opening_dm_enabled, opening_dm_text, opening_dm_button_label, opening_dm_fallback_minutes,
                    follow_gate_enabled, follow_gate_text, follow_gate_visit_profile, follow_gate_visit_label, follow_gate_button_label,
                    lead_capture_enabled, lead_capture_type, lead_capture_prompt, lead_capture_invalid_msg,
                    lead_capture_send_welcome_email, lead_capture_email_template, lead_capture_email_subject, lead_capture_email_body, lead_capture_email_attachment_url, lead_capture_email_cta_label,
                    reward_dm_text, buttons_json,
                    followup_dm_enabled, followup_dm_delay_minutes, followup_dm_text,
                    non_clicker_reminder_enabled, non_clicker_reminder_hours, non_clicker_reminder_text,
                    scheduled_start_at, scheduled_end_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,?, ?, ?)
                """,
                (
                    user_id,
                    int(data["account_id"]),
                    (data.get("name") or "Untitled Campaign").strip(),
                    data.get("status") or "active",
                    data.get("trigger_type") or "any_post",
                    (data.get("target_media_id") or "").strip(),
                    (data.get("target_media_caption") or "").strip(),
                    data.get("keyword_mode") or "specific",
                    json.dumps(keywords),
                    data.get("match_mode") or "whole_word",
                    1 if data.get("dm_trigger_enabled") else 0,
                    1 if data.get("public_reply_enabled") else 0,
                    json.dumps(public_replies),
                    1 if data.get("opening_dm_enabled") else 0,
                    (data.get("opening_dm_text") or "").strip(),
                    ((data.get("opening_dm_button_label") or "Send me the link").strip())[:20],
                    max(1, int(data.get("opening_dm_fallback_minutes") or 5)),
                    1 if data.get("follow_gate_enabled") else 0,
                    (data.get("follow_gate_text") or "Follow our account first, then tap below to unlock your link!").strip(),
                    1 if data.get("follow_gate_visit_profile", True) else 0,
                    ((data.get("follow_gate_visit_label") or "Visit profile").strip())[:20],
                    ((data.get("follow_gate_button_label") or "I'm following").strip())[:20],
                    1 if data.get("lead_capture_enabled") else 0,
                    data.get("lead_capture_type") or "email",
                    (data.get("lead_capture_prompt") or "Reply with your best email address to unlock your link!").strip(),
                    (data.get("lead_capture_invalid_msg") or "Please reply with a valid email or phone number.").strip(),
                    1 if data.get("lead_capture_send_welcome_email") else 0,
                    ((data.get("lead_capture_email_template") or "welcome").strip().lower() if (data.get("lead_capture_email_template") or "").strip().lower() in ("welcome", "link_mail") else "welcome"),
                    (data.get("lead_capture_email_subject") or "").strip(),
                    (data.get("lead_capture_email_body") or "").strip(),
                    (data.get("lead_capture_email_attachment_url") or "").strip(),
                    (data.get("lead_capture_email_cta_label") or "Collect Material").strip(),
                    (data.get("reward_dm_text") or "Here is your link!").strip(),
                    "[]",
                    1 if data.get("followup_dm_enabled") else 0,
                    followup_delay,
                    (data.get("followup_dm_text") or "").strip(),
                    1 if data.get("non_clicker_reminder_enabled") else 0,
                    non_clicker_hours,
                    (data.get("non_clicker_reminder_text") or "").strip(),
                    start_iso,
                    end_iso,
                    now,
                    now,
                ),
            )
            campaign_id = cur.lastrowid
            stored_buttons = self._sync_tracked_links(c, user_id, campaign_id, raw_buttons)
            c.execute("UPDATE ig_campaigns SET buttons_json=? WHERE id=?", (json.dumps(stored_buttons), campaign_id))
            row = c.execute("SELECT * FROM ig_campaigns WHERE id=?", (campaign_id,)).fetchone()
            return self._campaign_row(row)

    def _sync_tracked_links(self, conn: sqlite3.Connection, user_id: int, campaign_id: int, buttons: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        """GramSetu-aligned tracked link sync: preserves existing slugs & click counts when editing a campaign."""
        existing_rows = conn.execute(
            "SELECT slug, button_index, clicks, created_at FROM ig_tracked_links WHERE campaign_id=? ORDER BY button_index ASC, created_at ASC",
            (campaign_id,),
        ).fetchall()
        existing_by_slug = {r["slug"]: r for r in existing_rows}
        now = time.time()
        stored: List[Dict[str, str]] = []
        kept_slugs: set = set()

        clean_buttons = [b for b in (buttons or [])[:3] if (b.get("url") or "").strip()]
        for idx, b in enumerate(clean_buttons):
            url = (b.get("url") or "").strip()
            label = ((b.get("label") or f"Link {idx + 1}").strip())[:20]
            req_slug = (b.get("slug") or "").strip()

            prev = None
            if req_slug and req_slug in existing_by_slug and req_slug not in kept_slugs:
                prev = existing_by_slug[req_slug]
            elif idx < len(existing_rows) and existing_rows[idx]["slug"] not in kept_slugs:
                prev = existing_rows[idx]

            if prev is not None:
                slug = prev["slug"]
                conn.execute(
                    "UPDATE ig_tracked_links SET button_index=?, label=?, target_url=? WHERE slug=?",
                    (idx, label, url, slug),
                )
            else:
                slug = req_slug or secrets.token_urlsafe(6)
                conn.execute(
                    """
                    INSERT INTO ig_tracked_links (slug, user_id, campaign_id, button_index, label, target_url, clicks, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (slug, user_id, campaign_id, idx, label, url, now),
                )
            kept_slugs.add(slug)
            stored.append({"label": label, "url": url, "slug": slug})

        # Remove only tracked links for buttons that were explicitly deleted
        for r in existing_rows:
            if r["slug"] not in kept_slugs:
                conn.execute("DELETE FROM ig_tracked_links WHERE slug=?", (r["slug"],))
        return stored

    def update_campaign(self, campaign_id: int, user_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_campaign(campaign_id, user_id=user_id)
        if not existing:
            return None
        start_iso = (data.get("scheduled_start_at") if "scheduled_start_at" in data else existing.get("scheduled_start_at") or "").strip()
        end_iso = (data.get("scheduled_end_at") if "scheduled_end_at" in data else existing.get("scheduled_end_at") or "").strip()
        self.validate_schedule_window(start_iso, end_iso)

        followup_delay = int(data.get("followup_dm_delay_minutes", existing.get("followup_dm_delay_minutes") or 0))
        if followup_delay < 0 or followup_delay > 1440:
            raise ValueError("followup_dm_delay_minutes must be between 0 and 1440.")

        with self._lock, self._conn() as c:
            fields: Dict[str, Any] = {"updated_at": time.time()}
            scalar_keys = [
                "name", "status", "trigger_type", "target_media_id", "target_media_caption",
                "keyword_mode", "match_mode", "opening_dm_text", "opening_dm_button_label",
                "opening_dm_fallback_minutes", "follow_gate_text", "follow_gate_visit_label", "follow_gate_button_label",
                "lead_capture_type", "lead_capture_prompt", "lead_capture_invalid_msg",
                "lead_capture_email_template", "lead_capture_email_subject", "lead_capture_email_body", "lead_capture_email_attachment_url", "lead_capture_email_cta_label",
                "reward_dm_text", "followup_dm_delay_minutes", "followup_dm_text",
                "non_clicker_reminder_hours", "non_clicker_reminder_text",
                "scheduled_start_at", "scheduled_end_at",
            ]
            for k in scalar_keys:
                if k in data:
                    val = data[k]
                    if k in ("opening_dm_button_label", "follow_gate_visit_label", "follow_gate_button_label") and isinstance(val, str):
                        val = val.strip()[:20]
                    if k == "non_clicker_reminder_hours":
                        val = max(1, min(20, int(val or 4)))
                    fields[k] = val
            bool_keys = [
                "dm_trigger_enabled", "public_reply_enabled", "opening_dm_enabled",
                "follow_gate_enabled", "follow_gate_visit_profile", "lead_capture_enabled",
                "lead_capture_send_welcome_email", "followup_dm_enabled",
                "non_clicker_reminder_enabled",
            ]
            for k in bool_keys:
                if k in data:
                    fields[k] = 1 if data[k] else 0
            if "keywords" in data:
                fields["keywords_json"] = json.dumps([str(x).strip() for x in (data["keywords"] or []) if str(x).strip()])
            if "public_replies" in data:
                fields["public_replies_json"] = json.dumps([str(x).strip() for x in (data["public_replies"] or []) if str(x).strip()])
            if "buttons" in data:
                if len(data["buttons"] or []) > 3:
                    raise ValueError("At most 3 tracked link buttons are allowed per campaign.")
                stored_buttons = self._sync_tracked_links(c, user_id, campaign_id, data["buttons"] or [])
                fields["buttons_json"] = json.dumps(stored_buttons)

            set_clause = ", ".join(f"{k}=?" for k in fields)
            c.execute(f"UPDATE ig_campaigns SET {set_clause} WHERE id=? AND user_id=?", (*fields.values(), campaign_id, user_id))
            row = c.execute("SELECT * FROM ig_campaigns WHERE id=?", (campaign_id,)).fetchone()
            return self._campaign_row(row)

    def delete_campaign(self, campaign_id: int, user_id: int) -> bool:
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM ig_tracked_links WHERE campaign_id=? AND user_id=?", (campaign_id, user_id))
            cur = c.execute("DELETE FROM ig_campaigns WHERE id=? AND user_id=?", (campaign_id, user_id))
            return cur.rowcount > 0

    def get_campaign(self, campaign_id: int, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        q = "SELECT * FROM ig_campaigns WHERE id=?"
        params: List[Any] = [campaign_id]
        if user_id is not None:
            q += " AND user_id=?"
            params.append(user_id)
        with self._lock, self._conn() as c:
            row = c.execute(q, params).fetchone()
            return self._campaign_row(row)

    def list_campaigns(self, user_id: Optional[int] = None, account_id: Optional[int] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM ig_campaigns WHERE 1=1"
        params: List[Any] = []
        if user_id is not None:
            q += " AND user_id=?"
            params.append(user_id)
        if account_id is not None:
            q += " AND account_id=?"
            params.append(account_id)
        q += " ORDER BY created_at ASC"
        with self._lock, self._conn() as c:
            rows = c.execute(q, params).fetchall()
            out = []
            for r in rows:
                camp = self._campaign_row(r)
                camp["stats"] = self._campaign_stats(c, camp["id"])
                out.append(camp)
            return out

    def _campaign_stats(self, conn: sqlite3.Connection, campaign_id: int) -> Dict[str, Any]:
        dms_sent = conn.execute(
            "SELECT COUNT(*) FROM ig_delivery_claims WHERE campaign_id=? AND status IN ('opening_sent','follow_gate_sent','lead_prompt_sent','reward_sent')",
            (campaign_id,),
        ).fetchone()[0]
        rewards_sent = conn.execute(
            "SELECT COUNT(*) FROM ig_delivery_claims WHERE campaign_id=? AND status='reward_sent'",
            (campaign_id,),
        ).fetchone()[0]
        leads = conn.execute("SELECT COUNT(*) FROM ig_leads WHERE campaign_id=?", (campaign_id,)).fetchone()[0]
        total_clicks = conn.execute(
            "SELECT COALESCE(SUM(clicks), 0) FROM ig_tracked_links WHERE campaign_id=?", (campaign_id,)
        ).fetchone()[0]
        click_rows = conn.execute(
            "SELECT id, campaign_id, recipient_hash, ip_hash FROM ig_link_clicks WHERE campaign_id=?",
            (campaign_id,),
        ).fetchall()
        unique_clicks = self._count_unique_clicks(click_rows) if click_rows else int(total_clicks)
        denom = rewards_sent if rewards_sent > 0 else dms_sent
        ctr = self._calculate_ctr(unique_clicks, denom)
        return {
            "dms_sent": dms_sent,
            "rewards_sent": rewards_sent,
            "leads": leads,
            "clicks": unique_clicks,
            "unique_clicks": unique_clicks,
            "total_clicks": int(total_clicks),
            "ctr_percent": ctr,
        }

    def attach_next_reel_campaigns(self, user_id: int, media_id: str, caption: str = "", account_id: Optional[int] = None) -> int:
        """Auto-attach any pending 'next_reel' campaigns to a newly published Instagram Reel."""
        if not media_id:
            return 0
        q = "UPDATE ig_campaigns SET trigger_type='specific_post', target_media_id=?, target_media_caption=?, updated_at=? WHERE user_id=? AND trigger_type='next_reel' AND status='active'"
        params: List[Any] = [str(media_id), caption[:300], time.time(), user_id]
        if account_id is not None:
            q += " AND account_id=?"
            params.append(account_id)
        with self._lock, self._conn() as c:
            cur = c.execute(q, params)
            return cur.rowcount

    def bind_next_reel_campaign(self, campaign_id: int, media_id: str, caption: str = "") -> bool:
        """Bind a single pending 'next_reel' campaign to a specific auto-detected Reel."""
        if not media_id:
            return False
        with self._lock, self._conn() as c:
            cur = c.execute(
                """UPDATE ig_campaigns
                   SET trigger_type='specific_post', target_media_id=?, target_media_caption=?, updated_at=?
                   WHERE id=? AND trigger_type='next_reel'""",
                (str(media_id), (caption or "")[:300], time.time(), campaign_id),
            )
            return cur.rowcount > 0

    # ---------- TRACKED LINKS ----------
    @staticmethod
    def _click_visitor_key(row: Any) -> str:
        """GramSetu-aligned visitor key so repeat taps by one person count as 1 unique click."""
        r_hash = (row["recipient_hash"] or "").strip() if row["recipient_hash"] else ""
        ip_h = (row["ip_hash"] or "").strip() if row["ip_hash"] else ""
        if r_hash:
            visitor = f"r:{r_hash}"
        elif ip_h:
            visitor = f"ip:{ip_h}"
        else:
            visitor = f"click:{row['id']}"
        return f"{row['campaign_id']}:{visitor}"

    @classmethod
    def _count_unique_clicks(cls, rows: List[Any]) -> int:
        return len({cls._click_visitor_key(r) for r in rows})

    @staticmethod
    def _calculate_ctr(unique_clicks: int, sent: int) -> float:
        if sent <= 0:
            return 0.0
        return min(100.0, round((unique_clicks / sent) * 100.0, 1))

    def resolve_tracked_link(
        self,
        slug: str,
        record_click: bool = True,
        ip_hash: str = "",
        user_agent: str = "",
        recipient_hash: str = "",
        referrer: str = "",
    ) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            row = c.execute("SELECT * FROM ig_tracked_links WHERE slug=?", (slug,)).fetchone()
            if not row:
                return None
            if record_click:
                c.execute("UPDATE ig_tracked_links SET clicks = clicks + 1 WHERE slug=?", (slug,))
                c.execute(
                    "INSERT INTO ig_link_clicks (slug, campaign_id, clicked_at, ip_hash, user_agent, recipient_hash, referrer) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        slug,
                        row["campaign_id"],
                        time.time(),
                        ip_hash[:64],
                        user_agent[:250],
                        recipient_hash[:32],
                        referrer[:300],
                    ),
                )
            return dict(row)

    def get_click_analytics(
        self,
        user_id: int,
        campaign_id: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """GramSetu-aligned Click Collection & Link Analytics (unique vs total clicks, per-link breakdown, recent clicks)."""
        lim = max(1, min(500, int(limit or 100)))
        with self._lock, self._conn() as c:
            if campaign_id:
                link_rows = c.execute(
                    """
                    SELECT tl.*, camp.name AS campaign_name
                    FROM ig_tracked_links tl
                    LEFT JOIN ig_campaigns camp ON camp.id = tl.campaign_id
                    WHERE tl.user_id=? AND tl.campaign_id=?
                    ORDER BY tl.campaign_id DESC, tl.button_index ASC
                    """,
                    (user_id, int(campaign_id)),
                ).fetchall()
                click_rows = c.execute(
                    """
                    SELECT lc.*, tl.label AS link_label, tl.target_url AS target_url, camp.name AS campaign_name
                    FROM ig_link_clicks lc
                    JOIN ig_tracked_links tl ON tl.slug = lc.slug
                    LEFT JOIN ig_campaigns camp ON camp.id = lc.campaign_id
                    WHERE tl.user_id=? AND lc.campaign_id=?
                    ORDER BY lc.clicked_at DESC
                    """,
                    (user_id, int(campaign_id)),
                ).fetchall()
                dms_sent = c.execute(
                    """
                    SELECT COUNT(*) FROM ig_delivery_claims dc
                    JOIN ig_campaigns camp ON camp.id = dc.campaign_id
                    WHERE camp.user_id=? AND dc.campaign_id=?
                      AND dc.status IN ('opening_dm_sent','follow_gate_sent','lead_prompt_sent','reward_sent','sent')
                    """,
                    (user_id, int(campaign_id)),
                ).fetchone()[0]
            else:
                link_rows = c.execute(
                    """
                    SELECT tl.*, camp.name AS campaign_name
                    FROM ig_tracked_links tl
                    LEFT JOIN ig_campaigns camp ON camp.id = tl.campaign_id
                    WHERE tl.user_id=?
                    ORDER BY tl.clicks DESC, tl.created_at DESC
                    """,
                    (user_id,),
                ).fetchall()
                click_rows = c.execute(
                    """
                    SELECT lc.*, tl.label AS link_label, tl.target_url AS target_url, camp.name AS campaign_name
                    FROM ig_link_clicks lc
                    JOIN ig_tracked_links tl ON tl.slug = lc.slug
                    LEFT JOIN ig_campaigns camp ON camp.id = lc.campaign_id
                    WHERE tl.user_id=?
                    ORDER BY lc.clicked_at DESC
                    """,
                    (user_id,),
                ).fetchall()
                dms_sent = c.execute(
                    """
                    SELECT COUNT(*) FROM ig_delivery_claims dc
                    JOIN ig_campaigns camp ON camp.id = dc.campaign_id
                    WHERE camp.user_id=?
                      AND dc.status IN ('opening_dm_sent','follow_gate_sent','lead_prompt_sent','reward_sent','sent')
                    """,
                    (user_id,),
                ).fetchone()[0]

        visitors_by_slug: Dict[str, set] = {}
        last_click_by_slug: Dict[str, float] = {}
        for cr in click_rows:
            slug = cr["slug"]
            visitors_by_slug.setdefault(slug, set()).add(self._click_visitor_key(cr))
            ts = float(cr["clicked_at"] or 0)
            if ts > last_click_by_slug.get(slug, 0.0):
                last_click_by_slug[slug] = ts

        links_out = []
        total_clicks = 0
        for lr in link_rows:
            slug = lr["slug"]
            raw_c = int(lr["clicks"] or 0)
            total_clicks += raw_c
            uniq_c = len(visitors_by_slug.get(slug, set())) if slug in visitors_by_slug else raw_c
            links_out.append({
                "slug": slug,
                "campaign_id": int(lr["campaign_id"]),
                "campaign_name": lr["campaign_name"] or f"Campaign #{lr['campaign_id']}",
                "button_index": int(lr["button_index"] or 0),
                "label": lr["label"] or "Open Link",
                "target_url": lr["target_url"] or "",
                "unique_clicks": uniq_c,
                "total_clicks": raw_c,
                "last_clicked_at": last_click_by_slug.get(slug, 0.0),
            })

        total_unique = self._count_unique_clicks(click_rows) if click_rows else total_clicks
        recent_out = [
            {
                "id": int(cr["id"]),
                "slug": cr["slug"],
                "campaign_id": int(cr["campaign_id"]),
                "campaign_name": cr["campaign_name"] or f"Campaign #{cr['campaign_id']}",
                "label": cr["link_label"] or "Open Link",
                "target_url": cr["target_url"] or "",
                "recipient_hash": cr["recipient_hash"] or "",
                "ip_hash": cr["ip_hash"] or "",
                "user_agent": cr["user_agent"] or "",
                "referrer": cr["referrer"] or "",
                "clicked_at": float(cr["clicked_at"] or 0),
            }
            for cr in click_rows[:lim]
        ]

        return {
            "summary": {
                "unique_clicks": total_unique,
                "total_clicks": total_clicks,
                "total_dms_sent": int(dms_sent),
                "ctr_percent": self._calculate_ctr(total_unique, int(dms_sent)),
                "tracked_links_count": len(links_out),
            },
            "links": links_out,
            "recent_clicks": recent_out,
        }

    def has_recipient_clicked(self, campaign_id: int, recipient_hash: str) -> bool:
        if not recipient_hash:
            return False
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM ig_link_clicks WHERE campaign_id=? AND recipient_hash=? LIMIT 1",
                (campaign_id, recipient_hash[:32]),
            ).fetchone()
            return row is not None

    # ---------- ATOMIC IDEMPOTENT CLAIMS ----------
    def try_claim_delivery(
        self,
        campaign_id: int,
        account_id: int,
        comment_id: str,
        recipient_ig_id: str,
        recipient_username: str = "",
    ) -> bool:
        """Atomically claim (campaign_id, comment_id) before sending any DM to prevent duplicates."""
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                INSERT OR IGNORE INTO ig_delivery_claims
                    (campaign_id, account_id, comment_id, recipient_ig_id, recipient_username, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'claimed', ?, ?)
                """,
                (campaign_id, account_id, str(comment_id), str(recipient_ig_id), recipient_username, now, now),
            )
            return cur.rowcount == 1

    def update_delivery_claim(
        self,
        campaign_id: int,
        comment_id: str,
        status: str,
        dm_delivery_unconfirmed: Optional[bool] = None,
        error: str = "",
    ):
        with self._lock, self._conn() as c:
            if dm_delivery_unconfirmed is not None:
                c.execute(
                    """
                    UPDATE ig_delivery_claims
                    SET status=?, dm_delivery_unconfirmed=?, error=?, updated_at=?
                    WHERE campaign_id=? AND comment_id=?
                    """,
                    (status, 1 if dm_delivery_unconfirmed else 0, error[:500], time.time(), campaign_id, str(comment_id)),
                )
            else:
                c.execute(
                    "UPDATE ig_delivery_claims SET status=?, error=?, updated_at=? WHERE campaign_id=? AND comment_id=?",
                    (status, error[:500], time.time(), campaign_id, str(comment_id)),
                )

    def mark_public_reply_sent(self, campaign_id: int, comment_id: str):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_delivery_claims SET public_reply_sent=1, updated_at=? WHERE campaign_id=? AND comment_id=?",
                (time.time(), campaign_id, str(comment_id)),
            )

    def mark_fallback_scheduled(self, campaign_id: int, comment_id: str) -> bool:
        """Atomically mark fallback_scheduled=1 for an opening_sent claim; returns True only once."""
        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                UPDATE ig_delivery_claims
                SET fallback_scheduled=1, updated_at=?
                WHERE campaign_id=? AND comment_id=? AND status='opening_sent' AND fallback_scheduled=0
                """,
                (time.time(), campaign_id, str(comment_id)),
            )
            return cur.rowcount == 1

    def has_any_comment_dm_sent(
        self,
        account_id: int,
        comment_id: str,
        exclude_campaign_id: Optional[int] = None,
    ) -> bool:
        """Meta allows strictly ONE private reply per comment across ALL campaigns."""
        q = """
            SELECT 1 FROM ig_delivery_claims
            WHERE account_id=? AND comment_id=?
              AND (status IN ('opening_sent','follow_gate_sent','lead_prompt_sent','reward_sent') OR dm_delivery_unconfirmed=1)
        """
        params: List[Any] = [account_id, str(comment_id)]
        if exclude_campaign_id is not None:
            q += " AND campaign_id != ?"
            params.append(exclude_campaign_id)
        q += " LIMIT 1"
        with self._lock, self._conn() as c:
            return c.execute(q, params).fetchone() is not None

    def get_opening_sent_claims_for_recipient(self, account_id: int, recipient_ig_id: str) -> List[Dict[str, Any]]:
        """Return opening_sent claims waiting for read-receipt fallback for this recipient."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                """
                SELECT * FROM ig_delivery_claims
                WHERE account_id=? AND recipient_ig_id=? AND status='opening_sent' AND fallback_scheduled=0
                ORDER BY created_at DESC
                """,
                (account_id, str(recipient_ig_id)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["dm_delivery_unconfirmed"] = bool(d.get("dm_delivery_unconfirmed"))
                d["public_reply_sent"] = bool(d.get("public_reply_sent"))
                d["fallback_scheduled"] = bool(d.get("fallback_scheduled"))
                out.append(d)
            return out

    def get_pending_interactive_claims_for_recipient(
        self,
        account_id: int,
        recipient_ig_id: str,
        recipient_username: str = "",
    ) -> List[Dict[str, Any]]:
        """Return opening_sent or follow_gate_sent claims for a user (matching real ID or synthetic user:<username>)."""
        uid = str(recipient_ig_id or "").strip()
        uname = str(recipient_username or "").strip().lstrip("@").lower()
        clauses = ["recipient_ig_id=?"]
        params: List[Any] = [int(account_id), uid]
        if uname:
            clauses.append("LOWER(recipient_username)=?")
            params.append(uname)
            clauses.append("LOWER(recipient_ig_id)=?")
            params.append(f"user:{uname}")
        where_user = " OR ".join(clauses)
        with self._lock, self._conn() as c:
            rows = c.execute(
                f"""
                SELECT * FROM ig_delivery_claims
                WHERE account_id=?
                  AND status IN ('opening_sent', 'follow_gate_sent')
                  AND ({where_user})
                ORDER BY created_at DESC
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_reward_sent_claim_for_recipient(
        self,
        account_id: int,
        recipient_ig_id: str,
        recipient_username: str = "",
        within_seconds: int = 7 * 86400,
    ) -> Optional[Dict[str, Any]]:
        """Return most recent reward_sent claim for a recipient (matching real ID or synthetic user:<username>)."""
        uid = str(recipient_ig_id or "").strip()
        uname = str(recipient_username or "").strip().lstrip("@").lower()
        clauses = ["recipient_ig_id=?"]
        params: List[Any] = [int(account_id), uid]
        if uname:
            clauses.append("LOWER(recipient_username)=?")
            params.append(uname)
            clauses.append("LOWER(recipient_ig_id)=?")
            params.append(f"user:{uname}")
        where_user = " OR ".join(clauses)
        cutoff = time.time() - max(60, int(within_seconds))
        params.append(cutoff)
        with self._lock, self._conn() as c:
            row = c.execute(
                f"""
                SELECT * FROM ig_delivery_claims
                WHERE account_id=?
                  AND status = 'reward_sent'
                  AND ({where_user})
                  AND updated_at >= ?
                ORDER BY updated_at DESC, created_at DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return dict(row) if row else None

    def get_delivery_claim(self, campaign_id: int, comment_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM ig_delivery_claims WHERE campaign_id=? AND comment_id=?",
                (campaign_id, str(comment_id)),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["dm_delivery_unconfirmed"] = bool(d.get("dm_delivery_unconfirmed"))
            d["public_reply_sent"] = bool(d.get("public_reply_sent"))
            d["fallback_scheduled"] = bool(d.get("fallback_scheduled"))
            return d

    # ---------- PENDING & CAPTURED LEADS ----------
    def set_pending_lead(
        self,
        user_id: int,
        account_id: int,
        campaign_id: int,
        recipient_ig_id: str,
        capture_type: str,
        comment_id: str = "",
        recipient_username: str = "",
        ttl_seconds: int = 86400,
    ):
        now = time.time()
        with self._lock, self._conn() as c:
            c.execute(
                """
                INSERT INTO ig_pending_leads
                    (user_id, account_id, campaign_id, recipient_ig_id, recipient_username, comment_id, capture_type, expires_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, recipient_ig_id) DO UPDATE SET
                    campaign_id = excluded.campaign_id,
                    recipient_username = excluded.recipient_username,
                    comment_id = excluded.comment_id,
                    capture_type = excluded.capture_type,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at
                """,
                (user_id, account_id, campaign_id, str(recipient_ig_id), recipient_username, str(comment_id), capture_type, now + ttl_seconds, now),
            )

    def get_pending_lead(self, account_id: int, recipient_ig_id: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT * FROM ig_pending_leads WHERE account_id=? AND recipient_ig_id=? AND expires_at > ?",
                (account_id, str(recipient_ig_id), now),
            ).fetchone()
            return dict(row) if row else None

    def clear_pending_lead(self, account_id: int, recipient_ig_id: str):
        with self._lock, self._conn() as c:
            c.execute(
                "DELETE FROM ig_pending_leads WHERE account_id=? AND recipient_ig_id=?",
                (account_id, str(recipient_ig_id)),
            )

    def has_captured_lead(self, campaign_id: int, recipient_ig_id: str) -> bool:
        with self._lock, self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM ig_leads WHERE campaign_id=? AND recipient_ig_id=? LIMIT 1",
                (campaign_id, str(recipient_ig_id)),
            ).fetchone()
            return row is not None

    def save_lead(
        self,
        user_id: int,
        account_id: int,
        campaign_id: int,
        recipient_ig_id: str,
        recipient_username: str = "",
        email: str = "",
        phone: str = "",
        source_comment_id: str = "",
        welcome_email_sent: bool = False,
    ) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO ig_leads
                    (user_id, account_id, campaign_id, recipient_ig_id, recipient_username, email, phone, source_comment_id, welcome_email_sent, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, account_id, campaign_id, str(recipient_ig_id), recipient_username, email, phone, str(source_comment_id), 1 if welcome_email_sent else 0, time.time()),
            )
            return cur.lastrowid

    def list_leads(self, user_id: int, campaign_id: Optional[int] = None, limit: int = 500) -> List[Dict[str, Any]]:
        q = """
            SELECT l.*, c.name AS campaign_name
            FROM ig_leads l
            LEFT JOIN ig_campaigns c ON c.id = l.campaign_id
            WHERE l.user_id = ?
        """
        params: List[Any] = [user_id]
        if campaign_id is not None:
            q += " AND l.campaign_id = ?"
            params.append(campaign_id)
        q += " ORDER BY l.created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock, self._conn() as c:
            return [dict(r) for r in c.execute(q, params).fetchall()]

    # ---------- DURABLE QUEUE ----------
    def enqueue_job(
        self,
        job_type: str,
        payload: Dict[str, Any],
        user_id: int = 0,
        account_id: int = 0,
        campaign_id: int = 0,
        run_after: float = 0.0,
        max_attempts: int = 5,
    ) -> int:
        now = time.time()
        with self._lock, self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO ig_dm_queue
                    (job_type, user_id, account_id, campaign_id, payload_json, status, attempts, max_attempts, run_after, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
                """,
                (job_type, user_id, account_id, campaign_id, json.dumps(payload), max_attempts, run_after or now, now, now),
            )
            return cur.lastrowid

    def fetch_due_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock, self._conn() as c:
            rows = c.execute(
                """
                SELECT * FROM ig_dm_queue
                WHERE status IN ('queued', 'held') AND run_after <= ?
                ORDER BY run_after ASC, id ASC
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["payload"] = json.loads(d.pop("payload_json", "{}") or "{}")
                c.execute("UPDATE ig_dm_queue SET status='processing', updated_at=? WHERE id=?", (now, d["id"]))
                out.append(d)
            return out

    def complete_queue_job(self, queue_id: int):
        with self._lock, self._conn() as c:
            c.execute("UPDATE ig_dm_queue SET status='done', updated_at=? WHERE id=?", (time.time(), queue_id))

    def fail_queue_job(self, queue_id: int, error: str):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_dm_queue SET status='failed', last_error=?, updated_at=? WHERE id=?",
                (error[:500], time.time(), queue_id),
            )

    def hold_queue_job(self, queue_id: int, run_after: float, reason: str = ""):
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE ig_dm_queue SET status='held', run_after=?, last_error=?, updated_at=? WHERE id=?",
                (run_after, reason[:400], time.time(), queue_id),
            )

    def retry_or_fail_queue_job(self, queue_id: int, error: str, base_backoff_sec: int = 30) -> str:
        now = time.time()
        with self._lock, self._conn() as c:
            row = c.execute("SELECT attempts, max_attempts FROM ig_dm_queue WHERE id=?", (queue_id,)).fetchone()
            if not row:
                return "missing"
            attempts = int(row["attempts"]) + 1
            max_attempts = int(row["max_attempts"])
            if attempts >= max_attempts:
                c.execute(
                    "UPDATE ig_dm_queue SET status='failed', attempts=?, last_error=?, updated_at=? WHERE id=?",
                    (attempts, error[:500], now, queue_id),
                )
                return "failed"
            delay = min(1800, base_backoff_sec * (2 ** (attempts - 1)))
            c.execute(
                "UPDATE ig_dm_queue SET status='queued', attempts=?, run_after=?, last_error=?, updated_at=? WHERE id=?",
                (attempts, now + delay, error[:500], now, queue_id),
            )
            return "queued"

    def queue_backlog_stats(self) -> Dict[str, int]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT status, COUNT(*) AS cnt FROM ig_dm_queue GROUP BY status").fetchall()
            counts = {r["status"]: int(r["cnt"]) for r in rows}
            return {
                "queued": counts.get("queued", 0),
                "held": counts.get("held", 0),
                "processing": counts.get("processing", 0),
                "failed": counts.get("failed", 0),
                "done": counts.get("done", 0),
            }

    # ---------- RATE LIMITING & ACCOUNT-WIDE BLOCK DETECTOR ----------
    def record_rate_event(self, account_id: int, event_type: str = "dm_sent", now: Optional[float] = None):
        ts = now if now is not None else time.time()
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO ig_rate_events (account_id, event_type, created_at) VALUES (?, ?, ?)", (account_id, event_type, ts))
            c.execute("DELETE FROM ig_rate_events WHERE created_at < ?", (ts - 7200,))

    def count_recent_rate_events(self, account_id: int, event_type: str, window_seconds: int = 3600, now: Optional[float] = None) -> int:
        ts = now if now is not None else time.time()
        with self._lock, self._conn() as c:
            return int(
                c.execute(
                    "SELECT COUNT(*) FROM ig_rate_events WHERE account_id=? AND event_type=? AND created_at >= ?",
                    (account_id, event_type, ts - window_seconds),
                ).fetchone()[0]
            )

    def record_block_error(
        self,
        account_id: int,
        commenter_ig_id: str,
        error_code: int,
        error_subcode: int,
        window_seconds: int = 600,
        threshold: int = 3,
        pause_seconds: int = 1800,
        now: Optional[float] = None,
    ) -> Tuple[bool, float]:
        """Track code=100, subcode=2534001 across distinct commenters within 10 min; pause 30 min at 3."""
        ts = now if now is not None else time.time()
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO ig_block_events (account_id, commenter_ig_id, error_code, error_subcode, created_at) VALUES (?, ?, ?, ?, ?)",
                (account_id, str(commenter_ig_id), error_code, error_subcode, ts),
            )
            c.execute("DELETE FROM ig_block_events WHERE created_at < ?", (ts - 3600,))
            distinct_cnt = int(
                c.execute(
                    """
                    SELECT COUNT(DISTINCT commenter_ig_id) FROM ig_block_events
                    WHERE account_id=? AND error_code=100 AND error_subcode=2534001 AND created_at >= ?
                    """,
                    (account_id, ts - window_seconds),
                ).fetchone()[0]
            )
            if distinct_cnt >= threshold:
                until = ts + pause_seconds
                c.execute(
                    "UPDATE ig_accounts SET dm_blocked_until=?, dm_block_reason=?, updated_at=? WHERE id=?",
                    (until, f"Auto-paused 30m after {distinct_cnt} Meta 100/2534001 errors across distinct commenters", ts, account_id),
                )
                return True, until
            return False, 0.0

    def clear_block_events(self, account_id: int):
        """Reset consecutive block tracking after a successful comment DM."""
        with self._lock, self._conn() as c:
            c.execute("DELETE FROM ig_block_events WHERE account_id=?", (account_id,))

    # ---------- HEARTBEAT ----------
    def update_heartbeat(self, worker_name: str = "ig_automation_worker", status: str = "running", details: Optional[Dict] = None):
        with self._lock, self._conn() as c:
            c.execute(
                """
                INSERT INTO ig_worker_heartbeat (worker_name, last_seen_at, status, details_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(worker_name) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    status = excluded.status,
                    details_json = excluded.details_json
                """,
                (worker_name, time.time(), status, json.dumps(details or {})),
            )

    def get_heartbeats(self) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM ig_worker_heartbeat").fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d.pop("details_json", "{}") or "{}")
                d["age_seconds"] = round(max(0.0, time.time() - float(d["last_seen_at"])), 1)
                out.append(d)
            return out

    def db_ping(self) -> bool:
        try:
            with self._conn() as c:
                c.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False


    def duplicate_campaign(self, campaign_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """GramSetu-aligned 1-click campaign duplication: creates a paused copy with fresh tracked link slugs."""
        src = self.get_campaign(campaign_id, user_id=user_id)
        if not src:
            return None
        base_name = (src.get("name") or "Campaign").strip()
        suffix = " copy"
        if len(base_name) + len(suffix) <= 100:
            new_name = f"{base_name}{suffix}"
        else:
            new_name = f"{base_name[:100 - len(suffix)].rstrip()}{suffix}"

        clone_buttons = [
            {"label": b.get("label") or "Open Link", "url": b.get("url") or ""}
            for b in (src.get("buttons") or [])
            if b.get("url")
        ]
        clone_data = {
            "account_id": src["account_id"],
            "name": new_name,
            "status": "paused",
            "trigger_type": src.get("trigger_type") or "any_post",
            "target_media_id": src.get("target_media_id") or "",
            "target_media_caption": src.get("target_media_caption") or "",
            "keyword_mode": src.get("keyword_mode") or "specific",
            "keywords": list(src.get("keywords") or []),
            "match_mode": src.get("match_mode") or "whole_word",
            "dm_trigger_enabled": bool(src.get("dm_trigger_enabled")),
            "public_reply_enabled": bool(src.get("public_reply_enabled")),
            "public_replies": list(src.get("public_replies") or []),
            "opening_dm_enabled": bool(src.get("opening_dm_enabled")),
            "opening_dm_text": src.get("opening_dm_text") or "",
            "opening_dm_button_label": src.get("opening_dm_button_label") or "",
            "opening_dm_fallback_minutes": int(src.get("opening_dm_fallback_minutes") or 5),
            "follow_gate_enabled": bool(src.get("follow_gate_enabled")),
            "follow_gate_text": src.get("follow_gate_text") or "",
            "follow_gate_visit_profile": bool(src.get("follow_gate_visit_profile")),
            "follow_gate_visit_label": src.get("follow_gate_visit_label") or "Visit profile",
            "follow_gate_button_label": src.get("follow_gate_button_label") or "I'm following",
            "lead_capture_enabled": bool(src.get("lead_capture_enabled")),
            "lead_capture_fields": src.get("lead_capture_fields") or "email",
            "lead_capture_prompt": src.get("lead_capture_prompt") or "",
            "lead_capture_send_welcome_email": bool(src.get("lead_capture_send_welcome_email")),
            "lead_capture_email_template": src.get("lead_capture_email_template") or "welcome",
            "lead_capture_email_subject": src.get("lead_capture_email_subject") or "",
            "lead_capture_email_body": src.get("lead_capture_email_body") or "",
            "lead_capture_email_attachment_url": src.get("lead_capture_email_attachment_url") or "",
            "lead_capture_email_cta_label": src.get("lead_capture_email_cta_label") or "Collect Material",
            "reward_dm_text": src.get("reward_dm_text") or "",
            "buttons": clone_buttons,
            "followup_dm_enabled": bool(src.get("followup_dm_enabled")),
            "followup_dm_text": src.get("followup_dm_text") or "",
            "followup_dm_delay_minutes": int(src.get("followup_dm_delay_minutes") or 0),
            "non_clicker_reminder_enabled": bool(src.get("non_clicker_reminder_enabled")),
            "non_clicker_reminder_hours": int(src.get("non_clicker_reminder_hours") or 4),
            "non_clicker_reminder_text": src.get("non_clicker_reminder_text") or "",
            "scheduled_start_at": src.get("scheduled_start_at") or "",
            "scheduled_end_at": src.get("scheduled_end_at") or "",
        }
        return self.create_campaign(user_id, clone_data)

    def list_delivery_logs(
        self, user_id: int, campaign_id: Optional[int] = None, limit: int = 60
    ) -> List[Dict[str, Any]]:
        """Return recent DM delivery claims joined with campaign names for the Activity Logs drawer."""
        q = """
            SELECT d.id, d.campaign_id, d.comment_id, d.recipient_ig_id, d.recipient_username,
                   d.status, d.error AS error_message, d.public_reply_sent,
                   d.created_at, d.updated_at, c.name AS campaign_name
            FROM ig_delivery_claims d
            JOIN ig_campaigns c ON c.id = d.campaign_id
            WHERE c.user_id = ?
        """
        params: List[Any] = [user_id]
        if campaign_id:
            q += " AND d.campaign_id = ?"
            params.append(int(campaign_id))
        q += " ORDER BY d.updated_at DESC LIMIT ?"
        params.append(max(1, min(200, int(limit))))
        with self._lock, self._conn() as c:
            rows = c.execute(q, params).fetchall()
            return [dict(r) for r in rows]
