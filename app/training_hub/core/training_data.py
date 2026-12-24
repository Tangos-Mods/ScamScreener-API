from __future__ import annotations

import json
import logging
import math
import re
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from ..infra import db as sqlite3
from ..config.settings import TRAINING_FORMAT, TRAINING_SCHEMA_VERSION, TrainingHubSettings

from .admin_ops import CORRECTED_CASE_LABELS, _normalize_case_messages
from .common import _address_group, _now_utc_iso

logger = logging.getLogger(__name__)

CLIENT_ID_MAX_LENGTH = 128
CASE_ID_MAX_LENGTH = 128
FILE_NAME_MAX_LENGTH = 255
_CASE_LABEL_MAX_LENGTH = 128
_CASE_OUTCOME_MAX_LENGTH = 64
# Real cases have a few thousand characters. Escaped as JSON and SQL, a character takes up to 14 bytes, and
# MariaDB refuses statements above 16 MB by default.
CASE_MAX_LENGTH = 1_000_000
# One character can take twelve in the stored JSON, for example an emoji as \ud83d\ude00.
_CASE_MAX_GROWTH = 12
# Cases of the mod have about six levels. The JSON encoder and the scrub rules recurse.
_CASE_MAX_NESTING = 100
_CASE_BATCH_SIZE = 200
# One case can have a megabyte, so load the content of only a few at once.
_CASE_CONTENT_BATCH_SIZE = 50
_STORAGE_WARNING_SHARE = 0.8
# The database is on the same disk by default. It takes several times the counted size of the uploads, and
# neither starts nor stores prices without free space.
_DISK_RESERVE_BYTES = 1024**3
# JSON strings may contain U+0085, U+2028 and similar characters unescaped, so str.splitlines() would cut
# through the middle of a case. Only real line breaks separate cases.
_CASE_LINE_BREAK_RE = re.compile(r"\r\n|\n|\r")


