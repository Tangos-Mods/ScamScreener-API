from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable

from fastapi import HTTPException

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .common import _now_utc_iso
from .session_auth_password import _verify_password
from .stored_files import _delete_unreferenced_payload_files
from .training_data import (
    _case_id,
    _is_tombstoned_case,
    _normalize_client_id,
    _parse_training_cases,
    _upsert_upload_case_entries,
)

logger = logging.getLogger(__name__)

_TABLES_OWNED_BY_USER = (
    "sessions",
    "password_reset_tokens",
    "admin_mfa_challenges",
    "auth_flow_tokens",
    "user_totp_factors",
    "user_passkeys",
    "user_backup_codes",
    "external_identities",
    "data_export_requests",
)


def _verify_user_action_password(database_path: Path | str, user_id: int, current_password: str) -> dict[str, Any]:
    normalized_password = current_password or ""
    if not normalized_password:
        return {"ok": False, "error": "Current password is required.", "status_code": 400}

    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT id, username, email, is_admin, password_hash FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
    if row is None:
        return {"ok": False, "error": "Account not found.", "status_code": 404}
    if not _verify_password(normalized_password, str(row["password_hash"] or "")):
        return {"ok": False, "error": "Current password is incorrect.", "status_code": 401}
    return {
        "ok": True,
        "user": {
            "id": int(row["id"]),
            "username": str(row["username"]),
            "email": str(row["email"]),
            "is_admin": int(row["is_admin"]),
        },
    }


def _user_linked_client_identities(database_path: Path | str, user_id: int) -> list[dict[str, Any]]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT
                ci.id,
                ci.normalized_client_id,
                ci.linked_at,
                ci.last_seen_at,
                COUNT(up.id) AS upload_count,
                COALESCE(SUM(up.case_count), 0) AS case_count
            FROM client_identities ci
            LEFT JOIN uploads up ON up.client_identity_id = ci.id
            WHERE ci.linked_user_id = ?
            GROUP BY ci.id, ci.normalized_client_id, ci.linked_at, ci.last_seen_at
            ORDER BY ci.linked_at DESC, ci.id DESC
            """,
            (int(user_id),),
        ).fetchall()
    return [
        {
            "id": int(row["id"]),
            "normalized_client_id": str(row["normalized_client_id"]),
            "linked_at": str(row["linked_at"] or ""),
            "last_seen_at": str(row["last_seen_at"] or ""),
            "upload_count": int(row["upload_count"] or 0),
            "case_count": int(row["case_count"] or 0),
        }
        for row in rows
    ]


def _link_client_identity_to_user(database_path: Path | str, user_id: int, client_id: str) -> dict[str, Any]:
    try:
        normalized_client_id = _normalize_client_id(client_id)
    except HTTPException as exception:
        return {"ok": False, "error": str(exception.detail), "status_code": int(exception.status_code)}

    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT
                ci.id,
                ci.normalized_client_id,
                ci.linked_user_id,
                ci.linked_at,
                COUNT(up.id) AS upload_count,
                COALESCE(SUM(up.case_count), 0) AS case_count
            FROM client_identities ci
            LEFT JOIN uploads up ON up.client_identity_id = ci.id
            WHERE ci.normalized_client_id = ?
            GROUP BY ci.id, ci.normalized_client_id, ci.linked_user_id, ci.linked_at
            """,
            (normalized_client_id,),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "error": "Client ID is unknown. Upload once from the mod before linking it here.",
                "status_code": 404,
            }

        linked_user_id = row["linked_user_id"]
        if linked_user_id is not None and int(linked_user_id) != int(user_id):
            return {
                "ok": False,
                "error": "Client ID is already linked to another account.",
                "status_code": 409,
            }

        if linked_user_id is None:
            linked_at = _now_utc_iso()
            cursor = connection.execute(
                """
                UPDATE client_identities
                SET linked_user_id = ?, linked_at = ?
                WHERE id = ? AND linked_user_id IS NULL
                """,
                (int(user_id), linked_at, int(row["id"])),
            )
            if int(cursor.rowcount or 0) != 1:
                connection.rollback()
                return {
                    "ok": False,
                    "error": "Client ID link could not be completed. Please retry.",
                    "status_code": 409,
                }
            connection.commit()
            status = "linked"
        else:
            linked_at = str(row["linked_at"] or "")
            status = "already-linked"

    return {
        "ok": True,
        "status": status,
        "client_identity_id": int(row["id"]),
        "normalized_client_id": normalized_client_id,
        "linked_at": linked_at,
        "upload_count": int(row["upload_count"] or 0),
        "case_count": int(row["case_count"] or 0),
    }


