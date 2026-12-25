"""Short-lived tokens that prove a phone audio stream was started by our own api."""

import hashlib
import hmac
import time

from .config import Settings

LIFETIME_SECONDS = 120


def create_stream_token(settings: Settings, call_id: str) -> str:
    expires = int(time.time()) + LIFETIME_SECONDS
    return f"{expires}.{_sign(settings, call_id, expires)}"


def is_valid_stream_token(settings: Settings, call_id: str, token: str) -> bool:
    if settings.internal_api_token is None:
        return False
    expires, _, signature = token.partition(".")
    if not expires.isascii() or not expires.isdigit() or int(expires) < time.time():
        return False
    expected = _sign(settings, call_id, int(expires))
    return hmac.compare_digest(signature.encode(), expected.encode())


def _sign(settings: Settings, call_id: str, expires: int) -> str:
    if settings.internal_api_token is None:
        raise RuntimeError("INTERNAL_API_TOKEN is not set")
    key = settings.internal_api_token.get_secret_value().encode()
    return hmac.new(key, f"{call_id}.{expires}".encode(), hashlib.sha256).hexdigest()
