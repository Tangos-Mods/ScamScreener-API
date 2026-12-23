from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from ..infra import db as sqlite3
from ..config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TRAINING_FORMAT, TRAINING_SCHEMA_VERSION, TrainingHubSettings

from .common import _now_utc_iso

CLIENT_ID_MAX_LENGTH = 128
CASE_ID_MAX_LENGTH = 128
_CASE_LABEL_MAX_LENGTH = 128
_CASE_OUTCOME_MAX_LENGTH = 64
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
        owner_row = connection.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(size_bytes), 0), COALESCE(SUM(case_count), 0)
            FROM uploads
            WHERE status IN ('accepted', 'quarantined') AND {owner_column} = ? AND created_at >= ? AND created_at < ?
            """,
            (owner_id, day_start, day_end),
        ).fetchone()
        if int(owner_row[0]) + 1 > settings.max_uploads_per_day_per_user:
            return f"Daily upload count limit reached for {owner_label}."
        if int(owner_row[1]) + int(new_size_bytes) > settings.max_upload_bytes_per_day_per_user:
            return f"Daily upload size limit reached for {owner_label}."
        if int(owner_row[2]) + int(new_case_count) > settings.max_upload_cases_per_day_per_user:
            return f"Daily case-count limit reached for {owner_label}."

    normalized_ip = (source_ip or "").strip()
    if normalized_ip:
        ip_row = connection.execute(
            """
            SELECT COUNT(*)
            FROM uploads
            WHERE status IN ('accepted', 'quarantined') AND source_ip = ? AND created_at >= ? AND created_at < ?
            """,
            (normalized_ip, day_start, day_end),
        ).fetchone()
        if int(ip_row[0]) + 1 > settings.max_uploads_per_day_per_ip:
            return "Daily upload count limit reached for your IP."

    global_row = connection.execute(
        "SELECT COALESCE(SUM(size_bytes), 0) FROM uploads WHERE status IN ('accepted', 'quarantined')"
    ).fetchone()
    if int(global_row[0]) + int(new_size_bytes) > settings.global_upload_storage_cap_bytes:
        return "Global upload storage capacity reached."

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


def _ingest_cases_from_upload(
    connection,
    *,
    user_id: int | None,
    client_identity_id: int | None,
    upload_id: int,
    parsed_cases: list[dict[str, Any]],
) -> tuple[int, int, int]:
    inserted_ids: set[int] = set()
    updated_ids: set[int] = set()
    skipped_rejected = 0
    now = _now_utc_iso()
    # A file may repeat a caseId. The last version wins, as it does across uploads.
    latest_by_case_id = {_case_id(payload): payload for payload in parsed_cases}
    for case_id, payload in latest_by_case_id.items():
        existing = connection.execute(
            "SELECT id, status, content_deleted_at FROM training_cases WHERE case_id = ?",
            (case_id,),
        ).fetchone()
        if existing is not None and _is_tombstoned_case(existing):
            skipped_rejected += 1
            continue

        _upsert_upload_case_entries(connection, int(upload_id), [payload])
        label, outcome, tags = _extract_case_fields(payload)
        if existing is None:
            cursor = connection.execute(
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
                    _json_dumps(payload),
                ),
            )
            inserted_ids.add(cursor.lastrowid)
            continue

        connection.execute(
            """
            UPDATE training_cases
            SET updated_at = ?, label = ?, outcome = ?, tag_ids_json = ?, source_upload_id = ?, payload_json = ?
            WHERE id = ?
            """,
            (now, label, outcome, _json_dumps(tags), upload_id, _json_dumps(payload), int(existing["id"])),
        )
        updated_ids.add(int(existing["id"]))
    return len(inserted_ids), len(updated_ids - inserted_ids), skipped_rejected


def _is_tombstoned_case(row: sqlite3.Row) -> bool:
    """Rejected cases whose content was deleted keep their caseId blocked."""
    return str(row["status"] or "").strip().lower() == "rejected" and bool(str(row["content_deleted_at"] or "").strip())


def _upsert_upload_case_entries(
    connection,
    upload_id: int,
    parsed_cases: list[dict[str, Any]],
) -> None:
    for payload in parsed_cases:
        case_id = _case_id(payload)
        label, outcome, tags = _extract_case_fields(payload)
        existing = connection.execute(
            "SELECT id FROM upload_cases WHERE upload_id = ? AND case_id = ?",
            (int(upload_id), case_id),
        ).fetchone()
        if existing is None:
            connection.execute(
                """
                INSERT INTO upload_cases (
                    upload_id,
                    case_id,
                    label,
                    outcome,
                    tag_ids_json,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(upload_id),
                    case_id,
                    label,
                    outcome,
                    _json_dumps(tags),
                    _json_dumps(payload),
                ),
            )
            continue

        connection.execute(
            """
            UPDATE upload_cases
            SET label = ?, outcome = ?, tag_ids_json = ?, payload_json = ?
            WHERE id = ?
            """,
            (
                label,
                outcome,
                _json_dumps(tags),
                _json_dumps(payload),
                int(existing["id"]),
            ),
        )


