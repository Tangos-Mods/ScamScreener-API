from __future__ import annotations

import hashlib
import io
import json
import logging
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from ..services.mailer import send_account_data_export_email
from .admin_ops import _create_audit_log
from .common import _is_path_within, _now_utc_iso
from .storage_fs import _temp_dir
from .stored_files import _payload_file_path
from .training_data import _safe_file_name

logger = logging.getLogger(__name__)

EXPORT_SCHEMA_VERSION = 1
_CASE_PAGE_SIZE = 200
_COMPLETION_RETRY_DELAYS_SECONDS = (0.0, 1.0, 5.0)


def _user_data_export_requests(database_path: Path | str, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, created_at, status, completed_at, failed_at, size_bytes, delivery_error
            FROM data_export_requests
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (int(user_id), int(limit)),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "status": str(row["status"]),
            "completed_at": str(row["completed_at"] or ""),
            "failed_at": str(row["failed_at"] or ""),
            "size_bytes": int(row["size_bytes"] or 0),
            "delivery_error": str(row["delivery_error"] or ""),
        }
        for row in rows
    ]


def _queue_user_data_export_request(
    settings: TrainingHubSettings,
    user_id: int,
    source_ip: str,
    user_agent: str,
) -> dict[str, Any]:
    if not _email_delivery_available(settings):
        return {
            "ok": False,
            "error": "Account data export emails are unavailable until SMTP is configured.",
            "status_code": 503,
        }

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat().replace("+00:00", "Z")
    cooldown_cutoff = now - timedelta(minutes=int(settings.data_export_cooldown_minutes))

    def _queue(connection) -> dict[str, Any]:
        # The lock on the account makes simultaneous requests wait for each other.
        user_row = connection.execute(
            "SELECT id, email FROM users WHERE id = ? FOR UPDATE",
            (int(user_id),),
        ).fetchone()
        if user_row is None:
            return {"ok": False, "error": "Account not found.", "status_code": 404}

        pending_row = connection.execute(
            """
            SELECT id
            FROM data_export_requests
            WHERE user_id = ? AND status IN ('pending', 'processing')
            LIMIT 1
            """,
            (int(user_id),),
        ).fetchone()
        if pending_row is not None:
            return {
                "ok": False,
                "error": "A data export request for your account is already pending.",
                "status_code": 409,
            }

        latest_row = connection.execute(
            """
            SELECT created_at
            FROM data_export_requests
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (int(user_id),),
        ).fetchone()
        if latest_row is not None and _parse_utc_iso(str(latest_row["created_at"])) >= cooldown_cutoff:
            return {
                "ok": False,
                "error": (
                    "Please wait before requesting another account data export email. "
                    f"Cooldown: {int(settings.data_export_cooldown_minutes)} minutes."
                ),
                "status_code": 429,
            }

        cursor = connection.execute(
            """
            INSERT INTO data_export_requests (
                created_at,
                user_id,
                requested_email,
                status,
                requested_from_ip,
                request_user_agent,
                completed_at,
                failed_at,
                delivery_error,
                archive_sha256,
                size_bytes
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, '', '', 0)
            """,
            (
                now_iso,
                int(user_id),
                str(user_row["email"]),
                "pending",
                (source_ip or "").strip()[:80],
                (user_agent or "").strip()[:300],
            ),
        )
        return {
            "ok": True,
            "request_id": int(cursor.lastrowid),
            "created_at": now_iso,
            "recipient_email": str(user_row["email"]),
        }

    return sqlite3.run_in_transaction(settings.database_path, _queue)


def _process_next_data_export_request(settings: TrainingHubSettings) -> bool:
    claimed = _claim_next_data_export_request(settings.database_path)
    if claimed is None:
        return False

    request_id = int(claimed["id"])
    actor_user_id = int(claimed["user_id"])
    source_ip = str(claimed["requested_from_ip"] or "")
    user_agent = str(claimed["request_user_agent"] or "")

    try:
        if not _email_delivery_available(settings):
            raise _DataExportFailure("Email delivery is not configured.")

        export_payload = _build_user_data_export_archive(
            settings,
            actor_user_id,
            request_id=request_id,
            requested_at=str(claimed["created_at"]),
            requested_email=str(claimed["requested_email"]),
        )
        send_account_data_export_email(
            settings,
            recipient_email=str(claimed["requested_email"]),
            requested_at=str(claimed["created_at"]),
            archive_name=str(export_payload["archive_name"]),
            archive_bytes=bytes(export_payload["archive_bytes"]),
            size_bytes=int(export_payload["size_bytes"]),
        )
    except _DataExportFailure as exception:
        _mark_data_export_request_failed(
            settings.database_path,
            request_id,
            actor_user_id,
            source_ip,
            user_agent,
            str(exception),
        )
        return True
    except Exception:
        logger.exception("Account data export delivery failed for request_id=%s.", request_id)
        _mark_data_export_request_failed(
            settings.database_path,
            request_id,
            actor_user_id,
            source_ip,
            user_agent,
            "Email delivery failed.",
        )
        return True

    _mark_data_export_request_sent(
        settings.database_path,
        request_id,
        archive_sha256=str(export_payload["archive_sha256"]),
        size_bytes=int(export_payload["size_bytes"]),
    )
    _create_audit_log(
        settings.database_path,
        actor_user_id=actor_user_id,
        action="account.data_export.sent",
        target_type="data_export_request",
        target_id=request_id,
        details=f"Sent account data export request #{request_id}.",
        source_ip=source_ip,
        user_agent=user_agent,
    )
    return True


def _mark_data_export_request_sent(
    database_path: Path | str, request_id: int, *, archive_sha256: str, size_bytes: int
) -> None:
    """Close a request whose email is out. A short database outage must not leave it open."""

    def _mark(connection) -> None:
        connection.execute(
            """
            UPDATE data_export_requests
            SET status = 'sent', completed_at = ?, failed_at = NULL, delivery_error = '', archive_sha256 = ?, size_bytes = ?
            WHERE id = ?
            """,
            (_now_utc_iso(), archive_sha256, size_bytes, int(request_id)),
        )

    for attempt, delay in enumerate(_COMPLETION_RETRY_DELAYS_SECONDS, start=1):
        time.sleep(delay)
        try:
            sqlite3.run_in_transaction(database_path, _mark)
            return
        except Exception:
            if attempt == len(_COMPLETION_RETRY_DELAYS_SECONDS):
                raise
            logger.warning("Account data export request_id=%s could not be closed yet, trying again.", request_id)


def _fail_interrupted_data_export_requests(database_path: Path | str) -> int:
    """Close requests that nobody works on any more. Only call it while the worker is idle.

    They are not repeated automatically. The user can ask for the export again.
    """
    def _fail(connection) -> int:
        cursor = connection.execute(
            """
            UPDATE data_export_requests
            SET status = 'failed', failed_at = ?, delivery_error = ?
            WHERE status = 'processing'
            """,
            (_now_utc_iso(), "Interrupted before it was finished. Please request the export again."),
        )
        return int(cursor.rowcount or 0)

    return sqlite3.run_in_transaction(database_path, _fail)


def _claim_next_data_export_request(database_path: Path | str) -> dict[str, Any] | None:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT id, user_id, created_at, requested_email, requested_from_ip, request_user_agent
            FROM data_export_requests
            WHERE status = 'pending'
            ORDER BY created_at ASC, id ASC
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None

        cursor = connection.execute(
            "UPDATE data_export_requests SET status = 'processing' WHERE id = ? AND status = 'pending'",
            (int(row["id"]),),
        )
        connection.commit()
        if int(cursor.rowcount or 0) != 1:
            return None
    return dict(row)


def _mark_data_export_request_failed(
    database_path: Path | str,
    request_id: int,
    actor_user_id: int,
    source_ip: str,
    user_agent: str,
    reason: str,
) -> None:
    safe_reason = (reason or "Account data export failed.").strip()[:300]
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            UPDATE data_export_requests
            SET status = 'failed', failed_at = ?, completed_at = NULL, delivery_error = ?, archive_sha256 = '', size_bytes = 0
            WHERE id = ?
            """,
            (_now_utc_iso(), safe_reason, int(request_id)),
        )
        connection.commit()

    user_exists = False
    with sqlite3.connect(database_path) as connection:
        row = connection.execute("SELECT id FROM users WHERE id = ?", (int(actor_user_id),)).fetchone()
        user_exists = row is not None
    if user_exists:
        _create_audit_log(
            database_path,
            actor_user_id=actor_user_id,
            action="account.data_export.failed",
            target_type="data_export_request",
            target_id=int(request_id),
            details=f"Account data export request #{request_id} failed.",
            source_ip=source_ip,
            user_agent=user_agent,
        )


