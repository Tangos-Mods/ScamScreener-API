from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    PublicKeyCredentialHint,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .common import _normalize_user_agent_for_binding, _now_utc_iso

logger = logging.getLogger(__name__)

WEBAUTHN_FLOW_TTL_MINUTES = 15
# Pinned instead of the library default: webauthn 3 prefers ES384, which webauthn 2.7 cannot verify.
# A passkey created with it would stop working if the server went back to an older release.
PASSKEY_ALGORITHMS = (
    COSEAlgorithmIdentifier.ECDSA_SHA_256,
    COSEAlgorithmIdentifier.EDDSA,
    COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
)


def _mfa_hash(value: str, secret_key: str = "") -> str:
    payload = (value or "").encode("utf-8")
    secret = (secret_key or "").encode("utf-8")
    if secret:
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return hashlib.sha256(payload).hexdigest()


def _candidate_hashes(value: str, secret_key: str) -> list[str]:
    preferred = _mfa_hash(value, secret_key)
    legacy = _mfa_hash(value)
    if preferred == legacy:
        return [preferred]
    return [preferred, legacy]


def _urlsafe_b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _urlsafe_b64decode(value: str) -> bytes:
    normalized = (value or "").strip()
    padding = "=" * (-len(normalized) % 4)
    return base64.urlsafe_b64decode((normalized + padding).encode("ascii"))


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _json_loads(payload: str) -> dict[str, Any]:
    try:
        loaded = json.loads(payload or "{}")
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _normalize_webauthn_origin(origin: str) -> str:
    return (origin or "").strip().rstrip("/")


def _resolve_webauthn_rp_id(settings: TrainingHubSettings, requested_rp_id: str = "") -> str:
    candidate = (requested_rp_id or "").strip().lower()
    if candidate:
        return candidate
    return str(settings.webauthn_rp_id or "").strip().lower()


def _resolve_webauthn_origins(
    settings: TrainingHubSettings,
    requested_origin: str = "",
) -> list[str]:
    normalized_requested = _normalize_webauthn_origin(requested_origin)
    if normalized_requested:
        return [normalized_requested]
    return [_normalize_webauthn_origin(origin) for origin in settings.webauthn_origins if _normalize_webauthn_origin(origin)]


def _webauthn_flow_rp_id(settings: TrainingHubSettings, payload: dict[str, Any]) -> str:
    return _resolve_webauthn_rp_id(settings, str((payload or {}).get("rp_id", "")))


def _webauthn_flow_origins(settings: TrainingHubSettings, payload: dict[str, Any]) -> list[str]:
    flow_payload = payload or {}
    expected_origins = flow_payload.get("expected_origins")
    if isinstance(expected_origins, list):
        normalized = [_normalize_webauthn_origin(str(origin)) for origin in expected_origins]
        filtered = [origin for origin in normalized if origin]
        if filtered:
            return filtered
    legacy_origin = _normalize_webauthn_origin(str(flow_payload.get("expected_origin", "")))
    if legacy_origin:
        return [legacy_origin]
    return _resolve_webauthn_origins(settings)


def _challenge_expiry(ttl_minutes: int) -> str:
    now = datetime.now(timezone.utc)
    return (now + timedelta(minutes=max(1, int(ttl_minutes)))).isoformat().replace("+00:00", "Z")


