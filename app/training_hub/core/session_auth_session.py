from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from ..infra import db as sqlite3
from ..config.settings import ADMIN_SESSION_TTL_MINUTES, SESSION_COOKIE_NAME, TrainingHubSettings
from .common import _authorization_bearer_token
from .session_auth_revoke import _session_token_hash


def _current_user_from_request(request: Request, settings: TrainingHubSettings) -> dict[str, Any] | None:
    session_token = str(request.cookies.get(SESSION_COOKIE_NAME, "")).strip()
    if not session_token:
        session_token = _authorization_bearer_token(str(request.headers.get("authorization", "")))
    if not session_token:
        return None

    resolved = _resolve_user_from_session(settings, session_token)
    if resolved is None:
        return None

    request.state.session_id = int(resolved["session_id"])
    request.state.csrf_token = _session_csrf_token(session_token, settings.secret_key)
    return resolved["user"]


def _session_csrf_token(session_token: str, secret_key: str) -> str:
    """Derive the form token from the session.

    It must not depend on a cookie of its own: a visit from a link on another site arrives without the
    SameSite=Strict cookies, gets new ones, and forms that are still open in another tab would stop working.
    """
    return hmac.new(secret_key.encode("utf-8"), f"csrf:{session_token}".encode("utf-8"), hashlib.sha256).hexdigest()


def _create_session(database_path: Path, user_id: int, ttl_minutes: int, secret_key: str) -> str:
    session_token = secrets.token_urlsafe(48)
    token_sha = _session_token_hash(session_token, secret_key)
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=ttl_minutes)

    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            INSERT INTO sessions (created_at, user_id, token_sha256, expires_at) VALUES (?, ?, ?, ?)
            """,
            (
                now.isoformat().replace("+00:00", "Z"),
                user_id,
                token_sha,
                expires_at.isoformat().replace("+00:00", "Z"),
            ),
        )
        connection.commit()
    return session_token


def _resolve_user_from_session(settings: TrainingHubSettings, session_token: str) -> dict[str, Any] | None:
    now = datetime.now(timezone.utc)
    # Also ends longer sessions from before the limit.
    oldest_admin_session = now - timedelta(minutes=ADMIN_SESSION_TTL_MINUTES)
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT
                s.id AS session_id,
                u.id AS user_id,
                u.username,
                u.is_admin
            FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_sha256 = ?
              AND s.revoked_at IS NULL
              AND s.expires_at > ?
              AND (u.is_admin = 0 OR s.created_at > ?)
            """,
            (
                _session_token_hash(session_token, settings.secret_key),
                now.isoformat().replace("+00:00", "Z"),
                oldest_admin_session.isoformat().replace("+00:00", "Z"),
            ),
        ).fetchone()
    if row is None:
        return None

    return {
        "session_id": int(row["session_id"]),
        "user": {
            "id": int(row["user_id"]),
            "username": str(row["username"]),
            "is_admin": int(row["is_admin"]),
        },
    }


def _refresh_user(database_path: Path, user_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT id, username, is_admin FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def _set_session_cookie(response: RedirectResponse, settings: TrainingHubSettings, user: dict[str, Any]) -> None:
    ttl_minutes = settings.session_ttl_minutes
    if int(user["is_admin"]) == 1:
        ttl_minutes = min(ttl_minutes, ADMIN_SESSION_TTL_MINUTES)
    token = _create_session(
        settings.database_path,
        user_id=int(user["id"]),
        ttl_minutes=ttl_minutes,
        secret_key=settings.secret_key,
    )
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        samesite="strict",
        secure=settings.enforce_https,
        max_age=ttl_minutes * 60,
        path="/",
    )


def _new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def _validate_csrf_token(request: Request, submitted_token: str) -> None:
    expected_token = str(getattr(request.state, "csrf_token", "") or "").encode("utf-8")
    submitted = (submitted_token or "").strip().encode("utf-8")
    if not expected_token or not hmac.compare_digest(submitted, expected_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token.")

