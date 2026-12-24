"""Short-lived tokens for account actions that somebody has to confirm with the sign-in provider first."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .common import _now_utc_iso

_INVALID_FLOW = {"ok": False, "error": "Authentication flow is invalid or expired.", "status_code": 400}


def _token_hash(token: str, secret_key: str) -> str:
    return hmac.new(secret_key.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def _json_object(payload: str) -> dict[str, Any]:
    try:
        loaded = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _create_auth_flow(
    settings: TrainingHubSettings, *, user_id: int, flow_type: str, payload: dict[str, Any], ttl_minutes: int
) -> dict[str, Any]:
    token = secrets.token_urlsafe(40)
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat().replace("+00:00", "Z")
    with sqlite3.connect(settings.database_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO auth_flow_tokens (created_at, user_id, flow_type, token_sha256, payload_json, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _now_utc_iso(),
                int(user_id),
                flow_type,
                _token_hash(token, settings.secret_key),
                json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
                expires_at,
            ),
        )
        connection.commit()
    return {"id": int(cursor.lastrowid), "token": token, "expires_at": expires_at, "payload": dict(payload)}


def _load_auth_flow(settings: TrainingHubSettings, *, token: str, flow_type: str) -> dict[str, Any]:
    normalized_token = (token or "").strip()
    if not normalized_token:
        return {"ok": False, "error": "Missing authentication flow.", "status_code": 400}
    flow = _read_flow(settings, "token_sha256 = ?", _token_hash(normalized_token, settings.secret_key))
    if flow is None or flow["flow_type"] != flow_type:
        return dict(_INVALID_FLOW)
    return {"ok": True, **flow}


def _load_auth_flow_by_id(settings: TrainingHubSettings, flow_id: int) -> dict[str, Any] | None:
    return _read_flow(settings, "id = ?", int(flow_id))


def _read_flow(settings: TrainingHubSettings, condition: str, value: str | int) -> dict[str, Any] | None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            f"SELECT id, user_id, flow_type, payload_json, expires_at, consumed_at FROM auth_flow_tokens WHERE {condition}",
            (value,),
        ).fetchone()
    if row is None or row["consumed_at"] is not None or str(row["expires_at"]) <= _now_utc_iso():
        return None
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "flow_type": str(row["flow_type"]),
        "payload": _json_object(str(row["payload_json"])),
        "expires_at": str(row["expires_at"]),
    }


def _consume_auth_flow_by_id(settings: TrainingHubSettings, flow_id: int) -> bool:
    """Use up a flow. Returns ``False`` if somebody else, for example a parallel request, already did."""
    with sqlite3.connect(settings.database_path) as connection:
        cursor = connection.execute(
            "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (_now_utc_iso(), int(flow_id)),
        )
        connection.commit()
        return int(cursor.rowcount or 0) == 1