def _unlink_client_identity_from_user(database_path: Path | str, user_id: int, client_identity_id: int) -> dict[str, Any]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT
                ci.id,
                ci.normalized_client_id,
                COUNT(up.id) AS upload_count,
                COALESCE(SUM(up.case_count), 0) AS case_count
            FROM client_identities ci
            LEFT JOIN uploads up ON up.client_identity_id = ci.id
            WHERE ci.id = ? AND ci.linked_user_id = ?
            GROUP BY ci.id, ci.normalized_client_id
            """,
            (int(client_identity_id), int(user_id)),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": "Linked client ID not found.", "status_code": 404}

        connection.execute(
            """
            UPDATE client_identities
            SET linked_user_id = NULL, linked_at = NULL
            WHERE id = ? AND linked_user_id = ?
            """,
            (int(client_identity_id), int(user_id)),
        )
        connection.commit()

    return {
        "ok": True,
        "client_identity_id": int(row["id"]),
        "normalized_client_id": str(row["normalized_client_id"]),
        "upload_count": int(row["upload_count"] or 0),
        "case_count": int(row["case_count"] or 0),
    }


def _delete_user_upload(settings: TrainingHubSettings, user_id: int, upload_id: int) -> dict[str, Any]:
    _backfill_upload_case_index(settings)

    def _delete(connection) -> dict[str, Any] | None:
        target_rows = connection.execute(
            """
            SELECT id, payload_sha256
            FROM uploads
            WHERE id = ?
              AND (
                    user_id = ?
                    OR client_identity_id IN (
                        SELECT id FROM client_identities WHERE linked_user_id = ?
                    )
              )
            FOR UPDATE
            """,
            (int(upload_id), int(user_id), int(user_id)),
        ).fetchall()
        if not target_rows:
            return None
        return _purge_uploads(connection, list(target_rows), _case_ids_in_uploads(connection, [int(upload_id)]))

    summary = sqlite3.run_in_transaction(settings.database_path, _delete)
    if summary is None:
        return {"ok": False, "error": "Upload not found.", "status_code": 404}

    _delete_unreferenced_payload_files(settings, summary["payload_hashes"])
    return {
        "ok": True,
        "upload_id": int(upload_id),
        "deleted_uploads": int(summary["deleted_uploads"]),
        "deleted_cases": int(summary["deleted_cases"]),
        "rebuilt_cases": int(summary["rebuilt_cases"]),
    }


def _purge_user_uploads(settings: TrainingHubSettings, user_id: int) -> dict[str, Any]:
    _backfill_upload_case_index(settings)
    summary = sqlite3.run_in_transaction(
        settings.database_path,
        lambda connection: _purge_all_uploads_of_user(connection, int(user_id)),
    )
    _delete_unreferenced_payload_files(settings, summary["payload_hashes"])
    return {
        "ok": True,
        "deleted_uploads": int(summary["deleted_uploads"]),
        "deleted_cases": int(summary["deleted_cases"]),
        "rebuilt_cases": int(summary["rebuilt_cases"]),
    }


def _delete_user_account(settings: TrainingHubSettings, user_id: int) -> dict[str, Any]:
    _backfill_upload_case_index(settings)
    result = sqlite3.run_in_transaction(
        settings.database_path,
        lambda connection: _delete_user_account_rows(connection, settings, int(user_id)),
    )
    if not result["ok"]:
        return result

    _delete_unreferenced_payload_files(settings, result.pop("payload_hashes"))
    _delete_paths(result.pop("bundle_paths"))
    logger.info(
        "Deleted user account user_id=%s uploads=%s deleted_cases=%s rebuilt_cases=%s.",
        int(user_id),
        result["deleted_uploads"],
        result["deleted_cases"],
        result["rebuilt_cases"],
    )
    return result


def _delete_user_account_rows(connection, settings: TrainingHubSettings, user_id: int) -> dict[str, Any]:
    # Locks all admins first. Two of them leaving at the same moment could otherwise both see the other one
    # and leave the hub without any admin.
    admin_ids = {
        int(row["id"])
        for row in connection.execute("SELECT id FROM users WHERE is_admin = 1 ORDER BY id FOR UPDATE").fetchall()
    }
    user_row = connection.execute(
        "SELECT id, username, email FROM users WHERE id = ? FOR UPDATE",
        (user_id,),
    ).fetchone()
    if user_row is None:
        return {"ok": False, "error": "Account not found.", "status_code": 404}
    if admin_ids == {user_id}:
        return {
            "ok": False,
            "error": "Deleting the last remaining admin account is disabled.",
            "status_code": 400,
        }

    pending_export = connection.execute(
        """
        SELECT id
        FROM data_export_requests
        WHERE user_id = ? AND status IN ('pending', 'processing')
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if pending_export is not None:
        return {
            "ok": False,
            "error": "Wait until your pending data export request finishes before deleting the account.",
            "status_code": 409,
        }

    purge_summary = _purge_all_uploads_of_user(connection, user_id)

    session_ids = _ids_owned_by_user(connection, "sessions", "user_id", user_id)
    export_request_ids = _ids_owned_by_user(connection, "data_export_requests", "user_id", user_id)
    run_rows = connection.execute(
        "SELECT id, bundle_path FROM training_runs WHERE started_by_user_id = ?",
        (user_id,),
    ).fetchall()
    run_ids = [int(row["id"]) for row in run_rows]

    _delete_audit_logs_for_user_resources(
        connection,
        user_id,
        purge_summary["deleted_upload_ids"],
        session_ids,
        run_ids,
        export_request_ids,
    )
    connection.execute("DELETE FROM training_runs WHERE started_by_user_id = ?", (user_id,))
    for table in _TABLES_OWNED_BY_USER:
        connection.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    connection.execute(
        "UPDATE client_identities SET linked_user_id = NULL, linked_at = NULL WHERE linked_user_id = ?",
        (user_id,),
    )
    connection.execute("UPDATE access_policies SET updated_by_user_id = NULL WHERE updated_by_user_id = ?", (user_id,))
    _hand_over_content_scrub_rules(connection, user_id, admin_ids - {user_id})
    connection.execute("DELETE FROM users WHERE id = ?", (user_id,))

    return {
        "ok": True,
        "username": str(user_row["username"]),
        "email": str(user_row["email"]),
        "deleted_uploads": int(purge_summary["deleted_uploads"]),
        "deleted_cases": int(purge_summary["deleted_cases"]),
        "rebuilt_cases": int(purge_summary["rebuilt_cases"]),
        "payload_hashes": purge_summary["payload_hashes"],
        "bundle_paths": _unreferenced_bundle_paths(connection, settings, [str(row["bundle_path"] or "") for row in run_rows]),
    }