def _create_auth_flow(
    settings: TrainingHubSettings,
    *,
    user_id: int,
    flow_type: str,
    payload: dict[str, Any],
    ttl_minutes: int,
    source_ip: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    token = secrets.token_urlsafe(40)
    token_sha = _mfa_hash(token, settings.secret_key)
    created_at = _now_utc_iso()
    expires_at = _challenge_expiry(ttl_minutes)
    with sqlite3.connect(settings.database_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO auth_flow_tokens (
                created_at,
                user_id,
                flow_type,
                token_sha256,
                payload_json,
                expires_at,
                consumed_at,
                failed_attempts,
                source_ip,
                user_agent
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)
            """,
            (
                created_at,
                int(user_id),
                str(flow_type or "").strip(),
                token_sha,
                _json_dumps(payload),
                expires_at,
                (source_ip or "").strip()[:80],
                (user_agent or "").strip()[:300],
            ),
        )
        connection.commit()
    return {"id": int(cursor.lastrowid), "token": token, "expires_at": expires_at, "payload": dict(payload)}


def _load_auth_flow(
    settings: TrainingHubSettings,
    *,
    token: str,
    flow_type: str | None = None,
    source_ip: str = "",
    user_agent: str = "",
    max_attempts: int | None = None,
) -> dict[str, Any]:
    normalized_token = (token or "").strip()
    if not normalized_token:
        return {"ok": False, "error": "Missing authentication flow.", "status_code": 400}

    token_hashes = _candidate_hashes(normalized_token, settings.secret_key)
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        if len(token_hashes) == 1:
            row = connection.execute(
                """
                SELECT id, user_id, flow_type, payload_json, expires_at, consumed_at, failed_attempts, source_ip, user_agent
                FROM auth_flow_tokens
                WHERE token_sha256 = ?
                """,
                (token_hashes[0],),
            ).fetchone()
        else:
            row = connection.execute(
                """
                SELECT id, user_id, flow_type, payload_json, expires_at, consumed_at, failed_attempts, source_ip, user_agent
                FROM auth_flow_tokens
                WHERE token_sha256 IN (?, ?)
                """,
                (token_hashes[0], token_hashes[1]),
            ).fetchone()
        if row is None or row["consumed_at"] is not None:
            return {"ok": False, "error": "Authentication flow is invalid or expired.", "status_code": 400}
        if flow_type and str(row["flow_type"] or "").strip() != str(flow_type):
            return {"ok": False, "error": "Authentication flow is invalid or expired.", "status_code": 400}
        now_iso = _now_utc_iso()
        if str(row["expires_at"] or "") <= now_iso:
            connection.execute(
                "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                (now_iso, int(row["id"])),
            )
            connection.commit()
            return {"ok": False, "error": "Authentication flow has expired.", "status_code": 400}
        if max_attempts is not None and int(row["failed_attempts"] or 0) >= int(max_attempts):
            connection.execute(
                "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                (now_iso, int(row["id"])),
            )
            connection.commit()
            return {"ok": False, "error": "Authentication flow has expired.", "status_code": 400}

        expected_ip = str(row["source_ip"] or "").strip()
        if expected_ip and source_ip and expected_ip != source_ip:
            connection.execute(
                "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                (now_iso, int(row["id"])),
            )
            connection.commit()
            return {"ok": False, "error": "Authentication flow is invalid for this client.", "status_code": 400}

        expected_ua = _normalize_user_agent_for_binding(str(row["user_agent"] or ""))
        actual_ua = _normalize_user_agent_for_binding(user_agent)
        if expected_ua and actual_ua and expected_ua != actual_ua:
            connection.execute(
                "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
                (now_iso, int(row["id"])),
            )
            connection.commit()
            return {"ok": False, "error": "Authentication flow is invalid for this client.", "status_code": 400}

    return {
        "ok": True,
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "flow_type": str(row["flow_type"]),
        "payload": _json_loads(str(row["payload_json"] or "{}")),
        "expires_at": str(row["expires_at"]),
        "failed_attempts": int(row["failed_attempts"] or 0),
    }


def _consume_auth_flow_by_id(settings: TrainingHubSettings, flow_id: int) -> None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.execute(
            "UPDATE auth_flow_tokens SET consumed_at = ? WHERE id = ? AND consumed_at IS NULL",
            (_now_utc_iso(), int(flow_id)),
        )
        connection.commit()


def _load_auth_flow_by_id(settings: TrainingHubSettings, flow_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT id, user_id, flow_type, payload_json, expires_at, consumed_at, failed_attempts
            FROM auth_flow_tokens
            WHERE id = ?
            """,
            (int(flow_id),),
        ).fetchone()
    if row is None or row["consumed_at"] is not None:
        return None
    return {
        "id": int(row["id"]),
        "user_id": int(row["user_id"]),
        "flow_type": str(row["flow_type"]),
        "payload": _json_loads(str(row["payload_json"] or "{}")),
        "expires_at": str(row["expires_at"]),
        "failed_attempts": int(row["failed_attempts"] or 0),
    }


def _set_user_mfa_enabled(connection, user_id: int, enabled: bool) -> None:
    connection.execute(
        "UPDATE users SET mfa_enabled = ? WHERE id = ?",
        (1 if enabled else 0, int(user_id)),
    )


def _user_factor_counts(connection, user_id: int) -> dict[str, int]:
    totp_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM user_totp_factors WHERE user_id = ? AND verified_at IS NOT NULL",
            (int(user_id),),
        ).fetchone()[0]
    )
    passkey_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM user_passkeys WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()[0]
    )
    backup_code_count = int(
        connection.execute(
            "SELECT COUNT(*) FROM user_backup_codes WHERE user_id = ? AND consumed_at IS NULL",
            (int(user_id),),
        ).fetchone()[0]
    )
    return {
        "totp": totp_count,
        "passkeys": passkey_count,
        "backup_codes": backup_code_count,
        "standard": totp_count + passkey_count,
    }