def _upload_quota_violation(
    connection,
    settings: TrainingHubSettings,
    user_id: int | None,
    client_identity_id: int | None,
    source_ip: str,
    new_size_bytes: int,
    new_case_count: int,
) -> str:
    """Return why an upload is refused. `new_size_bytes` is what the hub would store, quarantine included."""
    # Stored timestamps carry microseconds only when they are not zero, so a full ISO timestamp as the
    # boundary would misplace the first second of the day. A bare date sorts before every time of that day.
    today = datetime.now(timezone.utc).date()
    day_start = today.isoformat()
    day_end = (today + timedelta(days=1)).isoformat()

    if user_id is not None:
        owner_column, owner_id, owner_label = "user_id", int(user_id), "your account"
    elif client_identity_id is not None:
        owner_column, owner_id, owner_label = "client_identity_id", int(client_identity_id), "this client ID"
    else:
        owner_column, owner_id, owner_label = "", 0, ""

    if owner_column:
        stored = connection.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(size_bytes), 0), COALESCE(SUM(case_count), 0)
            FROM uploads
            WHERE status IN ('accepted', 'quarantined') AND {owner_column} = ? AND created_at >= ? AND created_at < ?
            """,
            (owner_id, day_start, day_end),
        ).fetchone()
        # Quarantined cases of a mixed upload have their own file. When the rest of the file is a duplicate,
        # they belong to the earlier upload and are the only trace of this one.
        quarantined = connection.execute(
            f"""
            SELECT
                COALESCE(SUM(CASE WHEN qf.created_at <> up.created_at THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(qf.size_bytes), 0),
                COALESCE(SUM(qf.case_count), 0)
            FROM upload_quarantine_files qf
            JOIN uploads up ON up.id = qf.upload_id
            WHERE up.{owner_column} = ? AND qf.created_at >= ? AND qf.created_at < ?
            """,
            (owner_id, day_start, day_end),
        ).fetchone()
        if int(stored[0]) + int(quarantined[0]) + 1 > settings.max_uploads_per_day_per_user:
            return f"Daily upload count limit reached for {owner_label}."
        if int(stored[1]) + int(quarantined[1]) + int(new_size_bytes) > settings.max_upload_bytes_per_day_per_user:
            return f"Daily upload size limit reached for {owner_label}."
        if int(stored[2]) + int(quarantined[2]) + int(new_case_count) > settings.max_upload_cases_per_day_per_user:
            return f"Daily case-count limit reached for {owner_label}."

    address_group = _address_group((source_ip or "").strip())
    if address_group:
        rows = connection.execute(
            """
            SELECT source_ip, COUNT(*), COALESCE(SUM(size_bytes), 0)
            FROM uploads
            WHERE status IN ('accepted', 'quarantined') AND created_at >= ? AND created_at < ?
            GROUP BY source_ip
            UNION ALL
            SELECT
                qf.source_ip,
                COALESCE(SUM(CASE WHEN qf.created_at <> up.created_at THEN 1 ELSE 0 END), 0),
                COALESCE(SUM(qf.size_bytes), 0)
            FROM upload_quarantine_files qf
            JOIN uploads up ON up.id = qf.upload_id
            WHERE qf.created_at >= ? AND qf.created_at < ?
            GROUP BY qf.source_ip
            """,
            (day_start, day_end, day_start, day_end),
        ).fetchall()
        own_rows = [row for row in rows if _address_group(str(row[0])) == address_group]
        if sum(int(row[1]) for row in own_rows) + 1 > settings.max_uploads_per_day_per_ip:
            return "Daily upload count limit reached for your IP."
        if sum(int(row[2]) for row in own_rows) + int(new_size_bytes) > settings.max_upload_bytes_per_day_per_ip:
            return "Daily upload size limit reached for your IP."

    if shutil.disk_usage(settings.storage_dir).free < _DISK_RESERVE_BYTES:
        logger.error("An upload was refused, because the disk is almost full. All uploads are affected.")
        return "Global upload storage capacity reached."
    stored_bytes = sum(
        int(connection.execute(sql).fetchone()[0])
        for sql in (
            "SELECT COALESCE(SUM(size_bytes), 0) FROM uploads WHERE status IN ('accepted', 'quarantined')",
            "SELECT COALESCE(SUM(size_bytes), 0) FROM upload_quarantine_files",
        )
    )
    storage_cap = settings.global_upload_storage_cap_bytes
    if stored_bytes + int(new_size_bytes) > storage_cap:
        logger.error("An upload was refused, because the upload storage is full. All uploads are affected.")
        return "Global upload storage capacity reached."
    if stored_bytes < storage_cap * _STORAGE_WARNING_SHARE <= stored_bytes + int(new_size_bytes):
        logger.warning(
            "The upload storage is %d %% full. Uploads stop at %s bytes, see TRAINING_HUB_GLOBAL_UPLOAD_STORAGE_CAP_BYTES.",
            _STORAGE_WARNING_SHARE * 100,
            storage_cap,
        )

    return ""


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _extract_case_fields(payload: dict[str, Any]) -> tuple[str, str, list[str]]:
    case_data = payload.get("caseData")
    observed = payload.get("observedPipeline")
    case_data_obj = case_data if isinstance(case_data, dict) else {}
    observed_obj = observed if isinstance(observed, dict) else {}

    # These columns only index the case. The untouched values stay in payload_json.
    label = _replace_surrogates(str(case_data_obj.get("label", "")).strip())[:_CASE_LABEL_MAX_LENGTH]
    outcome = _replace_surrogates(str(observed_obj.get("outcomeAtCapture", "")).strip())[:_CASE_OUTCOME_MAX_LENGTH]
    raw_tags = case_data_obj.get("caseSignalTagIds", [])
    if not isinstance(raw_tags, list):
        raw_tags = []
    tags = [str(value).strip() for value in raw_tags if str(value).strip()]
    return label, outcome, tags


def _load_case(payload_json: str) -> dict[str, Any]:
    """Return a stored case, or nothing when its content cannot be read."""
    try:
        payload = json.loads(payload_json)
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _corrected_label(label: str, payload: dict[str, Any]) -> str:
    """Return the label an admin has set, or nothing when the case still has the label of its upload."""
    normalized = label.strip().lower()
    uploaded = _extract_case_fields(payload)[0].lower()
    return normalized if normalized in CORRECTED_CASE_LABELS and normalized != uploaded else ""


def _review_of_new_version(case: sqlite3.Row, stored_payload_json: str, payload: dict[str, Any]) -> tuple[str, str]:
    """Return status and label of a case when its content is replaced.

    An admin judges the chat. As long as that is the same, the decision holds: a corrected label stays and a
    rejected case stays rejected, also when a new release of the mod exports more fields. An approval does not
    cover another verdict of the player, and nobody has judged a different chat yet.
    """
    label = _extract_case_fields(payload)[0]
    stored_payload = _load_case(stored_payload_json)
    if _message_texts(stored_payload) != _message_texts(payload):
        return "submitted", label
    status, stored_label = str(case["status"]), str(case["label"])
    corrected = _corrected_label(stored_label, stored_payload)
    if status == "approved" and not corrected and label != stored_label:
        return "submitted", label
    return status, corrected or label


def _message_texts(payload: dict[str, Any]) -> list[str]:
    case_data = payload.get("caseData")
    messages = case_data.get("messages") if isinstance(case_data, dict) else None
    return [message["text"] for message in _normalize_case_messages(messages)]


def _normalize_client_id(value: str) -> str:
    normalized = (value or "").strip().lower()
    if not normalized:
        raise HTTPException(status_code=400, detail="X-ScamScreener-Client-Id is required.")
    if len(normalized) > CLIENT_ID_MAX_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"X-ScamScreener-Client-Id must be <= {CLIENT_ID_MAX_LENGTH} characters.",
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in normalized):
        raise HTTPException(status_code=400, detail="X-ScamScreener-Client-Id contains invalid control characters.")
    return normalized


def _lock_client_identity(connection, normalized_client_id: str) -> sqlite3.Row:
    """Create or touch the client identity and hold its row until the transaction ends.

    Uploads of one client therefore run one after the other, so quota and duplicate checks cannot race.
    """
    now = _now_utc_iso()
    touched = connection.execute(
        "UPDATE client_identities SET last_seen_at = ? WHERE normalized_client_id = ?",
        (now, normalized_client_id),
    )
    if touched.rowcount < 1:
        connection.execute(
            """
            INSERT INTO client_identities (created_at, normalized_client_id, linked_user_id, linked_at, last_seen_at)
            VALUES (?, ?, NULL, NULL, ?)
            """,
            (now, normalized_client_id, now),
        )
    return connection.execute(
        """
        SELECT id, normalized_client_id, linked_user_id, linked_at, last_seen_at
        FROM client_identities
        WHERE normalized_client_id = ?
        """,
        (normalized_client_id,),
    ).fetchone()


def _replaceable_cases(
    connection, user_id: int | None, client_identity_id: int | None, linked_user_id: int | None
) -> Callable[[sqlite3.Row], bool]:
    """Return the check whether a case belongs to the uploader: the client itself, or the account with its clients."""
    account_id = user_id if user_id is not None else linked_user_id
    owned_client_ids = {client_identity_id} if client_identity_id is not None else set()
    if account_id is not None:
        owned_client_ids.update(
            int(row["id"])
            for row in connection.execute(
                "SELECT id FROM client_identities WHERE linked_user_id = ?", (int(account_id),)
            ).fetchall()
        )

    def _may_replace(row: sqlite3.Row) -> bool:
        owner_user_id, owner_client_id = row["created_by_user_id"], row["created_by_client_identity_id"]
        if owner_user_id is None and owner_client_id is None:
            return True
        return (account_id is not None and owner_user_id == account_id) or owner_client_id in owned_client_ids

    return _may_replace


def _is_upload_current(
    connection, upload_id: int, *, user_id: int | None, client_identity_id: int | None, linked_user_id: int | None
) -> bool:
    """Whether the uploader's cases still have the content of this upload, or a later upload changed them."""
    may_replace = _replaceable_cases(connection, user_id, client_identity_id, linked_user_id)
    rows = connection.execute(
        """
        SELECT tc.id, tc.created_by_user_id, tc.created_by_client_identity_id
        FROM upload_cases uc
        LEFT JOIN training_cases tc ON tc.case_id = uc.case_id
        WHERE uc.upload_id = ?
          AND tc.content_deleted_at IS NULL
          AND (tc.source_upload_id IS NULL OR tc.source_upload_id <> ?)
        """,
        (int(upload_id), int(upload_id)),
    ).fetchall()
    return not any(row["id"] is None or may_replace(row) for row in rows)


def _ingest_cases_from_upload(
    connection,
    *,
    user_id: int | None,
    client_identity_id: int | None,
    upload_id: int,
    parsed_cases: list[dict[str, Any]],
    linked_user_id: int | None = None,
) -> tuple[int, int, int]:
    """Index the cases of an upload and bring the reviewed cases up to date.

    The mod always sends its complete file, so most cases are already known. Unchanged ones keep their review,
    including a label an admin corrected. New content for a known caseId needs a new review when the chat or the
    approved verdict has changed. It is ignored when it comes from somebody else, who must not be able to
    replace a case they did not submit.

    Returns the number of new, already known and skipped (deleted by an admin) cases.
    """
    may_replace = _replaceable_cases(connection, user_id, client_identity_id, linked_user_id)
    now = _now_utc_iso()
    inserted = 0
    known = 0
    skipped_rejected = 0

    # A file may repeat a caseId. The last version wins, as it does across uploads.
    latest_by_case_id = {_case_id(payload): payload for payload in parsed_cases}
    for batch in _batches(list(latest_by_case_id.items()), _CASE_BATCH_SIZE):
        rows_by_case_id = _lock_training_cases(connection, [case_id for case_id, _ in batch])
        encoded = {case_id: _json_dumps(payload) for case_id, payload in batch}
        # Load only content that can be equal. Otherwise a small upload could load 200 very large cases.
        stored_payloads = _stored_payloads(
            connection,
            [int(row["id"]) for case_id, row in rows_by_case_id.items() if row["payload_length"] == len(encoded[case_id])],
        )
        accepted: dict[str, dict[str, Any]] = {}
        new_rows: list[tuple[Any, ...]] = []
        changed: list[tuple[sqlite3.Row, dict[str, Any]]] = []
        unchanged_ids: list[int] = []
        for case_id, payload in batch:
            existing = rows_by_case_id.get(case_id)
            if existing is not None and _is_tombstoned_case(existing):
                skipped_rejected += 1
                continue
            accepted[case_id] = payload
            label, outcome, tags = _extract_case_fields(payload)
            payload_json = encoded[case_id]
            if existing is None:
                new_rows.append(
                    (
                        case_id,
                        now,
                        now,
                        user_id,
                        client_identity_id,
                        upload_id,
                        "submitted",
                        label,
                        outcome,
                        _json_dumps(tags),
                        payload_json,
                    )
                )
                continue
            known += 1
            if not may_replace(existing):
                continue
            if stored_payloads.get(int(existing["id"])) == payload_json:
                unchanged_ids.append(int(existing["id"]))
            else:
                changed.append((existing, payload))

        _upsert_upload_case_entries(connection, int(upload_id), list(accepted.values()))
        inserted += len(new_rows)
        connection.executemany(
            """
            INSERT INTO training_cases (
                case_id,
                created_at,
                updated_at,
                created_by_user_id,
                created_by_client_identity_id,
                source_upload_id,
                status,
                label,
                outcome,
                tag_ids_json,
                payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            new_rows,
        )
        for changed_batch in _batches(changed, _CASE_CONTENT_BATCH_SIZE):
            _replace_case_content(connection, changed_batch, updated_at=now, source_upload_id=upload_id)
        if unchanged_ids:
            connection.execute(
                f"""
                UPDATE training_cases SET source_upload_id = ?
                WHERE id IN ({", ".join("?" for _ in unchanged_ids)})
                """,
                (upload_id, *unchanged_ids),
            )

    return inserted, known, skipped_rejected


def _replace_case_content(
    connection, new_versions: list[tuple[sqlite3.Row, dict[str, Any]]], *, updated_at: str, source_upload_id: int
) -> None:
    """Store new versions of locked cases. The caller limits their number, because old versions are loaded too."""
    # A case that waits for its review with the same label stays that way, whatever its old content was.
    reviewed = [
        int(case["id"])
        for case, payload in new_versions
        if str(case["status"]) != "submitted" or str(case["label"]) != _extract_case_fields(payload)[0]
    ]
    stored_payloads = _stored_payloads(connection, reviewed)
    rows = []
    for case, payload in new_versions:
        label, outcome, tags = _extract_case_fields(payload)
        status = "submitted"
        if int(case["id"]) in stored_payloads:
            status, label = _review_of_new_version(case, stored_payloads[int(case["id"])], payload)
        rows.append(
            (
                updated_at,
                status,
                label,
                outcome,
                _json_dumps(tags),
                source_upload_id,
                _json_dumps(payload),
                int(case["id"]),
            )
        )
    connection.executemany(
        """
        UPDATE training_cases
        SET updated_at = ?, status = ?, label = ?, outcome = ?, tag_ids_json = ?, source_upload_id = ?, payload_json = ?
        WHERE id = ?
        """,
        rows,
    )


def _lock_training_cases(connection, case_ids: list[str]) -> dict[str, sqlite3.Row]:
    """Read cases and keep others from changing them until the transaction ends.

    The IDs are resolved without a lock first. Locking a caseId that does not exist yet would block the gap
    where other uploads insert theirs, and end in deadlocks.
    """
    ids = [
        int(row["id"])
        for row in connection.execute(
            f"SELECT id FROM training_cases WHERE case_id IN ({', '.join('?' for _ in case_ids)})", tuple(case_ids)
        ).fetchall()
    ]
    if not ids:
        return {}
    rows = connection.execute(
        f"""
        SELECT id, case_id, created_at, content_deleted_at, created_by_user_id, created_by_client_identity_id,
               source_upload_id, status, label, LENGTH(payload_json) AS payload_length
        FROM training_cases
        WHERE id IN ({", ".join("?" for _ in ids)})
        ORDER BY id
        FOR UPDATE
        """,
        tuple(ids),
    ).fetchall()
    return {str(row["case_id"]): row for row in rows}


def _stored_payloads(connection, row_ids: list[int]) -> dict[int, str]:
    if not row_ids:
        return {}
    rows = connection.execute(
        f"SELECT id, payload_json FROM training_cases WHERE id IN ({', '.join('?' for _ in row_ids)})", tuple(row_ids)
    ).fetchall()
    return {int(row["id"]): str(row["payload_json"]) for row in rows}


def _batches(values: list[Any], size: int) -> list[list[Any]]:
    return [values[start : start + size] for start in range(0, len(values), max(1, int(size)))]


def _is_tombstoned_case(row: sqlite3.Row) -> bool:
    """Rejected cases whose content was deleted keep their caseId blocked."""
    return bool(row["content_deleted_at"])


def _upsert_upload_case_entries(
    connection,
    upload_id: int,
    parsed_cases: list[dict[str, Any]],
) -> None:
    """Remember what an upload contained. The last entry wins when a caseId occurs more than once."""
    latest_by_case_id = {_case_id(payload): payload for payload in parsed_cases}
    for batch in _batches(list(latest_by_case_id.items()), _CASE_BATCH_SIZE):
        case_ids = [case_id for case_id, _ in batch]
        connection.execute(
            f"DELETE FROM upload_cases WHERE upload_id = ? AND case_id IN ({', '.join('?' for _ in case_ids)})",
            (int(upload_id), *case_ids),
        )
        rows = []
        for case_id, payload in batch:
            label, outcome, tags = _extract_case_fields(payload)
            rows.append((int(upload_id), case_id, label, outcome, _json_dumps(tags), _json_dumps(payload)))
        connection.executemany(
            """
            INSERT INTO upload_cases (upload_id, case_id, label, outcome, tag_ids_json, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )


def _global_stats(database_path: Path) -> dict[str, int]:
    with sqlite3.connect(database_path) as connection:
        users = int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        uploads = int(connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0])
    return {"users": users, "uploads": uploads}


def _user_upload_summary(database_path: Path, user_id: int, recent: int = 5) -> dict[str, Any]:
    """Totals and the latest uploads of one user, for pages that do not list all of them."""
    owned = """
        up.user_id = ?
        OR up.client_identity_id IN (SELECT id FROM client_identities WHERE linked_user_id = ?)
    """
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        totals = connection.execute(
            f"""
            SELECT
                COUNT(*) AS upload_count,
                COALESCE(SUM(CASE WHEN LOWER(up.status) = 'accepted' THEN up.case_count ELSE 0 END), 0) AS accepted_case_count
            FROM uploads up
            WHERE {owned}
            """,
            (int(user_id), int(user_id)),
        ).fetchone()
        rows = connection.execute(
            f"""
            SELECT up.id, up.created_at, up.original_file_name, up.case_count, up.status
            FROM uploads up
            WHERE {owned}
            ORDER BY up.created_at DESC, up.id DESC
            LIMIT ?
            """,
            (int(user_id), int(user_id), int(recent)),
        ).fetchall()
    return {
        "upload_count": int(totals["upload_count"]),
        "accepted_case_count": int(totals["accepted_case_count"]),
        "recent_uploads": [dict(row) for row in rows],
    }


def _user_uploads(database_path: Path, user_id: int) -> list[sqlite3.Row]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """
            SELECT
                up.id,
                up.created_at,
                up.original_file_name,
                up.case_count,
                up.status,
                up.size_bytes,
                up.payload_sha256,
                up.duplicate_of_upload_id,
                ci.normalized_client_id
            FROM uploads up
            LEFT JOIN client_identities ci ON ci.id = up.client_identity_id
            WHERE
                up.user_id = ?
                OR up.client_identity_id IN (
                    SELECT id FROM client_identities WHERE linked_user_id = ?
                )
            ORDER BY up.created_at DESC, up.id DESC
            """,
            (user_id, user_id),
        ).fetchall()


