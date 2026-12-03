"""Lightweight, secure authentication & anti-bot/crawler protection.

- Password hashing: PBKDF2-HMAC-SHA256 (210,000 iterations, 16-byte salt).
- Session cookie: HttpOnly, SameSite=Lax, HMAC-SHA256 signed token (30 days).
- Anti-bot / anti-LLM crawler filtering & login rate limiting.
"""

import base64
from collections import defaultdict, deque
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Dict, Optional

from fastapi import HTTPException, Request, Response

from backend.config import DATA_DIR
from backend.db import get_user_by_id

SESSION_COOKIE_NAME = "emt_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
PBKDF2_ITERATIONS = 210_000

# Known search crawlers, AI scrapers & automated bot UAs blocked from UI
BLOCKED_UA_SUBSTRINGS = (
    "gptbot",
    "chatgpt-user",
    "oai-searchbot",
    "claudebot",
    "claude-web",
    "anthropic-ai",
    "perplexitybot",
    "ccbot",
    "google-extended",
    "googlebot",
    "bingbot",
    "bytespider",
    "amazonbot",
    "meta-externalagent",
    "facebookexternalhit",
    "applebot-extended",
    "ahrefsbot",
    "semrushbot",
    "mj12bot",
    "dotbot",
    "petalbot",
    "yandexbot",
    "baiduspider",
    "scrapy",
    "headlesschrome",
    "phantomjs",
)


def _load_or_create_secret() -> bytes:
    env_secret = os.environ.get("APP_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    secret_file = DATA_DIR / ".session_secret"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip().encode("utf-8")
    generated = secrets.token_urlsafe(48)
    secret_file.write_text(generated, encoding="utf-8")
    return generated.encode("utf-8")


SECRET_KEY = _load_or_create_secret()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_str, salt_hex, dk_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
        computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iter_str))
        return hmac.compare_digest(computed, expected)
    except Exception:
        return False


def create_session_token(user_id: int, username: str, display_name: str) -> str:
    payload = {
        "uid": user_id,
        "u": username,
        "n": display_name,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(SECRET_KEY, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def decode_session_token(token: str) -> Optional[dict]:
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected_sig = hmac.new(SECRET_KEY, b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        pad = "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def set_session_cookie(response: Response, request: Request, token: str) -> None:
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def get_current_user_optional(request: Request) -> Optional[dict]:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    payload = decode_session_token(token)
    if not payload:
        return None
    user = get_user_by_id(int(payload["uid"]))
    if user:
        return user
    # If container filesystem restarted (Render free tier), keep lightweight signed identity valid
    return {
        "id": int(payload["uid"]),
        "username": payload["u"],
        "display_name": payload.get("n") or payload["u"],
        "ephemeral": True,
    }


def require_user(request: Request) -> dict:
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sesión requerida")
    return user


def is_blocked_bot(user_agent: str) -> bool:
    ua = (user_agent or "").strip().lower()
    if not ua:
        return False
    return any(tok in ua for tok in BLOCKED_UA_SUBSTRINGS)


class SimpleRateLimiter:
    """In-memory sliding-window rate limiter per client IP."""

    def __init__(self, max_requests: int = 15, window_seconds: int = 300) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: Dict[str, deque] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = self._hits[key]
        while q and (now - q[0]) > self.window_seconds:
            q.popleft()
        if len(q) >= self.max_requests:
            raise HTTPException(
                status_code=429,
                detail="Demasiados intentos. Espera unos minutos antes de reintentar.",
            )
        q.append(now)


auth_rate_limiter = SimpleRateLimiter(max_requests=20, window_seconds=300)