def _mfa_state(settings: TrainingHubSettings, user_id: int) -> dict[str, Any]:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        user_row = connection.execute(
            "SELECT id, username, email, is_admin, mfa_enabled FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if user_row is None:
            return {
                "user_found": False,
                "mfa_enabled": False,
                "standard_factor_count": 0,
                "totp_factor_count": 0,
                "passkey_count": 0,
                "backup_code_count": 0,
                "admin_setup_required": False,
                "email_bridge_allowed": False,
                "mfa_required_for_login": False,
                "can_disable_mfa": False,
                "is_admin": False,
            }
        counts = _user_factor_counts(connection, int(user_id))

    is_admin = int(user_row["is_admin"]) == 1
    stored_enabled = int(user_row["mfa_enabled"] or 0) == 1
    standard_factor_count = int(counts["standard"])
    admin_setup_required = bool(
        not settings.external_auth_enabled
        and is_admin
        and settings.admin_mfa_required
        and standard_factor_count == 0
    )
    mfa_enabled = bool(stored_enabled or admin_setup_required)
    mfa_required_for_login = bool(
        not settings.external_auth_enabled
        and (
            (stored_enabled and standard_factor_count > 0)
            or admin_setup_required
            or (is_admin and settings.admin_mfa_required and standard_factor_count > 0)
        )
    )
    return {
        "user_found": True,
        "user_id": int(user_row["id"]),
        "username": str(user_row["username"]),
        "email": str(user_row["email"]),
        "is_admin": is_admin,
        "mfa_enabled": mfa_enabled,
        "totp_factor_count": int(counts["totp"]),
        "passkey_count": int(counts["passkeys"]),
        "backup_code_count": int(counts["backup_codes"]),
        "standard_factor_count": standard_factor_count,
        "admin_setup_required": admin_setup_required,
        "email_bridge_allowed": admin_setup_required,
        "mfa_required_for_login": mfa_required_for_login,
        "can_disable_mfa": bool(stored_enabled and not is_admin),
        "stored_mfa_enabled": stored_enabled,
    }


def _user_requires_admin_mfa_setup(settings: TrainingHubSettings, user_id: int) -> bool:
    if settings.external_auth_enabled or not settings.admin_mfa_required:
        return False
    return bool(_mfa_state(settings, int(user_id)).get("admin_setup_required"))


def _user_passkeys(settings: TrainingHubSettings, user_id: int) -> list[dict[str, Any]]:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, created_at, label, credential_id, last_used_at, aaguid, credential_device_type, backed_up
            FROM user_passkeys
            WHERE user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "label": str(row["label"] or ""),
            "credential_id": str(row["credential_id"]),
            "last_used_at": str(row["last_used_at"] or ""),
            "aaguid": str(row["aaguid"] or ""),
            "credential_device_type": str(row["credential_device_type"] or ""),
            "backed_up": int(row["backed_up"] or 0) == 1,
        }
        for row in rows
    ]


def _first_passkey_user_id(settings: TrainingHubSettings) -> int | None:
    with sqlite3.connect(settings.database_path) as connection:
        row = connection.execute(
            "SELECT user_id FROM user_passkeys ORDER BY id ASC LIMIT 1",
        ).fetchone()
    if row is None:
        return None
    return int(row[0])


def _remove_passkey(settings: TrainingHubSettings, user_id: int, passkey_id: int) -> dict[str, Any]:
    state = _mfa_state(settings, int(user_id))
    if int(state.get("standard_factor_count", 0)) <= 1:
        if bool(state.get("is_admin")) and settings.admin_mfa_required:
            return {"ok": False, "error": "Admin accounts must keep at least one MFA method.", "status_code": 409}
        return {"ok": False, "error": "Disable MFA before removing your last MFA method.", "status_code": 409}

    with sqlite3.connect(settings.database_path) as connection:
        cursor = connection.execute(
            "DELETE FROM user_passkeys WHERE id = ? AND user_id = ?",
            (int(passkey_id), int(user_id)),
        )
        connection.commit()
    if int(cursor.rowcount or 0) != 1:
        return {"ok": False, "error": "Passkey not found.", "status_code": 404}
    return {"ok": True}


