"""Password hashing, JWT session tokens and password policy."""

import base64
import hashlib
import hmac
import json
import time
import math
import binascii

from datetime import datetime, timedelta, timezone

from pwdlib import PasswordHash
from app.core.config import reveal, settings


_password_hash = PasswordHash.recommended()


def _signing_key() -> bytes:
    return (reveal(settings.jwt_secret_key) or "").encode()


def hash_password(password: str) -> str:
    """Hash a password (or other secret) with Argon2."""
    return _password_hash.hash(password)


def verify_secret(secret: str, secret_hash: str) -> bool:
    """Return whether ``secret`` matches ``secret_hash``; any verification error counts as a mismatch."""
    try:
        return _password_hash.verify(secret, secret_hash)
    except Exception:
        return False


def create_access_token(subject: str, *, auth_method: str | None = None) -> tuple[str, datetime]:
    """Create a signed HS256 access token for ``subject`` and return it with its expiry time."""
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.jwt_expire_minutes)
    header = _base64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _base64url(
        json.dumps(
            {
                "sub": subject,
                "iat": time.time(),
                "exp": int(expires_at.timestamp()),
                **({"auth_method": auth_method} if auth_method else {}),
                "iss": settings.jwt_issuer,
                "aud": settings.jwt_audience,
                "typ": "access",
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}"
    signature = hmac.new(_signing_key(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_base64url(signature)}", expires_at


def decode_access_token(token: str) -> dict:
    """Decode and verify an access token's signature, issuer, audience and expiry, and return its claims."""
    try:
        header_part, payload_part, signature_part = token.split(".")
        header = json.loads(_base64url_decode(header_part))
        payload = json.loads(_base64url_decode(payload_part))
        if not isinstance(header, dict) or not isinstance(payload, dict):
            raise ValueError("Invalid token")
        if header.get("alg") != "HS256" or not isinstance(payload.get("sub"), str):
            raise ValueError("Invalid token")
        if payload.get("typ", "access") != "access":
            raise ValueError("Invalid token type")
        if payload.get("iss", settings.jwt_issuer) != settings.jwt_issuer:
            raise ValueError("Invalid token issuer")
        if payload.get("aud", settings.jwt_audience) != settings.jwt_audience:
            raise ValueError("Invalid token audience")
        signing_input = f"{header_part}.{payload_part}"
        expected = hmac.new(_signing_key(), signing_input.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(expected, _base64url_decode(signature_part)):
            raise ValueError("Invalid token signature")
        if (
            isinstance(payload.get("exp"), bool)
            or not isinstance(payload.get("exp"), (int, float))
            or not math.isfinite(payload["exp"])
            or payload["exp"] <= time.time()
        ):
            raise ValueError("Expired token")
        issued_at = payload.get("iat")
        if issued_at is not None and (
            isinstance(issued_at, bool)
            or not isinstance(issued_at, (int, float))
            or not math.isfinite(issued_at)
            or issued_at > time.time() + 60
        ):
            raise ValueError("Invalid token issue time")
        not_before = payload.get("nbf")
        if not_before is not None and (
            isinstance(not_before, bool)
            or not isinstance(not_before, (int, float))
            or not math.isfinite(not_before)
            or not_before > time.time()
        ):
            raise ValueError("Token is not active")
        return payload
    except (KeyError, TypeError, binascii.Error, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Invalid token") from exc


def session_is_current(payload: dict, user) -> bool:
    """Return whether a token was issued after the user's last password change."""
    changed_at = user.password_changed_at
    if changed_at is None:
        return True
    if changed_at.tzinfo is None:
        changed_at = changed_at.replace(tzinfo=timezone.utc)
    issued_at = payload.get("iat")
    return (
        isinstance(issued_at, (int, float)) and not isinstance(issued_at, bool) and issued_at >= changed_at.timestamp()
    )


def validate_new_password(value: str) -> str:
    """Validate a new password against the length and composition policy and return it unchanged."""
    if not 8 <= len(value) <= 128:
        raise ValueError("Password must contain between 8 and 128 characters.")
    if not any(char.isalpha() for char in value) or not any(
        not char.isalpha() and not char.isspace() for char in value
    ):
        raise ValueError("Password must include a letter and a number or symbol.")
    return value


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _base64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
