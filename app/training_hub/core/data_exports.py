"""What the hub stores about an account, as one ZIP file."""

from __future__ import annotations

import io
import json
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .common import _format_file_size, _is_path_within, _now_utc_iso
from .storage_fs import _temp_dir
from .stored_files import _payload_file_path
from .training_data import _safe_file_name

EXPORT_SCHEMA_VERSION = 2
_CASE_PAGE_SIZE = 200


class DataExportError(RuntimeError):
    """The archive cannot be built. The message is meant for the account owner."""


def _build_user_data_export_archive(settings: TrainingHubSettings, user_id: int) -> tuple[str, bytes]:
    """Return the name and the content of the archive."""
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        user_row = connection.execute(
            """
            SELECT id, created_at, username, is_admin
            FROM users
            WHERE id = ?
            """,
            (int(user_id),),
        ).fetchone()
        if user_row is None:
            raise DataExportError("Account not found.")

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
                up.user_agent,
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
            SELECT created_at, provider, issuer, subject, username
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
            SELECT id, created_at, expires_at, revoked_at, revoke_reason
            FROM sessions
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
            """,
            (int(user_id),),
        ).fetchall()
        auth_flow_rows = connection.execute(
            """
            SELECT created_at, flow_type, expires_at, consumed_at
            FROM auth_flow_tokens
            WHERE user_id = ?
            ORDER BY created_at DESC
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
            SELECT created_at, action, target_type, target_id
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
        "account": {
            "id": int(user_row["id"]),
            "createdAt": str(user_row["created_at"]),
            "username": str(user_row["username"]),
            "isAdmin": int(user_row["is_admin"]) == 1,
        },
        "confirmations": [
            {
                "createdAt": str(row["created_at"]),
                "flowType": str(row["flow_type"] or ""),
                "expiresAt": str(row["expires_at"]),
                "consumedAt": str(row["consumed_at"] or ""),
            }
            for row in auth_flow_rows
        ],
        "externalIdentities": [
            {
                "createdAt": str(row["created_at"]),
                "provider": str(row["provider"]),
                "issuer": str(row["issuer"]),
                "subject": str(row["subject"]),
                "username": str(row["username"] or ""),
            }
            for row in identity_rows
        ],
        "sessions": [
            {
                "id": int(row["id"]),
                "createdAt": str(row["created_at"]),
                "expiresAt": str(row["expires_at"]),
                "revokedAt": str(row["revoked_at"] or ""),
                "revokeReason": str(row["revoke_reason"] or ""),
            }
            for row in sessions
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
                "userAgent": str(row["user_agent"] or ""),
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
                "detailsRedacted": True,
            }
            for row in audit_target_rows
        ],
        "redactions": [
            "Session token hashes and confirmation token hashes are omitted for security.",
            "Internal absolute storage paths, audit-log detail text, training bundle contents, and bundle execution logs are not included.",
            "Addresses and browsers of admins who changed the account are not included.",
        ],
        "warnings": warnings,
        "counts": {
            "uploads": len(upload_rows),
            "linkedClientIdentities": len(client_identity_rows),
            "externalIdentities": len(identity_rows),
            "sessions": len(sessions),
            "confirmations": len(auth_flow_rows),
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
                # Stop as soon as the archive is too large: it is built in memory for the answer.
                if archive_path.stat().st_size > size_limit:
                    raise DataExportError(
                        f"Your data is larger than {_format_file_size(size_limit)}. Please ask the operator for it."
                    )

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
        return archive_name, archive_path.read_bytes()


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