def _hand_over_content_scrub_rules(connection, user_id: int, remaining_admin_ids: set[int]) -> None:
    """Scrub rules protect the data of all users, so they stay when the admin who created them leaves."""
    if remaining_admin_ids:
        connection.execute(
            "UPDATE content_scrub_rules SET created_by_user_id = ? WHERE created_by_user_id = ?",
            (min(remaining_admin_ids), user_id),
        )
        return
    # Without an admin nobody could manage the rules, and the column requires an existing account.
    connection.execute("DELETE FROM content_scrub_rules WHERE created_by_user_id = ?", (user_id,))


def _ids_owned_by_user(connection, table_name: str, column_name: str, user_id: int) -> list[int]:
    rows = connection.execute(f"SELECT id FROM {table_name} WHERE {column_name} = ?", (user_id,)).fetchall()
    return [int(row["id"]) for row in rows]


def _backfill_upload_case_index(settings: TrainingHubSettings) -> dict[str, int]:
    """Index accepted uploads that are older than the upload_cases table."""
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        upload_rows = connection.execute(
            """
            SELECT up.id, up.stored_path
            FROM uploads up
            WHERE up.status = 'accepted'
              AND up.case_count > 0
              AND NOT EXISTS (SELECT 1 FROM upload_cases uc WHERE uc.upload_id = up.id)
            ORDER BY up.created_at ASC, up.id ASC
            """
        ).fetchall()

        indexed = 0
        skipped = 0
        failed = 0
        for row in upload_rows:
            upload_path = Path(str(row["stored_path"] or ""))
            if not _path_is_safe(settings.uploads_dir, upload_path) or not upload_path.exists():
                skipped += 1
                continue

            try:
                parsed_cases = _parse_training_cases(upload_path.read_text(encoding="utf-8"))
                # Deleted rejected content must stay deleted, even though the original file still has it.
                tombstoned = _tombstoned_case_ids(connection, {_case_id(payload) for payload in parsed_cases})
                remaining_cases = [payload for payload in parsed_cases if _case_id(payload) not in tombstoned]
                if not remaining_cases:
                    skipped += 1
                    continue
                _upsert_upload_case_entries(connection, int(row["id"]), remaining_cases)
                connection.commit()
                indexed += 1
            except Exception:
                connection.rollback()
                failed += 1
                logger.exception("Upload-case index backfill failed for upload_id=%s.", int(row["id"]))
    return {"indexed": indexed, "skipped": skipped, "failed": failed}


