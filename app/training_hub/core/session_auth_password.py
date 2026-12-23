from __future__ import annotations

import hashlib
import re
import secrets



def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iterations = 210_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def _normalize_username(value: str) -> str:
    normalized = (value or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{3,32}", normalized):
        return ""
    return normalized


def _normalize_email(value: str) -> str:
    normalized = (value or "").strip().lower()
    if len(normalized) > 254 or "@" not in normalized:
        return ""
    local, _, domain = normalized.partition("@")
    if not local or not domain or "." not in domain:
        return ""
    return normalized
