from __future__ import annotations

import hashlib
import hmac
import logging
from typing import Any

from fastapi import HTTPException

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .admin_ops import _insert_audit_log
from .common import _now_utc_iso
from .content_scrubbing import _apply_content_scrub_rules_to_cases, _count_content_scrub_rule_matches
from .training_data import (
    _ingest_cases_from_upload,
    _is_upload_current,
    _json_dumps,
    _lock_client_identity,
    _normalize_client_id,
    _parse_training_cases,
    _safe_file_name,
    _upload_quota_violation,
)
from .stored_files import _delete_unreferenced_payload_files, _payload_file_path, _write_payload

logger = logging.getLogger(__name__)


class _UploadQuotaExceeded(Exception):
    """Rolls the upload transaction back and carries the message for the client."""


def _parse_training_upload_payload(payload: bytes) -> list[dict[str, Any]]:
    if not payload:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    try:
        payload_text = payload.decode("utf-8")
    except UnicodeDecodeError as exception:
        raise HTTPException(status_code=400, detail=f"File must be UTF-8 encoded. {exception}") from exception
    return _parse_training_cases(payload_text)


def _serialize_training_upload_payload(parsed_cases: list[dict[str, Any]]) -> bytes:
    return "\n".join(_json_dumps(payload) for payload in parsed_cases).encode("utf-8")


