"""SQLite persistence and encrypted configuration store for `ViralOS/gem`.

Uses the existing `viralos.db` SQLite database and `user_settings` table without
altering any existing ViralOS tables or migrations. API keys stored in the
database are encrypted at rest with AES-256-GCM via ViralOS's existing crypto
helper and are never exposed in plaintext to frontend code or API responses.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from config import cfg
from ViralOS.server.instagram.crypto import decrypt_token, encrypt_token

SETTING_ENABLED = "gem_watermark_enabled"
SETTING_API_URL = "gem_watermark_api_url"
SETTING_API_KEY_ENC = "gem_watermark_api_key_enc"
SETTING_CONN_STATUS = "gem_last_connection_status"


def mask_api_key(api_key: str) -> str:
    """Return a non-reversible masked preview of an API key."""
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 10:
        return "•" * len(key)
    prefix = key[:9] if key.startswith("gwr_") else key[:4]
    return f"{prefix}••••••••{key[-4:]}"


class GemStore:
    """Manages Gemini Watermark Remover settings and processed Drive file history."""

    def __init__(self, db_path: Path, db: Any, data_dir: Path):
        self.db_path = Path(db_path)
        self.db = db
        self.data_dir = Path(data_dir)
        self._seed_path = self.data_dir / ".gem_key_seed"
        self._lock = threading.Lock()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gem_processed_files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    drive_file_id TEXT NOT NULL,
                    drive_file_name TEXT NOT NULL DEFAULT '',
                    drive_modified_time TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    watermark_detected INTEGER NOT NULL DEFAULT 0,
                    watermark_removed INTEGER NOT NULL DEFAULT 0,
                    backup_path TEXT NOT NULL DEFAULT '',
                    processing_ms INTEGER NOT NULL DEFAULT 0,
                    request_id TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    processed_at REAL NOT NULL,
                    UNIQUE(user_id, drive_file_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_gem_processed_user_time
                ON gem_processed_files(user_id, processed_at DESC)
                """
            )

    def _encrypt_key(self, raw_key: str) -> str:
        if not raw_key:
            return ""
        return encrypt_token(raw_key, fallback_seed_path=self._seed_path)

    def _decrypt_key(self, encoded: str) -> str:
        if not encoded:
            return ""
        try:
            return decrypt_token(encoded, fallback_seed_path=self._seed_path)
        except Exception:
            return ""

    def get_effective_config(self, user_id: int) -> Dict[str, Any]:
        """Resolve effective backend config (per-user DB settings with env fallback).

        WARNING: Contains raw `api_key`. Only use server-side — never serialize
        directly into HTTP responses, HTML templates, or logs.
        """
        raw_enabled = self.db.get_setting(user_id, SETTING_ENABLED, "")
        if raw_enabled == "":
            enabled = bool(cfg.GEMINI_WATERMARK_ENABLED)
        else:
            enabled = str(raw_enabled).strip().lower() in ("1", "true", "yes", "on")

        saved_url = (self.db.get_setting(user_id, SETTING_API_URL, "") or "").strip()
        env_url = cfg.GEMINI_WATERMARK_API_URL
        api_url = saved_url or env_url
        url_source = "settings" if saved_url else ("env" if env_url else "none")

        enc_key = (self.db.get_setting(user_id, SETTING_API_KEY_ENC, "") or "").strip()
        saved_key = self._decrypt_key(enc_key) if enc_key else ""
        env_key = cfg.GEMINI_WATERMARK_API_KEY
        api_key = saved_key or env_key
        key_source = "settings" if saved_key else ("env" if env_key else "none")

        return {
            "enabled": enabled,
            "api_url": api_url,
            "api_key": api_key,
            "url_source": url_source,
            "key_source": key_source,
            "timeout_sec": cfg.GEMINI_WATERMARK_TIMEOUT_SEC,
        }

    def save_user_config(
        self,
        user_id: int,
        *,
        enabled: Optional[bool] = None,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        clear_api_key: bool = False,
    ) -> Dict[str, Any]:
        """Persist per-user Gemini Watermark Remover settings safely."""
        if enabled is not None:
            self.db.set_setting(user_id, SETTING_ENABLED, "true" if enabled else "false")
        if api_url is not None:
            self.db.set_setting(user_id, SETTING_API_URL, api_url.strip().rstrip("/"))
        if clear_api_key:
            self.db.set_setting(user_id, SETTING_API_KEY_ENC, "")
        elif api_key is not None and api_key.strip():
            self.db.set_setting(user_id, SETTING_API_KEY_ENC, self._encrypt_key(api_key.strip()))
        return self.get_public_config(user_id)

    def save_connection_status(self, user_id: int, status_payload: Dict[str, Any]) -> None:
        safe_payload = {
            "ok": bool(status_payload.get("ok")),
            "status": str(status_payload.get("status") or ("operational" if status_payload.get("ok") else "error")),
            "message": str(status_payload.get("message") or "")[:240],
            "version": str(status_payload.get("version") or ""),
            "key_name": str(status_payload.get("key_name") or ""),
            "daily_remaining": status_payload.get("daily_remaining"),
            "checked_at": float(status_payload.get("checked_at") or time.time()),
        }
        self.db.set_setting(user_id, SETTING_CONN_STATUS, json.dumps(safe_payload))

    def get_connection_status(self, user_id: int) -> Optional[Dict[str, Any]]:
        raw = self.db.get_setting(user_id, SETTING_CONN_STATUS, "")
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def get_public_config(self, user_id: int) -> Dict[str, Any]:
        """Return safe configuration state for the Settings UI (NEVER includes raw API key)."""
        eff = self.get_effective_config(user_id)
        raw_key = eff["api_key"]
        return {
            "enabled": eff["enabled"],
            "api_url": eff["api_url"],
            "url_source": eff["url_source"],
            "has_api_key": bool(raw_key),
            "api_key_masked": mask_api_key(raw_key),
            "key_source": eff["key_source"],
            "timeout_sec": eff["timeout_sec"],
            "connection_status": self.get_connection_status(user_id),
            "last_processing": self.get_last_processing_status(user_id),
            "recent_history": self.get_recent_history(user_id, limit=5),
        }

    def get_file_record(self, user_id: int, drive_file_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM gem_processed_files
                WHERE user_id = ? AND drive_file_id = ?
                """,
                (int(user_id), str(drive_file_id)),
            ).fetchone()
            return dict(row) if row else None

    def is_file_already_handled(
        self,
        user_id: int,
        drive_file_id: str,
        drive_modified_time: str = "",
    ) -> bool:
        """Prevent duplicate watermark processing of the same Drive cover image."""
        rec = self.get_file_record(user_id, drive_file_id)
        if not rec:
            return False
        if rec.get("status") not in ("replaced", "unchanged"):
            return False
        stored_mtime = (rec.get("drive_modified_time") or "").strip()
        incoming_mtime = (drive_modified_time or "").strip()
        if stored_mtime and incoming_mtime and stored_mtime != incoming_mtime:
            return False
        return True

    def record_processing_result(
        self,
        user_id: int,
        *,
        drive_file_id: str,
        drive_file_name: str,
        status: str,
        drive_modified_time: str = "",
        watermark_detected: bool = False,
        watermark_removed: bool = False,
        backup_path: str = "",
        processing_ms: int = 0,
        request_id: str = "",
        detail: str = "",
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO gem_processed_files (
                    user_id, drive_file_id, drive_file_name, drive_modified_time,
                    status, watermark_detected, watermark_removed, backup_path,
                    processing_ms, request_id, detail, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, drive_file_id) DO UPDATE SET
                    drive_file_name = excluded.drive_file_name,
                    drive_modified_time = excluded.drive_modified_time,
                    status = excluded.status,
                    watermark_detected = excluded.watermark_detected,
                    watermark_removed = excluded.watermark_removed,
                    backup_path = CASE
                        WHEN excluded.backup_path != '' THEN excluded.backup_path
                        ELSE gem_processed_files.backup_path
                    END,
                    processing_ms = excluded.processing_ms,
                    request_id = excluded.request_id,
                    detail = excluded.detail,
                    processed_at = excluded.processed_at
                """,
                (
                    int(user_id),
                    str(drive_file_id),
                    str(drive_file_name or ""),
                    str(drive_modified_time or ""),
                    str(status),
                    1 if watermark_detected else 0,
                    1 if watermark_removed else 0,
                    str(backup_path or ""),
                    int(processing_ms or 0),
                    str(request_id or ""),
                    str(detail or "")[:300],
                    now,
                ),
            )
        return self.get_file_record(user_id, drive_file_id) or {}

    def get_last_processing_status(self, user_id: int) -> Optional[Dict[str, Any]]:
        rows = self.get_recent_history(user_id, limit=1)
        return rows[0] if rows else None

    def get_recent_history(self, user_id: int, limit: int = 5) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                """
                SELECT drive_file_id, drive_file_name, status,
                       watermark_detected, watermark_removed,
                       processing_ms, request_id, detail, processed_at
                FROM gem_processed_files
                WHERE user_id = ?
                ORDER BY processed_at DESC
                LIMIT ?
                """,
                (int(user_id), max(1, int(limit))),
            ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                d["watermark_detected"] = bool(d.get("watermark_detected"))
                d["watermark_removed"] = bool(d.get("watermark_removed"))
                out.append(d)
            return out
