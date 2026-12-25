import hashlib
import hmac
import secrets
import time

from fastapi import Request

from app.config import settings

ADULT_COOKIE = "gather_adult"
ADULT_TTL_SECONDS = 30 * 24 * 60 * 60


def _signature(value: str, purpose: str) -> str:
    key = settings.session_secret.encode("utf-8")
    return hmac.new(key, f"{purpose}:{value}".encode("utf-8"), hashlib.sha256).hexdigest()


def create_signed_value(purpose: str, ttl_seconds: int) -> str:
    payload = f"{int(time.time())}:{secrets.token_urlsafe(18)}"
    return f"{payload}:{_signature(payload, purpose)}"


def verify_signed_value(value: str | None, purpose: str, ttl_seconds: int) -> bool:
    if not value:
        return False
    try:
        timestamp, nonce, signature = value.split(":", 2)
        issued_at = int(timestamp)
    except (ValueError, TypeError):
        return False
    payload = f"{timestamp}:{nonce}"
    if (
        issued_at > time.time() + 60
        or time.time() - issued_at > ttl_seconds
        or not hmac.compare_digest(signature, _signature(payload, purpose))
    ):
        return False
    return True


def has_adult_access(request: Request) -> bool:
    return verify_signed_value(
        request.cookies.get(ADULT_COOKIE),
        "adult",
        ADULT_TTL_SECONDS,
    )