def _tombstoned_case_ids(connection, case_ids: set[str]) -> set[str]:
    tombstoned: set[str] = set()
    for batch in _batched(sorted(case_ids), 200):
        rows = connection.execute(
            f"""
            SELECT case_id FROM training_cases
            WHERE status = 'rejected' AND content_deleted_at IS NOT NULL AND case_id IN ({_placeholders(len(batch))})
            """,
            tuple(batch),
        ).fetchall()
        tombstoned.update(str(row["case_id"]) for row in rows)
    return tombstoned


def _purge_all_uploads_of_user(connection, user_id: int) -> dict[str, Any]:
    upload_rows = connection.execute(
        """
        SELECT id, payload_sha256
        FROM uploads
        WHERE
            user_id = ?
            OR client_identity_id IN (
                SELECT id FROM client_identities WHERE linked_user_id = ?
            )
        ORDER BY id ASC
        FOR UPDATE
        """,
        (user_id, user_id),
    ).fetchall()
    affected_case_ids = _case_ids_created_by_user(connection, user_id)
    affected_case_ids |= _case_ids_in_uploads(connection, [int(row["id"]) for row in upload_rows])
    return _purge_uploads(connection, list(upload_rows), affected_case_ids)


def _purge_uploads(connection, upload_rows: list[Any], affected_case_ids: set[str]) -> dict[str, Any]:
    payload_hashes = _delete_upload_rows(connection, upload_rows)
    rebuild_summary = _rebuild_training_cases(connection, affected_case_ids)
    return {
        "deleted_uploads": len(upload_rows),
        "deleted_cases": int(rebuild_summary["deleted"]),
        "rebuilt_cases": int(rebuild_summary["updated"]),
        "deleted_upload_ids": [int(row["id"]) for row in upload_rows],
        "payload_hashes": payload_hashes,
    }


def _delete_upload_rows(connection, upload_rows: list[Any]) -> set[str]:
    """Delete uploads and everything that points to them. Returns the hashes whose files may now be unused."""
    upload_ids = [int(row["id"]) for row in upload_rows]
    payload_hashes = {str(row["payload_sha256"] or "") for row in upload_rows}
    _repoint_duplicate_upload_references(connection, upload_ids)
    for batch in _batched(upload_ids, 200):
        placeholders = _placeholders(len(batch))
        values = tuple(batch)
        payload_hashes.update(
            str(row["payload_sha256"])
            for row in connection.execute(
                f"SELECT payload_sha256 FROM upload_quarantine_files WHERE upload_id IN ({placeholders})", values
            ).fetchall()
        )
        connection.execute(
            f"UPDATE training_cases SET source_upload_id = NULL WHERE source_upload_id IN ({placeholders})", values
        )
        connection.execute(f"DELETE FROM upload_cases WHERE upload_id IN ({placeholders})", values)
        connection.execute(f"DELETE FROM upload_quarantine_files WHERE upload_id IN ({placeholders})", values)
        connection.execute(f"DELETE FROM uploads WHERE id IN ({placeholders})", values)
    return payload_hashes


def _case_ids_created_by_user(connection, user_id: int) -> set[str]:
    rows = connection.execute(
        """
        SELECT case_id
        FROM training_cases
        WHERE
            created_by_user_id = ?
            OR created_by_client_identity_id IN (
                SELECT id FROM client_identities WHERE linked_user_id = ?
            )
        """,
        (user_id, user_id),
    ).fetchall()
    return {str(row["case_id"]) for row in rows}


