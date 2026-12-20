"""Meta Graph API & Dual Login (Unified Facebook Login for Business + Legacy Instagram Login) client."""
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

import requests
from config import cfg

log = logging.getLogger("viralos.instagram.meta_api")

LEGACY_SCOPES = (
    "instagram_business_basic,"
    "instagram_business_manage_messages,"
    "instagram_business_manage_comments,"
    "instagram_business_manage_insights"
)

RATE_LIMIT_CODES = {4, 17, 368, 613, 80002}
PERMISSION_CODES = {10, 100, 200}

# GramSetu NON_TEMPLATE_REJECTIONS: code=100 errors that are NOT button-template
# rejections and must NOT be retried as plain text (which would overwrite the
# real error or burn the single private reply).
NON_TEMPLATE_REJECTIONS = (
    re.compile(r"outside of allowed window", re.IGNORECASE),
    re.compile(r"invalid for a private reply", re.IGNORECASE),
    re.compile(r"requested user cannot be found", re.IGNORECASE),
)
TEMPLATE_HINT_RE = re.compile(r"template|button", re.IGNORECASE)


class MetaAPIError(RuntimeError):
    """Structured Meta Graph API error preserving code and subcode."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        code: Optional[int] = None,
        subcode: Optional[int] = None,
        payload: Optional[Dict] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.subcode = subcode
        self.payload = payload or {}


class TokenExpiredError(MetaAPIError):
    """Raised when Meta returns OAuth code 190 (expired/revoked token)."""


class RateLimitError(MetaAPIError):
    """Raised when Meta throttles requests (codes 4, 17, 368, 613, 80002)."""


class MetaPermissionError(MetaAPIError):
    """Raised on Meta permission / parameter rejection errors (codes 10, 100, 200)."""


def is_template_rejection(exc: MetaAPIError) -> bool:
    """Return True ONLY when Meta rejected the button template itself (GramSetu logic)."""
    if exc.code != 100:
        return False
    if exc.subcode == 2534001:
        return False
    msg = str(exc)
    if any(pat.search(msg) for pat in NON_TEMPLATE_REJECTIONS):
        return False
    return bool(TEMPLATE_HINT_RE.search(msg))


def meta_graph_api_version() -> str:
    return cfg.META_GRAPH_API_VERSION


def is_unified_login_enabled() -> bool:
    return bool(cfg.META_LOGIN_CONFIG_ID)


def graph_base_url(meta_login: str, version: Optional[str] = None) -> str:
    """Route API calls by meta_login mode: UNIFIED -> graph.facebook.com, INSTAGRAM -> graph.instagram.com."""
    ver = (version or meta_graph_api_version()).strip()
    if (meta_login or "").upper() == "UNIFIED":
        return f"https://graph.facebook.com/{ver}"
    return f"https://graph.instagram.com/{ver}"


def normalize_instagram_id(user_info: Dict[str, Any]) -> str:
    """Meta quirk: always store userInfo.user_id ?? userInfo.id so webhooks match account rows."""
    val = user_info.get("user_id") or user_info.get("id") or ""
    return str(val).strip()


def build_oauth_authorize_url(redirect_uri: str, state: str) -> Dict[str, str]:
    """Build either Unified Facebook Login for Business URL or Legacy Instagram Login URL."""
    config_id = cfg.META_LOGIN_CONFIG_ID
    if config_id:
        app_id = cfg.META_APP_ID
        if not app_id:
            raise ValueError("META_APP_ID is required when META_LOGIN_CONFIG_ID is set.")
        params = urlencode({
            "client_id": app_id,
            "config_id": config_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "prompt": "login",
            "state": state,
        })
        return {
            "meta_login": "UNIFIED",
            "url": f"https://www.facebook.com/dialog/oauth?{params}",
        }

    ig_app_id = cfg.INSTAGRAM_APP_ID
    if not ig_app_id:
        raise ValueError("INSTAGRAM_APP_ID (or META_APP_ID + META_LOGIN_CONFIG_ID) must be configured.")
    params = urlencode({
        "client_id": ig_app_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": LEGACY_SCOPES,
        "state": state,
    })
    return {
        "meta_login": "INSTAGRAM",
        "url": f"https://www.instagram.com/oauth/authorize?{params}",
    }


def _raise_for_meta_response(resp: requests.Response) -> Dict[str, Any]:
    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text[:400]}
    if not resp.ok or (isinstance(data, dict) and "error" in data and isinstance(data["error"], dict)):
        err = data.get("error", {}) if isinstance(data, dict) else {}
        msg = err.get("message") or data.get("error_message") or resp.text[:300]
        code = err.get("code")
        subcode = err.get("error_subcode")
        full_msg = f"Meta API HTTP {resp.status_code}: {msg}"
        kwargs = {
            "message": full_msg,
            "status_code": resp.status_code,
            "code": code,
            "subcode": subcode,
            "payload": data if isinstance(data, dict) else {},
        }
        if code == 190:
            raise TokenExpiredError(**kwargs)
        if code in RATE_LIMIT_CODES or resp.status_code == 429:
            raise RateLimitError(**kwargs)
        if code in PERMISSION_CODES:
            raise MetaPermissionError(**kwargs)
        raise MetaAPIError(**kwargs)
    return data if isinstance(data, dict) else {"data": data}


def exchange_unified_code(code: str, redirect_uri: str, session_http: Optional[requests.Session] = None) -> Dict[str, Any]:
    """Unified Login token exchange + /debug_token + assigned IG professional accounts discovery."""
    http = session_http or requests
    ver = meta_graph_api_version()
    app_id = cfg.META_APP_ID
    app_secret = cfg.FACEBOOK_APP_SECRET
    if not (app_id and app_secret):
        raise ValueError("META_APP_ID and FACEBOOK_APP_SECRET are required for Unified Login.")

    tok_resp = http.get(
        f"https://graph.facebook.com/{ver}/oauth/access_token",
        params={
            "client_id": app_id,
            "client_secret": app_secret,
            "redirect_uri": redirect_uri,
            "code": code,
        },
        timeout=25,
    )
    tok_data = _raise_for_meta_response(tok_resp)
    access_token = tok_data.get("access_token", "")
    if not access_token:
        raise MetaAPIError("Meta did not return an access_token.", status_code=502, payload=tok_data)

    # Check expiry via /debug_token (System User tokens have expires_at == 0 => never expiring)
    expires_at: Optional[float] = None
    try:
        dbg_resp = http.get(
            f"https://graph.facebook.com/{ver}/debug_token",
            params={
                "input_token": access_token,
                "access_token": f"{app_id}|{app_secret}",
            },
            timeout=20,
        )
        dbg_data = _raise_for_meta_response(dbg_resp).get("data", {})
        exp = dbg_data.get("expires_at")
        if isinstance(exp, (int, float)) and exp > 0:
            expires_at = float(exp)
        elif exp == 0:
            expires_at = None  # Never-expiring system user token
    except Exception as exc:
        log.warning("Could not inspect token via /debug_token: %s", exc)
        if tok_data.get("expires_in"):
            expires_at = time.time() + float(tok_data["expires_in"])

    accounts = get_assigned_instagram_accounts(access_token, ver=ver, session_http=http)
    return {
        "meta_login": "UNIFIED",
        "access_token": access_token,
        "token_expires_at": expires_at,
        "accounts": accounts,
    }


def get_assigned_instagram_accounts(
    access_token: str,
    ver: Optional[str] = None,
    session_http: Optional[requests.Session] = None,
) -> List[Dict[str, Any]]:
    """Fetch assigned IG accounts via /me/assigned_instagram_accounts (GramSetu Unified Login) with /me/accounts fallback."""
    http = session_http or requests
    version = ver or meta_graph_api_version()
    found: List[Dict[str, Any]] = []
    seen_ids = set()

    # 1. Primary Unified Login endpoint (GramSetu): /me/assigned_instagram_accounts
    try:
        assigned_resp = http.get(
            f"https://graph.facebook.com/{version}/me/assigned_instagram_accounts",
            params={
                "fields": "id,username",
                "access_token": access_token,
            },
            timeout=25,
        )
        assigned_data = _raise_for_meta_response(assigned_resp)
        for item in assigned_data.get("data", []):
            ig_id = normalize_instagram_id(item)
            if not ig_id or ig_id in seen_ids:
                continue
            seen_ids.add(ig_id)
            profile = {"username": item.get("username") or "", "name": "", "profile_picture_url": ""}
            try:
                p_resp = http.get(
                    f"https://graph.facebook.com/{version}/{ig_id}",
                    params={
                        "fields": "id,username,name,profile_picture_url",
                        "access_token": access_token,
                    },
                    timeout=15,
                )
                p_data = _raise_for_meta_response(p_resp)
                profile["username"] = p_data.get("username") or profile["username"]
                profile["name"] = p_data.get("name") or ""
                profile["profile_picture_url"] = p_data.get("profile_picture_url") or ""
            except Exception as p_exc:
                log.debug("Could not enrich assigned IG profile %s: %s", ig_id, p_exc)
            found.append({
                "instagram_id": ig_id,
                "username": profile["username"],
                "name": profile["name"],
                "profile_picture_url": profile["profile_picture_url"],
                "page_id": "",
                "page_name": "",
                "access_token": access_token,
                "meta_login": "UNIFIED",
            })
    except Exception as exc:
        log.debug("/me/assigned_instagram_accounts failed, falling back to /me/accounts: %s", exc)

    if found:
        return found

    # 2. Fallback for classic Page-linked Facebook Login tokens: /me/accounts
    resp = http.get(
        f"https://graph.facebook.com/{version}/me/accounts",
        params={
            "fields": "id,name,access_token,instagram_business_account{id,user_id,username,name,profile_picture_url}",
            "limit": 100,
            "access_token": access_token,
        },
        timeout=25,
    )
    data = _raise_for_meta_response(resp)
    for page in data.get("data", []):
        ig = page.get("instagram_business_account")
        if not isinstance(ig, dict):
            continue
        ig_id = normalize_instagram_id(ig)
        if not ig_id or ig_id in seen_ids:
            continue
        seen_ids.add(ig_id)
        found.append({
            "instagram_id": ig_id,
            "username": ig.get("username") or "",
            "name": ig.get("name") or page.get("name") or "",
            "profile_picture_url": ig.get("profile_picture_url") or "",
            "page_id": str(page.get("id") or ""),
            "page_name": page.get("name") or "",
            "access_token": page.get("access_token") or access_token,
            "meta_login": "UNIFIED",
        })

    if not found:
        raise MetaAPIError(
            "No Instagram account is assigned to this login. Add business_management to the Meta login configuration and connect again.",
            status_code=400,
        )
    return found


def exchange_legacy_code(code: str, redirect_uri: str, session_http: Optional[requests.Session] = None) -> Dict[str, Any]:
    """Legacy Instagram Login: short-lived exchange -> 60-day long-lived swap -> /me profile."""
    http = session_http or requests
    ver = meta_graph_api_version()
    ig_app_id = cfg.INSTAGRAM_APP_ID
    ig_app_secret = cfg.INSTAGRAM_APP_SECRET
    if not (ig_app_id and ig_app_secret):
        raise ValueError("INSTAGRAM_APP_ID and INSTAGRAM_APP_SECRET are required for Legacy Instagram Login.")

    short_resp = http.post(
        "https://api.instagram.com/oauth/access_token",
        data={
            "client_id": ig_app_id,
            "client_secret": ig_app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code": code,
        },
        timeout=25,
    )
    short_data = _raise_for_meta_response(short_resp)
    short_token = short_data.get("access_token", "")
    if not short_token:
        raise MetaAPIError("Instagram did not return a short-lived access_token.", status_code=502, payload=short_data)

    # Swap for 60-day long-lived token
    ll_resp = http.get(
        "https://graph.instagram.com/access_token",
        params={
            "grant_type": "ig_exchange_token",
            "client_secret": ig_app_secret,
            "access_token": short_token,
        },
        timeout=25,
    )
    ll_data = _raise_for_meta_response(ll_resp)
    long_token = ll_data.get("access_token") or short_token
    expires_in = float(ll_data.get("expires_in") or 5184000)  # 60 days default
    expires_at = time.time() + expires_in

    # Fetch user profile and normalize user_id ?? id
    me_resp = http.get(
        f"https://graph.instagram.com/{ver}/me",
        params={
            "fields": "user_id,id,username,name,profile_picture_url",
            "access_token": long_token,
        },
        timeout=20,
    )
    me_data = _raise_for_meta_response(me_resp)
    ig_id = normalize_instagram_id(me_data) or str(short_data.get("user_id") or "")
    if not ig_id:
        raise MetaAPIError("Could not determine Instagram user_id from /me.", status_code=502, payload=me_data)

    return {
        "meta_login": "INSTAGRAM",
        "access_token": long_token,
        "token_expires_at": expires_at,
        "accounts": [{
            "instagram_id": ig_id,
            "username": me_data.get("username") or "",
            "name": me_data.get("name") or "",
            "profile_picture_url": me_data.get("profile_picture_url") or "",
            "page_id": "",
            "page_name": "",
            "access_token": long_token,
            "meta_login": "INSTAGRAM",
        }],
    }


class MetaGraphClient:
    """Per-account Graph API client routing automatically by meta_login (UNIFIED vs INSTAGRAM)."""

    def __init__(
        self,
        instagram_id: str,
        access_token: str,
        meta_login: str = "INSTAGRAM",
        version: Optional[str] = None,
        session_http: Optional[requests.Session] = None,
    ):
        self.instagram_id = str(instagram_id)
        self.access_token = access_token
        inferred_login = (meta_login or "INSTAGRAM").upper()
        tok_str = str(access_token or "").strip()
        if tok_str.startswith("EAA"):
            inferred_login = "UNIFIED"
        elif tok_str.startswith("IGA"):
            inferred_login = "INSTAGRAM"
        self.meta_login = inferred_login
        self.version = version or meta_graph_api_version()
        self.base_url = graph_base_url(self.meta_login, self.version)
        self.http = session_http or requests

    def _auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"}

    def subscribe_webhooks(self, fields: Optional[List[str]] = None) -> Dict[str, Any]:
        sub_fields = list(fields or ["comments", "messages"])
        resp = self.http.post(
            f"{self.base_url}/{self.instagram_id}/subscribed_apps",
            headers=self._auth_headers(),
            json={"subscribed_fields": sub_fields},
            timeout=20,
        )
        return _raise_for_meta_response(resp)

    def reply_to_comment(self, comment_id: str, message: str) -> Dict[str, Any]:
        resp = self.http.post(
            f"{self.base_url}/{comment_id}/replies",
            headers=self._auth_headers(),
            json={"message": message[:2200]},
            timeout=20,
        )
        return _raise_for_meta_response(resp)

    def send_text_dm(self, recipient_id: str, text: str, comment_id: Optional[str] = None) -> Dict[str, Any]:
        recipient = {"comment_id": comment_id} if comment_id else {"id": str(recipient_id)}
        resp = self.http.post(
            f"{self.base_url}/{self.instagram_id}/messages",
            headers=self._auth_headers(),
            json={
                "recipient": recipient,
                "message": {"text": text[:1000]},
            },
            timeout=20,
        )
        return _raise_for_meta_response(resp)

    def send_button_template_dm(
        self,
        recipient_id: str,
        text: str,
        buttons: List[Dict[str, str]],
        comment_id: Optional[str] = None,
        allow_plain_text_fallback: bool = True,
    ) -> Dict[str, Any]:
        """Send mixed web_url / postback button template (max 3 buttons), with strict GramSetu template-rejection fallback."""
        recipient = {"comment_id": comment_id} if comment_id else {"id": str(recipient_id)}
        formatted_buttons = []
        for btn in buttons[:3]:
            btype = btn.get("type", "web_url")
            title = (btn.get("title") or "Open")[:20]
            if btype == "postback":
                formatted_buttons.append({
                    "type": "postback",
                    "title": title,
                    "payload": btn["payload"],
                })
            else:
                formatted_buttons.append({
                    "type": "web_url",
                    "title": title,
                    "url": btn["url"],
                })

        payload = {
            "recipient": recipient,
            "message": {
                "attachment": {
                    "type": "template",
                    "payload": {
                        "template_type": "button",
                        "text": text[:640],
                        "buttons": formatted_buttons,
                    },
                }
            },
        }
        try:
            resp = self.http.post(
                f"{self.base_url}/{self.instagram_id}/messages",
                headers=self._auth_headers(),
                json=payload,
                timeout=20,
            )
            return _raise_for_meta_response(resp)
        except MetaAPIError as exc:
            # Strict GramSetu fallback: ONLY fall back to plain text if Meta actually
            # rejected the template/button format — never on closed window / invalid private reply.
            if allow_plain_text_fallback and is_template_rejection(exc):
                link_lines = []
                for btn in buttons[:3]:
                    if btn.get("url"):
                        link_lines.append(f"{btn.get('title', 'Link')}: {btn['url']}")
                fallback_text = text + ("\n\n" + "\n".join(link_lines) if link_lines else "")
                return self.send_text_dm(recipient_id, fallback_text, comment_id=comment_id)
            raise

    def check_is_following(self, user_ig_id: str) -> Optional[bool]:
        """Check Meta's is_user_follow_business field. Returns True, False, or None (unverifiable)."""
        uid = str(user_ig_id or "").strip()
        if not uid or not uid.isdigit():
            return None
        try:
            resp = self.http.get(
                f"{self.base_url}/{user_ig_id}",
                headers=self._auth_headers(),
                params={"fields": "name,username,is_user_follow_business"},
                timeout=15,
            )
            data = _raise_for_meta_response(resp)
            val = data.get("is_user_follow_business")
            if isinstance(val, bool):
                return val
            return None
        except Exception as exc:
            log.warning("Could not verify is_user_follow_business for %s: %s", user_ig_id, exc)
            return None

    def get_user_username(self, user_ig_id: str) -> Optional[str]:
        """Resolve an IGSID to their @username for {username} personalization on postbacks."""
        try:
            resp = self.http.get(
                f"{self.base_url}/{user_ig_id}",
                headers=self._auth_headers(),
                params={"fields": "username"},
                timeout=15,
            )
            data = _raise_for_meta_response(resp)
            uname = (data.get("username") or "").strip()
            return uname or None
        except Exception as exc:
            log.debug("Could not resolve username for %s: %s", user_ig_id, exc)
            return None

    def list_recent_media(self, limit: int = 25) -> List[Dict[str, Any]]:
        node = self.instagram_id if self.meta_login == "UNIFIED" else "me"
        resp = self.http.get(
            f"{self.base_url}/{node}/media",
            params={
                "fields": "id,caption,media_type,media_product_type,media_url,thumbnail_url,timestamp,permalink,like_count,comments_count",
                "limit": limit,
                "access_token": self.access_token,
            },
            timeout=20,
        )
        return _raise_for_meta_response(resp).get("data", [])

    def get_media_summary(self, media_id: str) -> Dict[str, Any]:
        """Fetch basic metadata (comments_count, permalink, caption) for diagnostics."""
        resp = self.http.get(
            f"{self.base_url}/{media_id}",
            params={
                "fields": "id,caption,media_type,media_product_type,permalink,comments_count,like_count",
                "access_token": self.access_token,
            },
            timeout=15,
        )
        return _raise_for_meta_response(resp)

    def list_media_comments(self, media_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Fetch comments on a media item, with automatic fallback for Instagram Login field restrictions."""
        attempts = [
            {
                "fields": "id,text,timestamp,username,from{id,username},replies{id,username,from}",
                "order": "reverse_chronological",
                "limit": limit,
                "access_token": self.access_token,
            },
            {
                "fields": "id,text,timestamp,username,replies{id,username}",
                "limit": limit,
                "access_token": self.access_token,
            },
        ]
        last_err: Optional[Exception] = None
        for idx, params in enumerate(attempts):
            try:
                resp = self.http.get(
                    f"{self.base_url}/{media_id}/comments",
                    params=params,
                    timeout=20,
                )
                data = _raise_for_meta_response(resp).get("data", [])
                if data or idx == len(attempts) - 1:
                    return data
            except MetaAPIError as exc:
                last_err = exc
                if idx == len(attempts) - 1:
                    raise
                log.info(
                    "list_media_comments primary fields failed for media=%s (%s); retrying with basic fields.",
                    media_id,
                    exc,
                )
        if last_err is not None:
            raise last_err
        return []


def refresh_long_lived_token(access_token: str, session_http=None) -> Dict[str, Any]:
    """Refresh a long-lived Instagram Login token (valid ~60 days) before expiry (GramSetu-aligned).
    Note: Unified Login system user tokens do not use ig_refresh_token.
    """
    http = session_http or requests
    resp = http.get(
        "https://graph.instagram.com/refresh_access_token",
        params={
            "grant_type": "ig_refresh_token",
            "access_token": access_token,
        },
        timeout=20,
    )
    data = _raise_for_meta_response(resp)
    new_tok = (data.get("access_token") or "").strip()
    if not new_tok:
        raise MetaAPIError("Instagram token refresh returned no access_token.")
    expires_in = int(data.get("expires_in") or 5184000)
    return {
        "access_token": new_tok,
        "expires_in": expires_in,
        "token_expires_at": time.time() + expires_in,
    }