def _accept_training_upload(
    settings: TrainingHubSettings,
    *,
    user_id: int | None = None,
    client_id: str | None = None,
    payload: bytes,
    original_name: str | None,
    source_ip: str,
    user_agent: str,
    audit_details_suffix: str = "",
) -> dict[str, Any]:
    if user_id is None and not (client_id or "").strip():
        raise HTTPException(status_code=400, detail="Upload identity is required.")

    parsed_cases = _parse_training_upload_payload(payload)
    submitted_case_count = len(parsed_cases)
    accepted_cases, quarantined_cases, scrub_summary = _apply_content_scrub_rules_to_cases(
        settings.database_path,
        parsed_cases,
    )
    accepted_case_count = len(accepted_cases)
    quarantined_case_count = len(quarantined_cases)
    stored_payload = _serialize_training_upload_payload(accepted_cases) if accepted_cases else b""
    stored_payload_sha = hashlib.sha256(stored_payload).hexdigest() if stored_payload else ""
    quarantine_payload = _serialize_training_upload_payload(quarantined_cases) if quarantined_cases else b""
    quarantine_payload_sha = hashlib.sha256(quarantine_payload).hexdigest() if quarantine_payload else ""
    normalized_name = _safe_file_name(original_name)
    normalized_client_id = _normalize_client_id(client_id) if client_id is not None and client_id.strip() else ""

    quarantine_path = _payload_file_path(settings.quarantine_dir, quarantine_payload_sha)
    if accepted_cases:
        audit_action = "upload.accepted"
        upload_status = "accepted"
        stored_path = _payload_file_path(settings.uploads_dir, stored_payload_sha)
        upload_payload, upload_payload_sha, upload_case_count = stored_payload, stored_payload_sha, accepted_case_count
    else:
        audit_action = "upload.quarantined"
        upload_status = "quarantined"
        stored_path = quarantine_path
        upload_payload, upload_payload_sha, upload_case_count = (
            quarantine_payload,
            quarantine_payload_sha,
            quarantined_case_count,
        )

    def _store_upload(connection) -> dict[str, Any]:
        client_identity_id: int | None = None
        linked_user_id: int | None = None
        if normalized_client_id:
            client_identity = _lock_client_identity(connection, normalized_client_id)
            client_identity_id = int(client_identity["id"])
            if client_identity["linked_user_id"] is not None:
                linked_user_id = int(client_identity["linked_user_id"])
        if user_id is not None:
            account = connection.execute("SELECT id FROM users WHERE id = ? FOR UPDATE", (int(user_id),)).fetchone()
            if account is None:
                raise HTTPException(status_code=401, detail="Your account no longer exists.")

        owner_column, owner_id = ("user_id", user_id) if user_id is not None else ("client_identity_id", client_identity_id)
        own_existing = connection.execute(
            f"SELECT id FROM uploads WHERE {owner_column} = ? AND payload_sha256 = ?",
            (owner_id, upload_payload_sha),
        ).fetchone()
        now = _now_utc_iso()

        def _check_quota(new_size_bytes: int, new_case_count: int) -> None:
            quota_error = _upload_quota_violation(
                connection,
                settings,
                int(user_id) if user_id is not None else None,
                client_identity_id,
                source_ip,
                new_size_bytes,
                new_case_count,
            )
            if quota_error:
                raise _UploadQuotaExceeded(quota_error)

        def _link_quarantined_cases(owning_upload_id: int, *, check_quota: bool = False) -> None:
            # An upload whose cases were all quarantined already points to the quarantine file itself.
            if not accepted_cases or not quarantine_payload:
                return
            linked = connection.execute(
                "SELECT upload_id FROM upload_quarantine_files WHERE upload_id = ? AND payload_sha256 = ?",
                (owning_upload_id, quarantine_payload_sha),
            ).fetchone()
            if linked is None:
                if check_quota:
                    _check_quota(len(quarantine_payload), quarantined_case_count)
                _write_payload(quarantine_path, quarantine_payload)
                _count_content_scrub_rule_matches(connection, scrub_summary["rule_matches"])
                connection.execute(
                    """
                    INSERT INTO upload_quarantine_files (
                        upload_id, payload_sha256, created_at, case_count, size_bytes, source_ip
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owning_upload_id,
                        quarantine_payload_sha,
                        now,
                        quarantined_case_count,
                        len(quarantine_payload),
                        (source_ip or "").strip()[:80],
                    ),
                )

        if own_existing is not None:
            _link_quarantined_cases(int(own_existing["id"]), check_quota=True)
            uploader = {
                "user_id": int(user_id) if user_id is not None else None,
                "client_identity_id": client_identity_id,
                "linked_user_id": linked_user_id,
            }
            if accepted_cases and not _is_upload_current(connection, int(own_existing["id"]), **uploader):
                # Somebody took a change back, so the file equals an older one. Apply it again.
                _ingest_cases_from_upload(
                    connection, **uploader, upload_id=int(own_existing["id"]), parsed_cases=accepted_cases
                )
            return {
                "status": "duplicate",
                "upload_id": int(own_existing["id"]),
                "case_count": submitted_case_count,
                "accepted_case_count": accepted_case_count,
                "quarantined_case_count": quarantined_case_count,
                "payload_sha256": upload_payload_sha,
            }

        _check_quota(len(stored_payload) + len(quarantine_payload), submitted_case_count)

        # Written before the commit so that a committed upload never points to a missing file. Names are
        # content hashes, which makes this safe to repeat when the transaction is retried.
        _write_payload(stored_path, upload_payload)
        duplicate_row = connection.execute(
            "SELECT id FROM uploads WHERE payload_sha256 = ? ORDER BY id ASC LIMIT 1",
            (upload_payload_sha,),
        ).fetchone()
        upload_id = connection.execute(
            """
            INSERT INTO uploads (
                created_at,
                user_id,
                client_identity_id,
                original_file_name,
                stored_path,
                payload_sha256,
                case_count,
                size_bytes,
                status,
                duplicate_of_upload_id,
                source_ip,
                user_agent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                int(user_id) if user_id is not None else None,
                client_identity_id,
                normalized_name,
                str(stored_path),
                upload_payload_sha,
                upload_case_count,
                len(upload_payload),
                upload_status,
                int(duplicate_row["id"]) if duplicate_row is not None else None,
                (source_ip or "").strip()[:80],
                (user_agent or "").strip()[:300],
            ),
        ).lastrowid
        _link_quarantined_cases(upload_id)
        if not accepted_cases:
            _count_content_scrub_rule_matches(connection, scrub_summary["rule_matches"])

        inserted_cases, updated_cases, skipped_rejected_cases = _ingest_cases_from_upload(
            connection,
            user_id=int(user_id) if user_id is not None else None,
            client_identity_id=client_identity_id,
            linked_user_id=linked_user_id,
            upload_id=upload_id,
            parsed_cases=accepted_cases,
        )

        details_suffix = audit_details_suffix
        if client_identity_id is not None and user_id is None:
            details_suffix = f" for client {normalized_client_id}{audit_details_suffix}"
        skipped_suffix = ""
        if skipped_rejected_cases:
            skipped_suffix = f" Skipped {skipped_rejected_cases} tombstoned rejected cases."
        scrub_suffix = ""
        if quarantined_case_count > 0:
            scrub_suffix = (
                f" Quarantined {quarantined_case_count} cases after "
                f"{int(scrub_summary['replacements_removed'])} rule matches across "
                f"{int(scrub_summary['fields_scrubbed'])} fields using {int(scrub_summary['rule_count'])} rules."
            )
        _insert_audit_log(
            connection,
            actor_user_id=int(user_id) if user_id is not None else linked_user_id,
            action=audit_action,
            target_type="upload",
            target_id=upload_id,
            details=(
                f"{upload_status.capitalize()} upload {upload_id} "
                f"(submitted={submitted_case_count}, accepted={accepted_case_count}, quarantined={quarantined_case_count})"
                f"{details_suffix}.{scrub_suffix}{skipped_suffix}"
            ),
            source_ip=source_ip,
            user_agent=user_agent,
        )
        return {
            "status": upload_status,
            "upload_id": upload_id,
            "case_count": submitted_case_count,
            "accepted_case_count": accepted_case_count,
            "quarantined_case_count": quarantined_case_count,
            "inserted_cases": inserted_cases,
            "updated_cases": updated_cases,
            "skipped_rejected_cases": skipped_rejected_cases,
            "payload_sha256": upload_payload_sha,
            "scrubbed_fields": int(scrub_summary.get("fields_scrubbed", 0)),
            "scrubbed_replacements": int(scrub_summary.get("replacements_removed", 0)),
        }

    try:
        # Two clients can submit the same new caseId or the same new client ID at the same moment. The
        # loser of that race sees the winner's rows on the second attempt. So does an upload whose first
        # copy was just being deleted.
        result = sqlite3.run_in_transaction(settings.database_path, _store_upload, retry_lost_races=True)
    except Exception as exception:
        # The files are written before the commit. Without an upload they would count towards no quota.
        try:
            _delete_unreferenced_payload_files(settings, (stored_payload_sha, quarantine_payload_sha))
        except Exception:
            logger.exception("Could not clean up the files of an upload that was not stored.")
        if not isinstance(exception, _UploadQuotaExceeded):
            raise
        return {
            "status": "quota-exceeded",
            "error": str(exception),
            "case_count": submitted_case_count,
            "accepted_case_count": accepted_case_count,
            "quarantined_case_count": quarantined_case_count,
            "payload_sha256": stored_payload_sha,
        }

    # Deleting another upload with the same content may have removed the shared file in the meantime.
    _write_payload(stored_path, upload_payload)
    if quarantine_payload:
        _write_payload(quarantine_path, quarantine_payload)
    return result