def _build_user_data_export_archive(
    settings: TrainingHubSettings,
    user_id: int,
    *,
    request_id: int,
    requested_at: str,
    requested_email: str,
) -> dict[str, Any]:
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        user_row = connection.execute(
            """
            SELECT id, created_at, username, email, is_admin, mfa_enabled, last_login_at
            FROM users
            WHERE id = ?
            """,
            (int(user_id),),
        ).fetchone()
        if user_row is None:
            raise _DataExportFailure("Account not found.")

        upload_rows = connection.execute(
            """
            SELECT
                up.id,
                up.created_at,
                up.original_file_name,
                up.stored_path,
                up.payload_sha256,
                up.case_count,
                up.size_bytes,
                up.status,
                up.duplicate_of_upload_id,
                up.source_ip,
                ci.normalized_client_id
            FROM uploads up
            LEFT JOIN client_identities ci ON ci.id = up.client_identity_id
            WHERE
                up.user_id = ?
                OR up.client_identity_id IN (
                    SELECT id FROM client_identities WHERE linked_user_id = ?
                )
            ORDER BY up.created_at ASC, up.id ASC
            """,
            (int(user_id), int(user_id)),
        ).fetchall()
        quarantine_rows = connection.execute(
            """
            SELECT q.upload_id, q.payload_sha256
            FROM upload_quarantine_files q
            JOIN uploads up ON up.id = q.upload_id
            WHERE
                up.user_id = ?
                OR up.client_identity_id IN (
                    SELECT id FROM client_identities WHERE linked_user_id = ?
                )
            ORDER BY q.upload_id ASC, q.created_at ASC
            """,
            (int(user_id), int(user_id)),
        ).fetchall()
        identity_rows = connection.execute(
            """
            SELECT created_at, updated_at, provider, issuer, subject, email, username, last_login_at
            FROM external_identities
            WHERE user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
        client_identity_rows = connection.execute(
            """
            SELECT id, created_at, normalized_client_id, linked_at, last_seen_at
            FROM client_identities
            WHERE linked_user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()

        sessions = connection.execute(
            """
            SELECT id, created_at, expires_at, revoked_at, remote_addr, user_agent, revoke_reason
            FROM sessions
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        reset_rows = connection.execute(
            """
            SELECT created_at, expires_at, consumed_at, source_ip, user_agent
            FROM password_reset_tokens
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (int(user_id),),
        ).fetchall()
        mfa_rows = connection.execute(
            """
            SELECT created_at, expires_at, consumed_at, failed_attempts, source_ip, user_agent
            FROM admin_mfa_challenges
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (int(user_id),),
        ).fetchall()
        auth_flow_rows = connection.execute(
            """
            SELECT created_at, flow_type, expires_at, consumed_at, failed_attempts, source_ip, user_agent
            FROM auth_flow_tokens
            WHERE user_id = ?
            ORDER BY created_at DESC
            """,
            (int(user_id),),
        ).fetchall()
        totp_factor_rows = connection.execute(
            """
            SELECT created_at, label, verified_at, last_used_at
            FROM user_totp_factors
            WHERE user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
        passkey_rows = connection.execute(
            """
            SELECT created_at, label, last_used_at, aaguid, credential_device_type, backed_up
            FROM user_passkeys
            WHERE user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
        backup_code_rows = connection.execute(
            """
            SELECT created_at, consumed_at
            FROM user_backup_codes
            WHERE user_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (int(user_id),),
        ).fetchall()
        run_rows = connection.execute(
            """
            SELECT id, created_at, upload_count, case_count, status
            FROM training_runs
            WHERE started_by_user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        export_rows = connection.execute(
            """
            SELECT id, created_at, requested_email, status, completed_at, failed_at, size_bytes
            FROM data_export_requests
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        audit_actor_rows = connection.execute(
            """
            SELECT created_at, action, target_type, target_id, source_ip, user_agent
            FROM audit_logs
            WHERE actor_user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        audit_target_rows = connection.execute(
            """
            SELECT created_at, action, target_type, target_id, source_ip, user_agent
            FROM audit_logs
            WHERE target_type = 'user' AND target_id = ? AND actor_user_id != ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id), int(user_id)),
        ).fetchall()

    warnings: list[str] = []
    payload = {
        "exportVersion": EXPORT_SCHEMA_VERSION,
        "generatedAt": _now_utc_iso(),
        "request": {
            "id": int(request_id),
            "requestedAt": str(requested_at),
            "requestedEmail": str(requested_email),
        },
        "account": {
            "id": int(user_row["id"]),
            "createdAt": str(user_row["created_at"]),
            "username": str(user_row["username"]),
            "email": str(user_row["email"]),
            "isAdmin": int(user_row["is_admin"]) == 1,
            "mfaEnabled": int(user_row["mfa_enabled"]) == 1,
            "lastLoginAt": str(user_row["last_login_at"] or ""),
        },
        "mfa": {
            "legacyEmailBridgeChallenges": [
                {
                    "createdAt": str(row["created_at"]),
                    "expiresAt": str(row["expires_at"]),
                    "consumedAt": str(row["consumed_at"] or ""),
                    "failedAttempts": int(row["failed_attempts"] or 0),
                    "sourceIp": str(row["source_ip"] or ""),
                    "userAgent": str(row["user_agent"] or ""),
                }
                for row in mfa_rows
            ],
            "authFlows": [
                {
                    "createdAt": str(row["created_at"]),
                    "flowType": str(row["flow_type"] or ""),
                    "expiresAt": str(row["expires_at"]),
                    "consumedAt": str(row["consumed_at"] or ""),
                    "failedAttempts": int(row["failed_attempts"] or 0),
                    "sourceIp": str(row["source_ip"] or ""),
                    "userAgent": str(row["user_agent"] or ""),
                }
                for row in auth_flow_rows
            ],
            "totpFactors": [
                {
                    "createdAt": str(row["created_at"]),
                    "label": str(row["label"] or ""),
                    "verifiedAt": str(row["verified_at"] or ""),
                    "lastUsedAt": str(row["last_used_at"] or ""),
                    "secretRedacted": True,
                }
                for row in totp_factor_rows
            ],
            "passkeys": [
                {
                    "createdAt": str(row["created_at"]),
                    "label": str(row["label"] or ""),
                    "lastUsedAt": str(row["last_used_at"] or ""),
                    "aaguid": str(row["aaguid"] or ""),
                    "credentialDeviceType": str(row["credential_device_type"] or ""),
                    "backedUp": int(row["backed_up"] or 0) == 1,
                    "credentialRedacted": True,
                }
                for row in passkey_rows
            ],
            "backupCodes": {
                "total": len(backup_code_rows),
                "unused": len([row for row in backup_code_rows if not row["consumed_at"]]),
                "entries": [
                    {
                        "createdAt": str(row["created_at"]),
                        "consumedAt": str(row["consumed_at"] or ""),
                        "codeRedacted": True,
                    }
                    for row in backup_code_rows
                ],
            },
        },
        "externalIdentities": [
            {
                "createdAt": str(row["created_at"]),
                "updatedAt": str(row["updated_at"]),
                "provider": str(row["provider"]),
                "issuer": str(row["issuer"]),
                "subject": str(row["subject"]),
                "email": str(row["email"] or ""),
                "username": str(row["username"] or ""),
                "lastLoginAt": str(row["last_login_at"] or ""),
            }
            for row in identity_rows
        ],
        "sessions": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "expiresAt": str(row["expires_at"]),
                "revokedAt": str(row["revoked_at"] or ""),
                "remoteAddress": str(row["remote_addr"] or ""),
                "userAgent": str(row["user_agent"] or ""),
                "revokeReason": str(row["revoke_reason"] or ""),
            }
            for row in sessions
        ],
        "passwordResetRequests": [
            {
                "createdAt": str(row["created_at"]),
                "expiresAt": str(row["expires_at"]),
                "consumedAt": str(row["consumed_at"] or ""),
                "sourceIp": str(row["source_ip"] or ""),
                "userAgent": str(row["user_agent"] or ""),
            }
            for row in reset_rows
        ],
        "uploads": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "originalFileName": str(row["original_file_name"]),
                "payloadSha256": str(row["payload_sha256"]),
                "caseCount": int(row["case_count"]),
                "sizeBytes": int(row["size_bytes"]),
                "status": str(row["status"]),
                "duplicateOfUploadId": int(row["duplicate_of_upload_id"]) if row["duplicate_of_upload_id"] is not None else None,
                "sourceIp": str(row["source_ip"] or ""),
                "linkedClientId": str(row["normalized_client_id"] or ""),
                "serverPathRedacted": True,
            }
            for row in upload_rows
        ],
        "linkedClientIdentities": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "clientId": str(row["normalized_client_id"]),
                "linkedAt": str(row["linked_at"] or ""),
                "lastSeenAt": str(row["last_seen_at"] or ""),
            }
            for row in client_identity_rows
        ],
        "trainingRuns": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "uploadCount": int(row["upload_count"]),
                "caseCount": int(row["case_count"]),
                "status": str(row["status"]),
                "bundleContentsRedacted": True,
            }
            for row in run_rows
        ],
        "auditLogsAsActor": [
            {
                "createdAt": str(row["created_at"]),
                "action": str(row["action"]),
                "targetType": str(row["target_type"] or ""),
                "targetId": int(row["target_id"]) if row["target_id"] is not None else None,
                "sourceIp": str(row["source_ip"] or ""),
                "userAgent": str(row["user_agent"] or ""),
                "detailsRedacted": True,
            }
            for row in audit_actor_rows
        ],
        "auditLogsTargetingAccount": [
            {
                "createdAt": str(row["created_at"]),
                "action": str(row["action"]),
                "targetType": str(row["target_type"] or ""),
                "targetId": int(row["target_id"]) if row["target_id"] is not None else None,
                "sourceIp": str(row["source_ip"] or ""),
                "userAgent": str(row["user_agent"] or ""),
                "detailsRedacted": True,
            }
            for row in audit_target_rows
        ],
        "dataExportRequests": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "requestedEmail": str(row["requested_email"]),
                "status": str(row["status"]),
                "completedAt": str(row["completed_at"] or ""),
                "failedAt": str(row["failed_at"] or ""),
                "sizeBytes": int(row["size_bytes"] or 0),
            }
            for row in export_rows
        ],
        "redactions": [
            "Password hashes, session token hashes, reset token hashes, passkey public keys, TOTP secrets, and MFA code hashes are omitted for security.",
            "Internal absolute storage paths, audit-log detail text, training bundle contents, and bundle execution logs are not included.",
        ],
        "warnings": warnings,
        "counts": {
            "uploads": len(upload_rows),
            "linkedClientIdentities": len(client_identity_rows),
            "externalIdentities": len(identity_rows),
            "sessions": len(sessions),
            "authFlows": len(auth_flow_rows),
            "totpFactors": len(totp_factor_rows),
            "passkeys": len(passkey_rows),
            "backupCodes": len(backup_code_rows),
            "auditLogsAsActor": len(audit_actor_rows),
            "auditLogsTargetingAccount": len(audit_target_rows),
        },
    }

    upload_files: list[tuple[Path, str]] = []
    quarantined_paths: dict[int, list[Path]] = {}
    for row in quarantine_rows:
        quarantined_paths.setdefault(int(row["upload_id"]), []).append(
            _payload_file_path(settings.quarantine_dir, str(row["payload_sha256"]))
        )
    for row in upload_rows:
        upload_id = int(row["id"])
        file_name = _safe_file_name(str(row["original_file_name"]))
        stored_path = Path(str(row["stored_path"] or ""))
        entries = [(stored_path, f"uploads/upload-{upload_id}-{file_name}")]
        entries += [
            (path, f"quarantine/upload-{upload_id}-part-{number}-{file_name}")
            for number, path in enumerate(quarantined_paths.get(upload_id, []), start=1)
            if path != stored_path
        ]
        for path, entry_name in entries:
            if not any(_is_path_within(folder, path) for folder in (settings.uploads_dir, settings.quarantine_dir)):
                warnings.append(f"Upload #{upload_id} raw file path was outside allowed storage and was skipped.")
            elif not path.is_file():
                warnings.append(f"Upload #{upload_id} raw file is missing from disk.")
            else:
                upload_files.append((path, entry_name))

    linked_clients = "SELECT id FROM client_identities WHERE linked_user_id = ?"
    case_lists = {
        "trainingCasesCreatedByAccount": f"created_by_user_id = ? OR created_by_client_identity_id IN ({linked_clients})",
        "trainingCasesCurrentlySourcedFromAccountUploads": (
            f"source_upload_id IN (SELECT id FROM uploads WHERE user_id = ? OR client_identity_id IN ({linked_clients}))"
        ),
    }
    size_limit = int(settings.data_export_max_archive_bytes)
    archive_name = f"account-data-export-{int(user_row['id'])}-{_archive_timestamp()}.zip"
    with tempfile.TemporaryDirectory(dir=_temp_dir(settings)) as temp_dir_name:
        archive_path = Path(temp_dir_name) / archive_name
        with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:

            def _check_size() -> None:
                # Stop as soon as the archive is too large to send.
                if archive_path.stat().st_size > size_limit:
                    raise _DataExportFailure("Account data export exceeds the configured email attachment limit.")

            with archive.open("account-data-export.json", mode="w", force_zip64=True) as entry:
                with io.TextIOWrapper(entry, encoding="utf-8", newline="") as stream:
                    _write_export_document(
                        stream.write,
                        payload,
                        {
                            name: _case_pages(settings.database_path, condition, (int(user_id), int(user_id)))
                            for name, condition in case_lists.items()
                        },
                        _check_size,
                    )
            for path, entry_name in upload_files:
                archive.write(path, arcname=entry_name)
                _check_size()
        _check_size()
        archive_bytes = archive_path.read_bytes()

    return {
        "archive_name": archive_name,
        "archive_bytes": archive_bytes,
        "archive_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "size_bytes": len(archive_bytes),
    }