def _parse_training_cases(payload_text: str) -> list[dict[str, Any]]:
    parsed_cases: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(_CASE_LINE_BREAK_RE.split(payload_text), start=1):
        line = raw_line.strip()
        if not line:
            continue

        if len(line) > CASE_MAX_LENGTH:
            raise _case_too_long(line_number)
        payload = _parse_case_json(line, line_number)
        if len(line) * _CASE_MAX_GROWTH > CASE_MAX_LENGTH and len(_json_dumps(payload)) > CASE_MAX_LENGTH:
            raise _case_too_long(line_number)
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail=f"Line {line_number} must be a JSON object.")
        if str(payload.get("format", "")).strip().lower() != TRAINING_FORMAT:
            raise HTTPException(status_code=400, detail=f"Line {line_number} has unsupported format.")

        schema_version = payload.get("schemaVersion")
        try:
            schema_version_int = int(schema_version)
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(status_code=400, detail=f"Line {line_number} has invalid schemaVersion.")
        if schema_version_int != TRAINING_SCHEMA_VERSION:
            raise HTTPException(status_code=400, detail=f"Line {line_number} has unsupported schemaVersion {schema_version_int}.")

        case_id = _case_id(payload)
        if not case_id:
            raise HTTPException(status_code=400, detail=f"Line {line_number} is missing caseId.")
        if len(case_id) > CASE_ID_MAX_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=f"Line {line_number} has a caseId longer than {CASE_ID_MAX_LENGTH} characters.",
            )
        if _replace_surrogates(case_id) != case_id:
            raise HTTPException(status_code=400, detail=f"Line {line_number} has a caseId with invalid characters.")

        parsed_cases.append(payload)

    if not parsed_cases:
        raise HTTPException(status_code=400, detail="No training cases found in payload.")
    return parsed_cases