def _require_sha256_hex(value: str, *, header_name: str) -> str:
    normalized = (value or "").strip().lower()
    if len(normalized) != 64 or any(ch not in "0123456789abcdef" for ch in normalized):
        raise HTTPException(status_code=400, detail=f"{header_name} must be a lowercase SHA-256 hex digest.")
    return normalized


def _validate_anonymous_upload_headers(
    *,
    client_id: str,
    payload: bytes,
    payload_sha_header: str,
    handshake_sha_header: str,
) -> tuple[str, str]:
    normalized_client_id = _normalize_client_id(client_id)
    normalized_payload_sha = _require_sha256_hex(payload_sha_header, header_name="X-ScamScreener-Payload-Sha256")
    recalculated_payload_sha = hashlib.sha256(payload).hexdigest()
    if not hmac.compare_digest(normalized_payload_sha, recalculated_payload_sha):
        raise HTTPException(status_code=400, detail="X-ScamScreener-Payload-Sha256 does not match the request body.")

    normalized_handshake_sha = _require_sha256_hex(
        handshake_sha_header,
        header_name="X-ScamScreener-Handshake-Sha256",
    )
    expected_handshake_sha = hashlib.sha256(f"{normalized_client_id}:{recalculated_payload_sha}".encode("utf-8")).hexdigest()
    if not hmac.compare_digest(normalized_handshake_sha, expected_handshake_sha):
        raise HTTPException(status_code=400, detail="X-ScamScreener-Handshake-Sha256 is invalid.")

    return normalized_client_id, recalculated_payload_sha
