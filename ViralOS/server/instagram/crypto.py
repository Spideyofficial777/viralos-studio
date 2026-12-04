"""Cryptographic utilities for ViralOS Instagram OAuth, token storage, and Meta webhooks."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Dict, Iterable, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TOKEN_PREFIX = "v1"


def resolve_encryption_key_bytes(key_hex: Optional[str] = None, fallback_seed_path: Optional[Path] = None) -> bytes:
    """Resolve 32-byte AES-256 key from 64-hex-char ENCRYPTION_KEY env var (or dev fallback)."""
    raw = (key_hex if key_hex is not None else os.getenv("ENCRYPTION_KEY", "")).strip()
    if raw:
        if len(raw) != 64:
            raise ValueError("ENCRYPTION_KEY must be exactly 64 hex characters (32 bytes for AES-256-GCM).")
        try:
            return bytes.fromhex(raw)
        except ValueError as exc:
            raise ValueError("ENCRYPTION_KEY must be valid hexadecimal.") from exc

    # Dev/local fallback: derive stable 32-byte key from FLASK_SECRET_KEY or persisted secret file
    env_secret = os.getenv("FLASK_SECRET_KEY", "").strip()
    if env_secret:
        return hashlib.sha256(f"viralos-ig-aes256:{env_secret}".encode("utf-8")).digest()
    if fallback_seed_path is not None:
        fallback_seed_path.parent.mkdir(parents=True, exist_ok=True)
        if fallback_seed_path.exists():
            stored = fallback_seed_path.read_text(encoding="utf-8").strip()
            if len(stored) == 64:
                return bytes.fromhex(stored)
        generated = secrets.token_hex(32)
        fallback_seed_path.write_text(generated, encoding="utf-8")
        return bytes.fromhex(generated)
    raise ValueError("ENCRYPTION_KEY (64 hex characters) is required to encrypt Instagram tokens.")


def encrypt_token(plaintext: str, key_hex: Optional[str] = None, fallback_seed_path: Optional[Path] = None) -> str:
    """Encrypt an Instagram/Meta access token using AES-256-GCM with 16-byte IV and 16-byte auth tag."""
    if not plaintext:
        return ""
    key = resolve_encryption_key_bytes(key_hex=key_hex, fallback_seed_path=fallback_seed_path)
    iv = os.urandom(16)
    aesgcm = AESGCM(key)
    ct_and_tag = aesgcm.encrypt(iv, plaintext.encode("utf-8"), None)
    # AESGCM appends the 16-byte authentication tag to the end of ciphertext
    ciphertext, auth_tag = ct_and_tag[:-16], ct_and_tag[-16:]
    return f"{TOKEN_PREFIX}:{iv.hex()}:{auth_tag.hex()}:{ciphertext.hex()}"


def decrypt_token(encoded: str, key_hex: Optional[str] = None, fallback_seed_path: Optional[Path] = None) -> str:
    """Decrypt an AES-256-GCM encrypted token string."""
    if not encoded:
        return ""
    parts = encoded.split(":")
    if len(parts) != 4 or parts[0] != TOKEN_PREFIX:
        raise ValueError("Invalid encrypted token format.")
    _, iv_hex, tag_hex, ct_hex = parts
    iv = bytes.fromhex(iv_hex)
    auth_tag = bytes.fromhex(tag_hex)
    ciphertext = bytes.fromhex(ct_hex)
    if len(iv) != 16 or len(auth_tag) != 16:
        raise ValueError("Invalid AES-256-GCM IV or authentication tag length.")
    key = resolve_encryption_key_bytes(key_hex=key_hex, fallback_seed_path=fallback_seed_path)
    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(iv, ciphertext + auth_tag, None)
    return plaintext.decode("utf-8")


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode(val + pad)


def sign_oauth_state(user_id: int, secret: str, now: Optional[float] = None) -> str:
    """Create HMAC-SHA256 signed CSRF state carrying user_id and timestamp."""
    if not secret:
        raise ValueError("OAuth state signing secret is required.")
    ts = int(now if now is not None else time.time())
    payload = json.dumps(
        {"user_id": int(user_id), "ts": ts, "nonce": secrets.token_hex(8)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    body = _b64url_encode(payload)
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_oauth_state(
    state: str,
    secret: str,
    max_age_seconds: int = 600,
    now: Optional[float] = None,
) -> Dict:
    """Verify HMAC-SHA256 signed CSRF state; rejects tampered, expired (>10m), or future timestamps."""
    if not state or "." not in state or not secret:
        raise ValueError("Invalid or missing OAuth state.")
    body, provided_sig = state.rsplit(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ValueError("OAuth state signature mismatch.")
    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception as exc:
        raise ValueError("Malformed OAuth state payload.") from exc

    ts = payload.get("ts")
    user_id = payload.get("user_id")
    if not isinstance(ts, (int, float)) or not isinstance(user_id, int):
        raise ValueError("OAuth state missing required fields.")

    current = now if now is not None else time.time()
    if ts > current:
        raise ValueError("OAuth state timestamp is in the future.")
    if (current - ts) > max_age_seconds:
        raise ValueError("OAuth state has expired.")
    return payload


def verify_webhook_signature(raw_body: bytes, signature_header: str, secrets_list: Iterable[str]) -> bool:
    """Verify Meta X-Hub-Signature-256 against multiple app secrets using timing-safe comparison."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    provided = signature_header[len("sha256="):].strip().lower()
    if len(provided) != 64:
        return False
    valid_secrets = [s.strip() for s in secrets_list if s and s.strip()]
    if not valid_secrets:
        return False
    matched = False
    for secret in valid_secrets:
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
        if hmac.compare_digest(provided, expected):
            matched = True
    return matched