def _global_stats(database_path: Path) -> dict[str, int]:
    with sqlite3.connect(database_path) as connection:
        users = int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        uploads = int(connection.execute("SELECT COUNT(*) FROM uploads").fetchone()[0])
    return {"users": users, "uploads": uploads}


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


def _user_owned_upload_ids(connection, user_id: int) -> list[int]:
    rows = connection.execute(
        """
        SELECT up.id
        FROM uploads up
        WHERE
            up.user_id = ?
            OR up.client_identity_id IN (
                SELECT id FROM client_identities WHERE linked_user_id = ?
            )
        ORDER BY up.created_at ASC, up.id ASC
        """,
        (int(user_id), int(user_id)),
    ).fetchall()
    ids: list[int] = []
    for row in rows:
        try:
            ids.append(int(row["id"]))
            continue
        except (TypeError, ValueError, KeyError, IndexError):
            pass
        try:
            ids.append(int(row[0]))
        except (TypeError, ValueError, IndexError):
            continue
    return ids


def _parse_training_cases(payload_text: str) -> list[dict[str, Any]]:
    parsed_cases: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(_CASE_LINE_BREAK_RE.split(payload_text), start=1):
        line = raw_line.strip()
        if not line:
            continue

        payload = _parse_case_json(line, line_number)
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


def _parse_case_json(line: str, line_number: int) -> Any:
    try:
        return json.loads(line, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exception:
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: {exception.msg}") from exception
    except RecursionError as exception:
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: Nesting is too deep") from exception
    except ValueError as exception:
        # Non-finite constants, and integers beyond Python's digit limit.
        raise HTTPException(status_code=400, detail=f"Invalid JSON on line {line_number}: Unsupported number") from exception


def _reject_json_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def _case_id(payload: dict[str, Any]) -> str:
    value = payload.get("caseId")
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()


def _replace_surrogates(value: str) -> str:
    """Lone surrogates are legal in JSON escapes but cannot be encoded for the database."""
    return value.encode("utf-8", errors="replace").decode("utf-8")


def _write_payload(target_path: Path, payload: bytes) -> None:
    """Store content-addressed bytes. Safe when several uploads write the same file at once."""
    try:
        if target_path.stat().st_size == len(payload):
            return
    except FileNotFoundError:
        pass
    temp_path = target_path.with_name(f".{target_path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temp_path.write_bytes(payload)
        temp_path.replace(target_path)
    finally:
        temp_path.unlink(missing_ok=True)


def _safe_file_name(file_name: str | None) -> str:
    name = Path(_replace_surrogates(file_name or "").replace("\x00", "").strip()).name
    return name or "training-cases-v2.jsonl"