def _generate_passkey_registration_options(
    settings: TrainingHubSettings,
    *,
    user_id: int,
    label: str,
    rp_id: str = "",
    expected_origin: str = "",
    source_ip: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    state = _mfa_state(settings, int(user_id))
    effective_rp_id = _resolve_webauthn_rp_id(settings, rp_id)
    effective_origins = _resolve_webauthn_origins(settings, expected_origin)
    exclude_credentials = [
        PublicKeyCredentialDescriptor(id=_urlsafe_b64decode(row["credential_id"]))
        for row in _user_passkeys(settings, int(user_id))
    ]
    options = generate_registration_options(
        rp_id=effective_rp_id,
        rp_name=settings.webauthn_rp_name,
        user_name=str(state.get("username") or f"user-{user_id}"),
        user_id=str(user_id).encode("utf-8"),
        user_display_name=str(state.get("email") or state.get("username") or f"user-{user_id}"),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=exclude_credentials,
        supported_pub_key_algs=list(PASSKEY_ALGORITHMS),
        hints=[
            PublicKeyCredentialHint.CLIENT_DEVICE,
            PublicKeyCredentialHint.HYBRID,
            PublicKeyCredentialHint.SECURITY_KEY,
        ],
    )
    payload = {
        "challenge_b64": _urlsafe_b64encode(options.challenge),
        "label": (label or "").strip()[:80] or "Passkey",
        "rp_id": effective_rp_id,
        "expected_origins": effective_origins,
    }
    flow = _create_auth_flow(
        settings,
        user_id=int(user_id),
        flow_type="webauthn-register",
        payload=payload,
        ttl_minutes=WEBAUTHN_FLOW_TTL_MINUTES,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    flow["options_json"] = options_to_json(options)
    return flow


def _verify_passkey_registration(
    settings: TrainingHubSettings,
    *,
    user_id: int,
    flow_token: str,
    credential: dict[str, Any],
    source_ip: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    flow = _load_auth_flow(
        settings,
        token=flow_token,
        flow_type="webauthn-register",
        source_ip=source_ip,
        user_agent=user_agent,
    )
    if not bool(flow.get("ok")):
        return flow
    if int(flow["user_id"]) != int(user_id):
        return {"ok": False, "error": "Passkey registration is invalid or expired.", "status_code": 403}

    try:
        verified = verify_registration_response(
            credential=credential,
            expected_challenge=_urlsafe_b64decode(str(flow["payload"].get("challenge_b64", ""))),
            expected_rp_id=_webauthn_flow_rp_id(settings, flow["payload"]),
            expected_origin=_webauthn_flow_origins(settings, flow["payload"]),
            require_user_verification=False,
            supported_pub_key_algs=list(PASSKEY_ALGORITHMS),
        )
    except WebAuthnException as exception:
        logger.warning(
            "Passkey registration verification rejected for user_id=%s rp_id=%s origins=%s: %s",
            int(user_id),
            _webauthn_flow_rp_id(settings, flow["payload"]),
            _webauthn_flow_origins(settings, flow["payload"]),
            exception,
        )
        return {"ok": False, "error": "Passkey registration could not be verified.", "status_code": 400}
    credential_id = _urlsafe_b64encode(verified.credential_id)
    with sqlite3.connect(settings.database_path) as connection:
        existing = connection.execute(
            "SELECT id FROM user_passkeys WHERE credential_id = ?",
            (credential_id,),
        ).fetchone()
        if existing is not None:
            return {"ok": False, "error": "This passkey is already registered.", "status_code": 409}
        connection.execute(
            """
            INSERT INTO user_passkeys (
                created_at,
                user_id,
                label,
                credential_id,
                public_key,
                sign_count,
                aaguid,
                credential_device_type,
                backed_up,
                last_used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (
                _now_utc_iso(),
                int(user_id),
                str(flow["payload"].get("label", "Passkey")),
                credential_id,
                _urlsafe_b64encode(verified.credential_public_key),
                int(verified.sign_count),
                str(verified.aaguid or ""),
                str(getattr(verified.credential_device_type, "value", verified.credential_device_type)),
                1 if bool(verified.credential_backed_up) else 0,
            ),
        )
        _set_user_mfa_enabled(connection, int(user_id), True)
        connection.commit()
    _consume_auth_flow_by_id(settings, int(flow["id"]))
    return {"ok": True, "label": str(flow["payload"].get("label", "Passkey"))}


def _generate_passkey_auth_options(
    settings: TrainingHubSettings,
    *,
    user_id: int,
    purpose: str,
    discoverable: bool = False,
    rp_id: str = "",
    expected_origin: str = "",
    source_ip: str = "",
    user_agent: str = "",
    login_flow_id: int | None = None,
) -> dict[str, Any]:
    passkeys = _user_passkeys(settings, int(user_id)) if not discoverable else []
    if not discoverable and not passkeys:
        return {"ok": False, "error": "No passkeys are registered for this account.", "status_code": 404}
    effective_rp_id = _resolve_webauthn_rp_id(settings, rp_id)
    effective_origins = _resolve_webauthn_origins(settings, expected_origin)
    allow_credentials = None if discoverable else [
        PublicKeyCredentialDescriptor(id=_urlsafe_b64decode(row["credential_id"]))
        for row in passkeys
    ]
    options = generate_authentication_options(
        rp_id=effective_rp_id,
        allow_credentials=allow_credentials,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    payload: dict[str, Any] = {
        "challenge_b64": _urlsafe_b64encode(options.challenge),
        "purpose": str(purpose),
        "rp_id": effective_rp_id,
        "expected_origins": effective_origins,
        "discoverable": bool(discoverable),
    }
    if login_flow_id is not None:
        payload["login_flow_id"] = int(login_flow_id)
    flow_user_id = int(user_id)
    if discoverable:
        flow_user_id = int(_first_passkey_user_id(settings) or 0)
        if flow_user_id <= 0:
            return {"ok": False, "error": "No passkeys are registered for this service.", "status_code": 404}
    flow = _create_auth_flow(
        settings,
        user_id=flow_user_id,
        flow_type="webauthn-auth",
        payload=payload,
        ttl_minutes=WEBAUTHN_FLOW_TTL_MINUTES,
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return {"ok": True, "flow_token": flow["token"], "options_json": options_to_json(options)}


def _verify_passkey_authentication(
    settings: TrainingHubSettings,
    *,
    flow_token: str,
    credential: dict[str, Any],
    source_ip: str = "",
    user_agent: str = "",
) -> dict[str, Any]:
    flow = _load_auth_flow(
        settings,
        token=flow_token,
        flow_type="webauthn-auth",
        source_ip=source_ip,
        user_agent=user_agent,
    )
    if not bool(flow.get("ok")):
        return flow

    credential_id = str((credential or {}).get("id", "")).strip()
    if not credential_id:
        return {"ok": False, "error": "Passkey response is missing a credential ID.", "status_code": 400}

    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        if bool(flow["payload"].get("discoverable")):
            passkey_row = connection.execute(
                """
                SELECT id, user_id, credential_id, public_key, sign_count
                FROM user_passkeys
                WHERE credential_id = ?
                """,
                (credential_id,),
            ).fetchone()
        else:
            passkey_row = connection.execute(
                """
                SELECT id, user_id, credential_id, public_key, sign_count
                FROM user_passkeys
                WHERE user_id = ? AND credential_id = ?
                """,
                (int(flow["user_id"]), credential_id),
            ).fetchone()
        if passkey_row is None:
            return {"ok": False, "error": "Passkey is not registered for this account.", "status_code": 404}

        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=_urlsafe_b64decode(str(flow["payload"].get("challenge_b64", ""))),
                expected_rp_id=_webauthn_flow_rp_id(settings, flow["payload"]),
                expected_origin=_webauthn_flow_origins(settings, flow["payload"]),
                credential_public_key=_urlsafe_b64decode(str(passkey_row["public_key"])),
                credential_current_sign_count=int(passkey_row["sign_count"] or 0),
                require_user_verification=True,
            )
        except WebAuthnException as exception:
            logger.warning(
                "Passkey authentication verification rejected for user_id=%s rp_id=%s origins=%s: %s",
                int(passkey_row["user_id"]),
                _webauthn_flow_rp_id(settings, flow["payload"]),
                _webauthn_flow_origins(settings, flow["payload"]),
                exception,
            )
            return {"ok": False, "error": "Passkey authentication could not be verified.", "status_code": 400}
        connection.execute(
            "UPDATE user_passkeys SET sign_count = ?, last_used_at = ? WHERE id = ?",
            (int(verified.new_sign_count), _now_utc_iso(), int(passkey_row["id"])),
        )
        connection.commit()

    _consume_auth_flow_by_id(settings, int(flow["id"]))
    return {
        "ok": True,
        "user_id": int(passkey_row["user_id"]),
        "purpose": str(flow["payload"].get("purpose", "")),
        "login_flow_id": int(flow["payload"]["login_flow_id"]) if "login_flow_id" in flow["payload"] else None,
    }
