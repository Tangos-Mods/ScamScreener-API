from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable

from fastapi import HTTPException

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .admin_ops import _clear_case_content
from .common import _is_path_within, _now_utc_iso
from .stored_files import _delete_unreferenced_payload_files
from .training_data import (
    _CASE_CONTENT_BATCH_SIZE,
    _case_id,
    _is_tombstoned_case,
    _load_case,
    _lock_training_cases,
    _normalize_client_id,
    _parse_training_cases,
    _review_of_new_version,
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
        return _purge_uploads(connection, user_id, list(target_rows), _case_ids_in_uploads(connection, [int(upload_id)]))

    summary = sqlite3.run_in_transaction(settings.database_path, _delete, retry_lost_races=True)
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
        retry_lost_races=True,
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
        retry_lost_races=True,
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
            if not _is_path_within(settings.uploads_dir, upload_path) or not upload_path.exists():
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
            WHERE content_deleted_at IS NOT NULL AND case_id IN ({_placeholders(len(batch))})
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
    return _purge_uploads(connection, user_id, list(upload_rows), affected_case_ids)


def _purge_uploads(connection, user_id: int, upload_rows: list[Any], affected_case_ids: set[str]) -> dict[str, Any]:
    upload_ids = [int(row["id"]) for row in upload_rows]
    without_source = _case_ids_with_upload(connection, "training_cases", "source_upload_id", upload_ids)
    payload_hashes = _delete_upload_rows(connection, upload_rows)
    rebuild_summary = _rebuild_training_cases(connection, affected_case_ids, user_id, without_source)
    return {
        "deleted_uploads": len(upload_rows),
        "deleted_cases": int(rebuild_summary["deleted"]),
        "rebuilt_cases": int(rebuild_summary["updated"]),
        "deleted_upload_ids": upload_ids,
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
    return _case_ids_with_upload(connection, "upload_cases", "upload_id", upload_ids) | _case_ids_with_upload(
        connection, "training_cases", "source_upload_id", upload_ids
    )


def _case_ids_with_upload(connection, table: str, column: str, upload_ids: list[int]) -> set[str]:
    case_ids: set[str] = set()
    for batch in _batched(upload_ids, 200):
        rows = connection.execute(
            f"SELECT DISTINCT case_id FROM {table} WHERE {column} IN ({_placeholders(len(batch))})", tuple(batch)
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


def _rebuild_training_cases(
    connection, affected_case_ids: set[str], user_id: int, without_source: set[str]
) -> dict[str, int]:
    """Bring cases back in line with the uploads that still contain them, after an account deleted some.

    A case without a remaining upload is deleted when it belongs to the account, or when its content came from
    a deleted upload (``without_source``). Cases of others stay when their upload has only expired.

    A case that lost the upload with its current content gets the owner's version before that. It only goes to
    somebody else when the owner has none left. Reviews stay unless the content changes. Tombstones of rejected
    cases stay: they hold no content and block its return.
    """
    now = _now_utc_iso()
    updated = 0
    deleted = 0
    accounts_by_client = {
        int(row["id"]): row["linked_user_id"]
        for row in connection.execute(
            "SELECT id, linked_user_id FROM client_identities WHERE linked_user_id IS NOT NULL"
        ).fetchall()
    }

    def _owner(user_id: int | None, client_identity_id: int | None) -> tuple[str, int] | None:
        account_id = user_id if user_id is not None else accounts_by_client.get(client_identity_id)
        if account_id is not None:
            return "account", int(account_id)
        return None if client_identity_id is None else ("client", int(client_identity_id))

    def _entries_of(entries: list[Any], owner: tuple[str, int] | None) -> list[Any]:
        return [entry for entry in entries if _owner(entry["user_id"], entry["client_identity_id"]) == owner]

    for batch in _batched(sorted(affected_case_ids), 200):
        locked_cases = _lock_training_cases(connection, batch)
        # A release before this one could bring back the content and the owner of a deleted case.
        _clear_case_content(connection, [row for row in locked_cases.values() if _is_tombstoned_case(row)])
        live_cases = {case_id: row for case_id, row in locked_cases.items() if not _is_tombstoned_case(row)}
        entries_by_case_id = _remaining_case_entries(connection, list(live_cases))
        updated += len(entries_by_case_id)

        orphaned = [
            int(row["id"])
            for case_id, row in live_cases.items()
            if case_id not in entries_by_case_id
            and (
                case_id in without_source
                or _owner(row["created_by_user_id"], row["created_by_client_identity_id"]) in (None, ("account", user_id))
            )
        ]
        if orphaned:
            connection.execute(f"DELETE FROM training_cases WHERE id IN ({_placeholders(len(orphaned))})", tuple(orphaned))
            deleted += len(orphaned)

        # Most cases of a batch come from the same upload and get the same values.
        cases_by_origin: dict[tuple[Any, ...], list[int]] = {}
        content_by_entry: dict[int, int] = {}
        for case_id, entries in entries_by_case_id.items():
            case = live_cases[case_id]
            creator = (case["created_by_user_id"], case["created_by_client_identity_id"], str(case["created_at"]))
            current = next((entry for entry in entries if entry["upload_id"] == case["source_upload_id"]), None)
            owner = _owner(creator[0], creator[1])
            own_entries = _entries_of(entries, owner)
            if case_id not in without_source and (own_entries or owner not in (None, ("account", user_id))):
                continue
            if not own_entries:
                heir = current or entries[0]
                own_entries = _entries_of(entries, _owner(heir["user_id"], heir["client_identity_id"]))
                creator = (heir["user_id"], heir["client_identity_id"], str(own_entries[0]["created_at"]))
            source = current or own_entries[-1]
            content_by_entry[int(source["id"])] = int(case["id"])
            cases_by_origin.setdefault((int(source["upload_id"]), *creator), []).append(int(case["id"]))
        for origin, row_ids in cases_by_origin.items():
            connection.execute(
                f"""
                UPDATE training_cases
                SET source_upload_id = ?, created_by_user_id = ?, created_by_client_identity_id = ?, created_at = ?,
                    updated_at = ?
                WHERE id IN ({_placeholders(len(row_ids))})
                """,
                (*origin, now, *row_ids),
            )
        _restore_case_content(connection, content_by_entry)
    return {"updated": updated, "deleted": deleted}


def _restore_case_content(connection, training_case_ids_by_entry: dict[int, int]) -> None:
    """Give each case the content of its upload entry. A review only stays when it also fits that content."""
    for batch in _batched(training_case_ids_by_entry, _CASE_CONTENT_BATCH_SIZE):
        case_ids = tuple(training_case_ids_by_entry[entry_id] for entry_id in batch)
        current = {
            int(row["id"]): row
            for row in connection.execute(
                f"SELECT id, status, label, payload_json FROM training_cases WHERE id IN ({_placeholders(len(case_ids))})",
                case_ids,
            ).fetchall()
        }
        entries = connection.execute(
            f"SELECT id, outcome, tag_ids_json, payload_json FROM upload_cases WHERE id IN ({_placeholders(len(batch))})",
            tuple(batch),
        ).fetchall()
        for entry in entries:
            row_id = training_case_ids_by_entry[int(entry["id"])]
            case, payload_json = current[row_id], str(entry["payload_json"])
            if payload_json == str(case["payload_json"]):
                continue
            status, label = _review_of_new_version(case, str(case["payload_json"]), _load_case(payload_json))
            connection.execute(
                """
                UPDATE training_cases
                SET status = ?, label = ?, outcome = ?, tag_ids_json = ?, payload_json = ?
                WHERE id = ?
                """,
                (status, label, str(entry["outcome"]), str(entry["tag_ids_json"]), payload_json, row_id),
            )


def _remaining_case_entries(connection, case_ids: list[str]) -> dict[str, list[Any]]:
    """Return the upload entries of each case from the oldest to the newest, without loading their content."""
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
    entries: dict[str, list[Any]] = {}
    for row in rows:
        entries.setdefault(str(row["case_id"]), []).append(row)
    return entries


def _unreferenced_bundle_paths(connection, settings: TrainingHubSettings, bundle_paths: list[str]) -> list[Path]:
    cleanup_paths: list[Path] = []
    for path_text in sorted({path_text for path_text in bundle_paths if path_text}):
        if not _is_path_within(settings.bundles_dir, Path(path_text)):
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
