"""Centralized configuration for ViralOS Studio.

All environment variables and default settings live in this single root file.
Values are read dynamically from environment variables (auto-loaded from `.env`
in the repository root) with sensible defaults defined in `DEFAULTS`.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent
VIRALOS_DIR = ROOT_DIR / "ViralOS"


def _load_dotenv_file(env_path: Path) -> None:
    """Load root `.env` via python-dotenv when available, with a lightweight fallback."""
    if not env_path.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except Exception:
        pass
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv_file(ROOT_DIR / ".env")


# =============================================================================
# CENTRALIZED DEFAULTS — Edit defaults here or override in `.env` / host env
# =============================================================================
DEFAULTS: Dict[str, Any] = {
    # --- Server & Runtime ---
    "PORT": 26175,
    "SERVER_PORT": 26175,
    "PUBLIC_BASE_URL": "https://viralos.apps.bot-hosting.cloud",
    "DATA_DIR": str(ROOT_DIR / "data"),
    "FLASK_SECRET_KEY": "",
    "DISABLE_POLLER": "0",
    # --- Admin Bootstrap ---
    "DEFAULT_ADMIN_EMAIL": "spidey@viralos.in",
    "DEFAULT_ADMIN_PASSWORD": "Admin@ViralOS2026",
    # --- Google Drive & Auto-Poller / Raw Clip Fetcher ---
    "DRIVE_FOLDER_ID": "1uj6Gpt7Eisa6W7SAoTNlt4Qv10MyAtWo",
    "AUTO_POLL_DRIVE": "true",
    "POLL_INTERVAL_SECONDS": 600,
    "RAW_CLIPS_FOLDER_ID": "1g1skRUFKv1rGNFBa0F1pJXQyFaw4hkkR",
    "FETCH_KEYWORD_FILTER": "GTA 6",
    "FETCH_DAILY_COUNT": 3,
    "YT_COOKIES_TXT": "",
    # --- Google / YouTube & Drive OAuth Fallbacks ---
    "GOOGLE_CLIENT_ID": "",
    "GOOGLE_CLIENT_SECRET": "",
    "GOOGLE_REFRESH_TOKEN": "",
    "DRIVE_CLIENT_ID": "",
    "DRIVE_CLIENT_SECRET": "",
    "DRIVE_REFRESH_TOKEN": "",
    # --- Meta / Instagram OAuth, Graph API & Webhooks ---
    "META_GRAPH_API_VERSION": "v25.0",
    "META_GRAPH_VERSION": "v21.0",
    "META_APP_ID": "",
    "META_LOGIN_CONFIG_ID": "",
    "FACEBOOK_APP_SECRET": "",
    "INSTAGRAM_APP_ID": "",
    "INSTAGRAM_APP_SECRET": "",
    "WEBHOOK_VERIFY_TOKEN": "",
    "ENCRYPTION_KEY": "",
    "IG_USER_ID": "",
    "META_ACCESS_TOKEN": "",
    # --- Instagram Automation Pacing & Polling ---
    "COMMENT_DM_MAX_PER_HOUR": 90,
    "FOLLOW_RECHECK_DELAYS_SEC": "20,40",
    "COMMENT_POLL_LOOKBACK_HOURS": 72,
    "COMMENT_POLL_MAX_PER_SWEEP": 30,
    # --- MailSetu Email & Magic Login ---
    "MAILSETU_BASE_URL": "https://equivalent-alisa-spideyofficial777-c749c4c7.apps.mistral.run",
    "MAILSETU_SEND_MODE": "platform",
    "MAILSETU_API_KEY": "",
    "MAILSETU_SMTP_ID": "1",
    "MAILSETU_FROM": "",
    "MAILSETU_REPLY_TO": "",
    "NOTIFY_EMAIL_TO": "",
    # --- Gemini Watermark Remover API ---
    "GEMINI_WATERMARK_API_URL": "",
    "GEMINI_WATERMARK_API_KEY": "",
    "GEMINI_WATERMARK_ENABLED": "false",
    "GEMINI_WATERMARK_TIMEOUT_SEC": 60,
}


class Config:
    """Dynamic configuration accessor reading live `os.environ` with `DEFAULTS` fallback."""

    ROOT_DIR = ROOT_DIR
    VIRALOS_DIR = VIRALOS_DIR
    DEFAULTS = DEFAULTS

    def get(self, key: str, default: Any = None) -> str:
        fallback = DEFAULTS.get(key, "") if default is None else default
        val = os.getenv(key)
        if val is None:
            return str(fallback) if fallback is not None else ""
        return val

    def str(self, key: str, default: Any = None) -> str:
        return self.get(key, default).strip()

    def int(self, key: str, default: Any = None, min_value: int | None = None) -> int:
        fallback = DEFAULTS.get(key, 0) if default is None else default
        raw = os.getenv(key)
        try:
            val = int(str(raw).strip()) if raw not in (None, "") else int(fallback)
        except (TypeError, ValueError):
            val = int(fallback)
        if min_value is not None:
            return max(min_value, val)
        return val

    def bool(self, key: str, default: Any = None) -> bool:
        val = self.str(key, default).lower()
        return val in ("1", "true", "yes", "on")

    # --- Server & Runtime ---
    @property
    def PORT(self) -> int:
        raw = os.getenv("PORT") or os.getenv("SERVER_PORT")
        try:
            return int(raw) if raw else int(DEFAULTS["PORT"])
        except ValueError:
            return int(DEFAULTS["PORT"])

    @property
    def PUBLIC_BASE_URL(self) -> str:
        return self.str("PUBLIC_BASE_URL").rstrip("/")

    @property
    def DATA_DIR(self) -> Path:
        return Path(self.str("DATA_DIR") or str(ROOT_DIR / "data"))

    @property
    def FLASK_SECRET_KEY(self) -> str:
        return self.str("FLASK_SECRET_KEY")

    @property
    def DISABLE_POLLER(self) -> bool:
        return self.str("DISABLE_POLLER") == "1"

    # --- Admin Bootstrap ---
    @property
    def DEFAULT_ADMIN_EMAIL(self) -> str:
        return self.str("DEFAULT_ADMIN_EMAIL").lower()

    @property
    def DEFAULT_ADMIN_PASSWORD(self) -> str:
        return self.get("DEFAULT_ADMIN_PASSWORD")

    # --- Google Drive & Fetcher ---
    @property
    def DRIVE_FOLDER_ID(self) -> str:
        return self.str("DRIVE_FOLDER_ID")

    @property
    def AUTO_POLL_DRIVE(self) -> bool:
        return self.bool("AUTO_POLL_DRIVE")

    @property
    def POLL_INTERVAL_SECONDS(self) -> int:
        return self.int("POLL_INTERVAL_SECONDS", min_value=30)

    @property
    def RAW_CLIPS_FOLDER_ID(self) -> str:
        return self.str("RAW_CLIPS_FOLDER_ID")

    @property
    def FETCH_KEYWORD_FILTER(self) -> str:
        return self.str("FETCH_KEYWORD_FILTER")

    @property
    def FETCH_DAILY_COUNT(self) -> int:
        return self.int("FETCH_DAILY_COUNT", min_value=1)

    @property
    def YT_COOKIES_TXT(self) -> str:
        return self.str("YT_COOKIES_TXT")

    # --- Google / YouTube & Drive OAuth ---
    @property
    def GOOGLE_CLIENT_ID(self) -> str:
        return self.str("GOOGLE_CLIENT_ID")

    @property
    def GOOGLE_CLIENT_SECRET(self) -> str:
        return self.str("GOOGLE_CLIENT_SECRET")

    @property
    def GOOGLE_REFRESH_TOKEN(self) -> str:
        return self.str("GOOGLE_REFRESH_TOKEN")

    @property
    def DRIVE_CLIENT_ID(self) -> str:
        return self.str("DRIVE_CLIENT_ID")

    @property
    def DRIVE_CLIENT_SECRET(self) -> str:
        return self.str("DRIVE_CLIENT_SECRET")

    @property
    def DRIVE_REFRESH_TOKEN(self) -> str:
        return self.str("DRIVE_REFRESH_TOKEN")

    # --- Meta / Instagram OAuth, Webhooks & Automation ---
    @property
    def META_GRAPH_API_VERSION(self) -> str:
        return self.str("META_GRAPH_API_VERSION") or "v25.0"

    @property
    def META_GRAPH_VERSION(self) -> str:
        return self.str("META_GRAPH_VERSION") or "v21.0"

    @property
    def META_APP_ID(self) -> str:
        return self.str("META_APP_ID")

    @property
    def META_LOGIN_CONFIG_ID(self) -> str:
        return self.str("META_LOGIN_CONFIG_ID")

    @property
    def FACEBOOK_APP_SECRET(self) -> str:
        return self.str("FACEBOOK_APP_SECRET")

    @property
    def INSTAGRAM_APP_ID(self) -> str:
        return self.str("INSTAGRAM_APP_ID")

    @property
    def INSTAGRAM_APP_SECRET(self) -> str:
        return self.str("INSTAGRAM_APP_SECRET")

    @property
    def WEBHOOK_VERIFY_TOKEN(self) -> str:
        return self.str("WEBHOOK_VERIFY_TOKEN")

    @property
    def ENCRYPTION_KEY(self) -> str:
        return self.str("ENCRYPTION_KEY")

    @property
    def IG_USER_ID(self) -> str:
        return self.str("IG_USER_ID")

    @property
    def META_ACCESS_TOKEN(self) -> str:
        return self.str("META_ACCESS_TOKEN")

    @property
    def COMMENT_DM_MAX_PER_HOUR(self) -> int:
        return self.int("COMMENT_DM_MAX_PER_HOUR", min_value=1)

    @property
    def FOLLOW_RECHECK_DELAYS_SEC(self) -> List[int]:
        raw = self.str("FOLLOW_RECHECK_DELAYS_SEC") or "20,40"
        delays: List[int] = []
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0:
                delays.append(int(part))
        return delays or [20, 40]

    @property
    def COMMENT_POLL_LOOKBACK_HOURS(self) -> int:
        return self.int("COMMENT_POLL_LOOKBACK_HOURS", min_value=1)

    @property
    def COMMENT_POLL_MAX_PER_SWEEP(self) -> int:
        return self.int("COMMENT_POLL_MAX_PER_SWEEP", min_value=1)

    # --- MailSetu ---
    @property
    def MAILSETU_BASE_URL(self) -> str:
        return self.str("MAILSETU_BASE_URL")

    @property
    def MAILSETU_SEND_MODE(self) -> str:
        return self.str("MAILSETU_SEND_MODE")

    @property
    def MAILSETU_API_KEY(self) -> str:
        return self.str("MAILSETU_API_KEY")

    @property
    def MAILSETU_SMTP_ID(self) -> str:
        return self.str("MAILSETU_SMTP_ID") or "1"

    @property
    def MAILSETU_FROM(self) -> str:
        return self.str("MAILSETU_FROM")

    @property
    def MAILSETU_REPLY_TO(self) -> str:
        return self.str("MAILSETU_REPLY_TO")

    @property
    def NOTIFY_EMAIL_TO(self) -> str:
        return self.str("NOTIFY_EMAIL_TO")

    # --- Gemini Watermark Remover API ---
    @property
    def GEMINI_WATERMARK_API_URL(self) -> str:
        return self.str("GEMINI_WATERMARK_API_URL").rstrip("/")

    @property
    def GEMINI_WATERMARK_API_KEY(self) -> str:
        return self.str("GEMINI_WATERMARK_API_KEY")

    @property
    def GEMINI_WATERMARK_ENABLED(self) -> bool:
        return self.bool("GEMINI_WATERMARK_ENABLED")

    @property
    def GEMINI_WATERMARK_TIMEOUT_SEC(self) -> int:
        return self.int("GEMINI_WATERMARK_TIMEOUT_SEC", min_value=5)


cfg = Config()