def _case_pages(database_path: Path | str, condition: str, params: tuple[int, ...]) -> Iterator[list[dict[str, Any]]]:
    """Read cases in pages, newest first."""
    with sqlite3.connect(database_path) as connection:
        # Only the IDs: a page query with this condition would find and sort all cases of the user every time.
        case_ids = [
            int(row[0])
            for row in connection.execute(f"SELECT id FROM training_cases WHERE {condition} ORDER BY id DESC", params).fetchall()
        ]
    for start in range(0, len(case_ids), _CASE_PAGE_SIZE):
        page_ids = case_ids[start : start + _CASE_PAGE_SIZE]
        with sqlite3.connect(database_path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"""
                SELECT id, case_id, created_at, updated_at, status, label, outcome, tag_ids_json, payload_json, source_upload_id
                FROM training_cases
                WHERE id IN ({", ".join("?" for _ in page_ids)})
                ORDER BY id DESC
                """,
                tuple(page_ids),
            ).fetchall()
        yield [_serialize_case_row(row) for row in rows]


def _write_export_document(
    write: Callable[[str], Any],
    payload: dict[str, Any],
    case_lists: dict[str, Iterator[list[dict[str, Any]]]],
    after_page: Callable[[], None],
) -> None:
    """Write one JSON object: the case lists first, then ``payload``, whose counts include the cases."""
    totals = {}
    write("{")
    for name, pages in case_lists.items():
        totals[name] = 0
        write(f"\n  {json.dumps(name)}: [")
        for page in pages:
            for case in page:
                write(",\n    " if totals[name] else "\n    ")
                write(json.dumps(case, ensure_ascii=True))
                totals[name] += 1
            after_page()
        write("\n  ],")
    payload = {
        **payload,
        "counts": {
            **payload["counts"],
            "createdCases": totals["trainingCasesCreatedByAccount"],
            "sourcedCases": totals["trainingCasesCurrentlySourcedFromAccountUploads"],
        },
    }
    write(json.dumps(payload, ensure_ascii=True, indent=2)[1:])


def _serialize_case_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "caseId": str(row["case_id"]),
        "createdAt": str(row["created_at"]),
        "updatedAt": str(row["updated_at"]),
        "status": str(row["status"]),
        "label": str(row["label"] or ""),
        "outcome": str(row["outcome"] or ""),
        "tagIds": _json_load_list(str(row["tag_ids_json"] or "[]")),
        "payload": _json_load_object(str(row["payload_json"] or "{}")),
        "sourceUploadId": int(row["source_upload_id"]) if row["source_upload_id"] is not None else None,
    }


def _email_delivery_available(settings: TrainingHubSettings) -> bool:
    return bool(settings.smtp_host.strip() and settings.smtp_from_email.strip())


def _parse_utc_iso(value: str) -> datetime:
    normalized = (value or "").strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _json_load_list(value: str) -> list[Any]:
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return []
    return decoded if isinstance(decoded, list) else []


def _json_load_object(value: str) -> dict[str, Any]:
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _archive_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class _DataExportFailure(RuntimeError):
    pass