def _case_ids_in_uploads(connection, upload_ids: list[int]) -> set[str]:
    case_ids: set[str] = set()
    for batch in _batched(upload_ids, 200):
        for table, column in (("upload_cases", "upload_id"), ("training_cases", "source_upload_id")):
            rows = connection.execute(
                f"SELECT DISTINCT case_id FROM {table} WHERE {column} IN ({_placeholders(len(batch))})",
                tuple(batch),
            ).fetchall()
            case_ids.update(str(row["case_id"]) for row in rows)
    return case_ids


def _repoint_duplicate_upload_references(connection, upload_ids: list[int]) -> None:
    """Point duplicates of the given uploads to the oldest remaining upload with the same content."""
    leaving = set(upload_ids)
    for batch in _batched(upload_ids, 200):
        duplicate_rows = connection.execute(
            f"SELECT id, payload_sha256 FROM uploads WHERE duplicate_of_upload_id IN ({_placeholders(len(batch))})",
            tuple(batch),
        ).fetchall()
        for row in duplicate_rows:
            replacement_id = None
            if int(row["id"]) not in leaving:
                older_rows = connection.execute(
                    "SELECT id FROM uploads WHERE payload_sha256 = ? AND id < ? ORDER BY id ASC",
                    (str(row["payload_sha256"]), int(row["id"])),
                ).fetchall()
                replacement_id = next((int(older["id"]) for older in older_rows if int(older["id"]) not in leaving), None)
            connection.execute(
                "UPDATE uploads SET duplicate_of_upload_id = ? WHERE id = ?",
                (replacement_id, int(row["id"])),
            )


def _rebuild_training_cases(connection, affected_case_ids: set[str]) -> dict[str, int]:
    """Bring cases back in line with the uploads that still contain them.

    Cases without a remaining upload are deleted. The others are attributed to the first remaining upload and
    keep their review, unless their content changes with it. Tombstones of rejected cases stay: they hold no content and block its return.
    """
    now = _now_utc_iso()
    updated = 0
    deleted = 0
    for batch in _batched(sorted(affected_case_ids), 200):
        case_rows = connection.execute(
            f"SELECT id, case_id, status, content_deleted_at FROM training_cases WHERE case_id IN ({_placeholders(len(batch))})",
            tuple(batch),
        ).fetchall()
        live_ids = {str(row["case_id"]): int(row["id"]) for row in case_rows if not _is_tombstoned_case(row)}
        versions = _remaining_case_versions(connection, list(live_ids))

        orphaned = [row_id for case_id, row_id in live_ids.items() if case_id not in versions]
        if orphaned:
            connection.execute(f"DELETE FROM training_cases WHERE id IN ({_placeholders(len(orphaned))})", tuple(orphaned))
            deleted += len(orphaned)

        # Most cases of a batch come from the same upload and get the same values.
        cases_by_origin: dict[tuple[Any, ...], list[int]] = {}
        for case_id, (first, latest) in versions.items():
            origin = (str(first["created_at"]), first["user_id"], first["client_identity_id"], int(latest["upload_id"]))
            cases_by_origin.setdefault(origin, []).append(live_ids[case_id])
        for (created_at, owner_id, client_identity_id, upload_id), row_ids in cases_by_origin.items():
            connection.execute(
                f"""
                UPDATE training_cases
                SET created_at = ?, updated_at = ?, created_by_user_id = ?, created_by_client_identity_id = ?,
                    source_upload_id = ?
                WHERE id IN ({_placeholders(len(row_ids))})
                """,
                (created_at, now, owner_id, client_identity_id, upload_id, *row_ids),
            )
            updated += len(row_ids)
        _restore_case_content(connection, {int(latest["id"]): live_ids[case_id] for case_id, (_, latest) in versions.items()})
    return {"updated": updated, "deleted": deleted}