def _case_too_long(line_number: int) -> HTTPException:
    return HTTPException(status_code=400, detail=f"Line {line_number} is longer than {CASE_MAX_LENGTH} characters.")


def _parse_case_json(line: str, line_number: int) -> Any:
    try:
        value = json.loads(line, parse_constant=_reject_json_constant, parse_float=_parse_finite_float)
        if line.count("[") + line.count("{") > _CASE_MAX_NESTING and _is_nested_deeper_than(value, _CASE_MAX_NESTING):
            raise RecursionError
        return value
    except json.JSONDecodeError as exception:
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: {exception.msg}") from exception
    except RecursionError as exception:
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: Nesting is too deep") from exception
    except ValueError as exception:
        # Non-finite constants, and integers beyond Python's digit limit.
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: Unsupported number") from exception


def _is_nested_deeper_than(value: Any, levels: int) -> bool:
    containers = [value]
    for _ in range(levels):
        containers = [
            child
            for container in containers
            for child in (container.values() if isinstance(container, dict) else container)
            if isinstance(child, (dict, list))
        ]
        if not containers:
            return False
    return True


def _reject_json_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _parse_finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} is out of range")
    return value


def _case_id(payload: dict[str, Any]) -> str:
    value = payload.get("caseId")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()


def _replace_surrogates(value: str) -> str:
    """Lone surrogates are legal in JSON escapes but cannot be encoded for the database."""
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _safe_file_name(file_name: str | None) -> str:
    name = Path(_replace_surrogates(file_name or "").replace("\x00", "").strip()).name
    if not name:
        return "training-cases-v2.jsonl"
    if len(name) <= FILE_NAME_MAX_LENGTH:
        return name
    suffix = Path(name).suffix[:16]
    return name[: FILE_NAME_MAX_LENGTH - len(suffix)] + suffix