def _restore_case_content(connection, training_case_ids_by_entry: dict[int, int]) -> None:
    """Give each case the content of its upload entry. A case whose content changes has to be reviewed again."""
    # One case can have a megabyte, so load only a few at once.
    for batch in _batched(training_case_ids_by_entry, 50):
        case_ids = tuple(training_case_ids_by_entry[entry_id] for entry_id in batch)
        current = {
            int(row["id"]): str(row["payload_json"])
            for row in connection.execute(
                f"SELECT id, payload_json FROM training_cases WHERE id IN ({_placeholders(len(case_ids))})", case_ids
            ).fetchall()
        }
        entries = connection.execute(
            f"SELECT id, label, outcome, tag_ids_json, payload_json FROM upload_cases WHERE id IN ({_placeholders(len(batch))})",
            tuple(batch),
        ).fetchall()
        for entry in entries:
            row_id = training_case_ids_by_entry[int(entry["id"])]
            if str(entry["payload_json"]) == current[row_id]:
                continue
            connection.execute(
                """
                UPDATE training_cases
                SET status = 'submitted', label = ?, outcome = ?, tag_ids_json = ?, payload_json = ?
                WHERE id = ?
                """,
                (
                    str(entry["label"]),
                    str(entry["outcome"]),
                    str(entry["tag_ids_json"]),
                    str(entry["payload_json"]),
                    row_id,
                ),
            )


def _remaining_case_versions(connection, case_ids: list[str]) -> dict[str, tuple[Any, Any]]:
    """Return the first and the latest remaining upload entry of each case, without loading their content."""
    if not case_ids:
        return {}
    rows = connection.execute(
        f"""
        SELECT uc.id, uc.case_id, up.id AS upload_id, up.created_at, up.user_id, up.client_identity_id
        FROM upload_cases uc
        JOIN uploads up ON up.id = uc.upload_id
        WHERE uc.case_id IN ({_placeholders(len(case_ids))})
        ORDER BY up.created_at ASC, up.id ASC
        """,
        tuple(case_ids),
    ).fetchall()
    versions: dict[str, tuple[Any, Any]] = {}
    for row in rows:
        case_id = str(row["case_id"])
        first, _ = versions.get(case_id, (row, row))
        versions[case_id] = (first, row)
    return versions


def _unreferenced_bundle_paths(connection, settings: TrainingHubSettings, bundle_paths: list[str]) -> list[Path]:
    cleanup_paths: list[Path] = []
    for path_text in sorted({path_text for path_text in bundle_paths if path_text}):
        if not _path_is_safe(settings.bundles_dir, Path(path_text)):
            continue
        still_used = connection.execute(
            "SELECT id FROM training_runs WHERE bundle_path = ? LIMIT 1", (path_text,)
        ).fetchone()
        if still_used is None:
            cleanup_paths.append(Path(path_text))
    return cleanup_paths


def _delete_audit_logs_for_user_resources(
    connection,
    user_id: int,
    upload_ids: list[int],
    session_ids: list[int],
    run_ids: list[int],
    export_request_ids: list[int],
) -> None:
    connection.execute(
        "DELETE FROM audit_logs WHERE actor_user_id = ? OR (target_type = 'user' AND target_id = ?)",
        (int(user_id), int(user_id)),
    )
    if upload_ids:
        _delete_audit_logs_for_targets(connection, "upload", upload_ids)
    if session_ids:
        _delete_audit_logs_for_targets(connection, "session", session_ids)
    if run_ids:
        _delete_audit_logs_for_targets(connection, "training_run", run_ids)
    if export_request_ids:
        _delete_audit_logs_for_targets(connection, "data_export_request", export_request_ids)


def _delete_audit_logs_for_targets(connection, target_type: str, target_ids: list[int]) -> None:
    for batch in _batched(target_ids, 200):
        connection.execute(
            (
                "DELETE FROM audit_logs "
                f"WHERE target_type = ? AND target_id IN ({_placeholders(len(batch))})"
            ),
            (str(target_type), *batch),
        )


def _delete_paths(paths: list[Path]) -> None:
    for file_path in paths:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            logger.exception("Failed to delete file path=%s during cleanup.", file_path)


def _path_is_safe(base_dir: Path, candidate: Path) -> bool:
    base_resolved = base_dir.resolve(strict=False)
    candidate_resolved = candidate.resolve(strict=False)
    try:
        candidate_resolved.relative_to(base_resolved)
        return True
    except ValueError:
        return False


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(max(1, int(count))))


def _batched(values: Iterable[int | str], batch_size: int) -> list[list[int | str]]:
    batch: list[int | str] = []
    batches: list[list[int | str]] = []
    for value in values:
        batch.append(value)
        if len(batch) >= batch_size:
            batches.append(batch)
            batch = []
    if batch:
        batches.append(batch)
    return batches
