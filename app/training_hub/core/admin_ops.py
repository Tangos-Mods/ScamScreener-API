from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


from ..infra import db as sqlite3
from ..config.settings import TRAINING_FORMAT, TRAINING_SCHEMA_VERSION

from .common import _now_utc_iso


_ADMIN_CASE_DISPLAY_RE = re.compile(
    r"^(?:case[._-])?(?P<prefix>[0-9a-fA-F]{8})[0-9a-fA-F-]*?(?:[._-]review-(?P<review>\d+))$"
)
_SCAMSCREENER_USER_AGENT_RE = re.compile(r"^ScamScreener/(?P<mod>[^+\s]+)\+(?P<mc>[^\s]+)$", re.IGNORECASE)
_ADMIN_CASE_FILTER_TOKEN_RE = re.compile(r"(?i)\b(?P<key>status|label):(?P<value>[^\s]+)")
# The labels an admin can give a case.
CORRECTED_CASE_LABELS = frozenset({"safe", "risk"})
_ADMIN_CASE_SORT_COLUMNS = {
    "id": "c.id",
    "case_id": "LOWER(c.case_id)",
    "status": "c.status",
    "label": "LOWER(COALESCE(c.label, ''))",
    "outcome": "LOWER(COALESCE(c.outcome, ''))",
    "updated": "c.updated_at",
    "mod_version": "LOWER(COALESCE(up.user_agent, ''))",
}
_ADMIN_CASE_SORT_DEFAULT_BY = "updated"
_ADMIN_CASE_SORT_DEFAULT_DIR = "desc"

# How many entries the admin pages show.
ADMIN_CASE_LIST_LIMIT = 200
ADMIN_RUN_LIST_LIMIT = 50
ADMIN_AUDIT_LOG_LIST_LIMIT = 200

# What the case list shows of the chat of a waiting case.
_LISTED_MESSAGE_LIMIT = 3
_LISTED_MESSAGE_MAX_LENGTH = 200
# Cases of the mod are far smaller than this. Bigger ones would slow down the whole list.
_LISTED_CASE_MAX_LENGTH = 50_000
_LISTED_CASE_MAX_MESSAGES = 200


def _short_admin_case_id(case_id: str) -> str:
    candidate = str(case_id or "").strip()
    match = _ADMIN_CASE_DISPLAY_RE.match(candidate)
    if match is None:
        return candidate
    return f"{match.group('prefix')}-{match.group('review')}"


def _admin_case_mod_version(user_agent: str) -> str:
    normalized = str(user_agent or "").strip()
    match = _SCAMSCREENER_USER_AGENT_RE.match(normalized)
    if match is None:
        return "-"
    return f"{match.group('mod')} {match.group('mc')}"


def _parse_admin_case_filter(raw_filter: str) -> dict[str, str]:
    normalized_filter = str(raw_filter or "").strip()
    result = {
        "raw": normalized_filter,
        "status": "",
        "label": "",
        "text": "",
    }
    if not normalized_filter:
        return result

    extracted_keys: dict[str, str] = {}

    def _strip_token(match: re.Match[str]) -> str:
        extracted_keys[str(match.group("key") or "").strip().lower()] = str(match.group("value") or "").strip().lower()
        return " "

    remaining = _ADMIN_CASE_FILTER_TOKEN_RE.sub(_strip_token, normalized_filter)
    result["status"] = extracted_keys.get("status", "")
    result["label"] = extracted_keys.get("label", "")
    result["text"] = " ".join(remaining.split())
    return result


def _normalize_admin_case_sort(sort_by: str, sort_dir: str) -> tuple[str, str]:
    normalized_sort_by = str(sort_by or "").strip().lower()
    if normalized_sort_by not in _ADMIN_CASE_SORT_COLUMNS:
        normalized_sort_by = _ADMIN_CASE_SORT_DEFAULT_BY

    normalized_sort_dir = str(sort_dir or "").strip().lower()
    if normalized_sort_dir not in {"asc", "desc"}:
        normalized_sort_dir = _ADMIN_CASE_SORT_DEFAULT_DIR
    return normalized_sort_by, normalized_sort_dir


def _admin_users(database_path: Path) -> list[sqlite3.Row]:
    # Collect the uploads of each owner first. Joining them with OR reads all uploads again for every user.
    # UNION drops the second row of an upload that belongs to a user both directly and through a client.
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """
            SELECT
                u.id,
                u.username,
                u.email,
                u.is_admin,
                u.last_login_at,
                COALESCE(owned.upload_count, 0) AS upload_count,
                COALESCE(owned.case_count, 0) AS case_count
            FROM users u
            LEFT JOIN (
                SELECT owner_id, COUNT(*) AS upload_count, SUM(case_count) AS case_count
                FROM (
                    SELECT user_id AS owner_id, id, case_count
                    FROM uploads
                    WHERE user_id IS NOT NULL
                    UNION
                    SELECT ci.linked_user_id, up.id, up.case_count
                    FROM uploads up
                    JOIN client_identities ci ON ci.id = up.client_identity_id
                    WHERE ci.linked_user_id IS NOT NULL
                ) owned_uploads
                GROUP BY owner_id
            ) owned ON owned.owner_id = u.id
            ORDER BY u.created_at ASC, u.id ASC
            """
        ).fetchall()


def _admin_cases(
    database_path: Path,
    filter_query: str = "",
    sort_by: str = _ADMIN_CASE_SORT_DEFAULT_BY,
    sort_dir: str = _ADMIN_CASE_SORT_DEFAULT_DIR,
) -> tuple[list[dict[str, Any]], int]:
    """The cases to list and the number of all cases that match."""
    parsed_filter = _parse_admin_case_filter(filter_query)
    normalized_sort_by, normalized_sort_dir = _normalize_admin_case_sort(sort_by, sort_dir)
    conditions = ["c.content_deleted_at IS NULL"]
    params: list[Any] = []
    if parsed_filter["status"]:
        conditions.append("c.status = ?")
        params.append(parsed_filter["status"])
    if parsed_filter["label"]:
        conditions.append("LOWER(c.label) = ?")
        params.append(parsed_filter["label"])
    if parsed_filter["text"]:
        patterns = _case_text_search_patterns(parsed_filter["text"])
        conditions.append("(" + " OR ".join("LOWER(c.payload_json) LIKE ? ESCAPE '!'" for _ in patterns) + ")")
        params.extend(patterns)

    where_clause = " AND ".join(conditions)
    order_clause = f"{_ADMIN_CASE_SORT_COLUMNS[normalized_sort_by]} {normalized_sort_dir.upper()}, c.id {normalized_sort_dir.upper()}"
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            f"""
            SELECT
                c.id,
                c.case_id,
                c.updated_at,
                c.status,
                c.label,
                c.outcome,
                up.user_agent AS source_user_agent
            FROM training_cases c
            LEFT JOIN uploads up ON up.id = c.source_upload_id
            WHERE {where_clause}
            ORDER BY {order_clause}
            LIMIT {ADMIN_CASE_LIST_LIMIT}
            """,
            tuple(params),
        ).fetchall()
        total = len(rows)
        if total == ADMIN_CASE_LIST_LIMIT:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM training_cases c WHERE {where_clause}", tuple(params)
                ).fetchone()[0]
            )
        chats = _listed_chats(connection, [int(row["id"]) for row in rows if row["status"] == "submitted"])
    cases: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["chat"] = chats.get(int(row["id"]))
        item["display_case_id"] = _short_admin_case_id(str(row["case_id"] or ""))
        item["mod_version"] = _admin_case_mod_version(str(row["source_user_agent"] or ""))
        cases.append(item)
    return cases, total


def _listed_chats(connection, case_db_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Return the messages that decide about each case. Cases without a chat that fits into the list are missing."""
    if not case_db_ids:
        return {}
    rows = connection.execute(
        f"""
        SELECT id, payload_json FROM training_cases
        WHERE id IN ({", ".join("?" for _ in case_db_ids)}) AND LENGTH(payload_json) <= ?
        """,
        (*case_db_ids, _LISTED_CASE_MAX_LENGTH),
    ).fetchall()
    chats = {int(row["id"]): _listed_chat(_json_for_page(str(row["payload_json"]))) for row in rows}
    return {case_db_id: chat for case_db_id, chat in chats.items() if chat is not None}


def _listed_chat(payload: Any) -> dict[str, Any] | None:
    raw_messages = _nested_object(payload, "caseData").get("messages")
    if not isinstance(raw_messages, list) or len(raw_messages) > _LISTED_CASE_MAX_MESSAGES:
        return None
    context_stage = _nested_object(payload, "supervision", "contextStage")
    texts: dict[str, list[str]] = {}
    for message in _normalize_case_messages(
        raw_messages,
        signal_message_indices=_normalize_int_list(context_stage.get("signalMessageIndices")),
        context_message_indices=_normalize_int_list(context_stage.get("contextMessageIndices")),
        excluded_message_indices=_normalize_int_list(context_stage.get("excludedMessageIndices")),
    ):
        if message["text"]:
            # "signal" is always the last one
            tones = ["", *(classification["tone"] for classification in message["classifications"])]
            texts.setdefault(tones[-1], []).append(message["text"])
    listed = (texts.get("signal") or texts.get("context") or texts.get("") or [])[:_LISTED_MESSAGE_LIMIT]
    if not listed:
        return None
    return {
        "texts": [
            text if len(text) <= _LISTED_MESSAGE_MAX_LENGTH else text[: _LISTED_MESSAGE_MAX_LENGTH - 1] + "…"
            for text in listed
        ],
        "more": len(raw_messages) - len(listed),
    }


def _json_for_page(text: str) -> Any:
    """Read stored JSON for a page. None when it is not readable."""
    try:
        # A cut emoji is legal in JSON, but a page that contains one cannot be sent.
        return json.loads(json.dumps(json.loads(text), ensure_ascii=False).encode("utf-8", "replace"))
    except (ValueError, RecursionError):
        return None


def _nested_object(value: Any, *keys: str) -> dict[str, Any]:
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _case_text_search_patterns(text: str) -> list[str]:
    """Cases are stored as ASCII-only JSON, so the search text has to be escaped in the same way."""
    patterns: list[str] = []
    for variant in (text.lower(), text, text.upper()):
        escaped = json.dumps(variant, ensure_ascii=True)[1:-1].lower()
        for special in ("!", "%", "_"):
            escaped = escaped.replace(special, f"!{special}")
        pattern = f"%{escaped}%"
        if pattern not in patterns:
            patterns.append(pattern)
    return patterns


def _admin_case_detail(database_path: Path, case_db_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT
                c.id,
                c.case_id,
                c.created_at,
                c.updated_at,
                c.status,
                c.label,
                c.outcome,
                c.tag_ids_json,
                c.payload_json,
                c.content_deleted_at,
                COALESCE(u.username, ci.normalized_client_id, 'unknown') AS created_by,
                up.original_file_name AS source_file_name
            FROM training_cases c
            LEFT JOIN users u ON u.id = c.created_by_user_id
            LEFT JOIN client_identities ci ON ci.id = c.created_by_client_identity_id
            LEFT JOIN uploads up ON up.id = c.source_upload_id
            WHERE c.id = ?
            """,
            (case_db_id,),
        ).fetchone()

    if row is None or str(row["content_deleted_at"] or "").strip():
        return None

    payload_obj = _nested_object(_json_for_page(str(row["payload_json"])))

    case_data = _nested_object(payload_obj, "caseData")
    observed = _nested_object(payload_obj, "observedPipeline")
    context_stage = _nested_object(payload_obj, "supervision", "contextStage")

    signal_message_indices = _normalize_int_list(context_stage.get("signalMessageIndices", []))
    context_message_indices = _normalize_int_list(context_stage.get("contextMessageIndices", []))
    excluded_message_indices = _normalize_int_list(context_stage.get("excludedMessageIndices", []))

    messages = _normalize_case_messages(
        case_data.get("messages", []),
        signal_message_indices=signal_message_indices,
        context_message_indices=context_message_indices,
        excluded_message_indices=excluded_message_indices,
    )
    stage_results = _normalize_stage_results(observed.get("stageResults", []))
    signal_tags = _normalize_str_list(case_data.get("caseSignalTagIds", []))

    db_tags = _json_for_page(str(row["tag_ids_json"]))
    if isinstance(db_tags, list):
        for value in db_tags:
            normalized = str(value).strip()
            if normalized and normalized not in signal_tags:
                signal_tags.append(normalized)

    return {
        "id": int(row["id"]),
        "case_id": str(row["case_id"]),
        "display_case_id": _short_admin_case_id(str(row["case_id"])),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "status": str(row["status"]),
        "label": str(row["label"] or ""),
        "outcome": str(row["outcome"] or ""),
        "created_by": str(row["created_by"]),
        "source_file_name": str(row["source_file_name"] or "-"),
        "format": str(payload_obj.get("format", TRAINING_FORMAT)),
        "schema_version": str(payload_obj.get("schemaVersion", TRAINING_SCHEMA_VERSION)),
        "observed": {
            "outcome_at_capture": str(observed.get("outcomeAtCapture", "")),
            "score_at_capture": str(observed.get("scoreAtCapture", "")),
            "decided_by_stage_id": str(observed.get("decidedByStageId", "")),
        },
        "messages": messages,
        "stage_results": stage_results,
        "signal_tags": signal_tags,
        "context_stage": {
            "target_label": str(context_stage.get("targetLabel", "")),
            "signal_message_indices": signal_message_indices,
            "context_message_indices": context_message_indices,
            "excluded_message_indices": excluded_message_indices,
            "target_signal_tag_ids": _normalize_str_list(context_stage.get("targetSignalTagIds", [])),
        },
    }


def _normalize_case_messages(
    raw_messages: Any,
    *,
    signal_message_indices: list[int] | None = None,
    context_message_indices: list[int] | None = None,
    excluded_message_indices: list[int] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(raw_messages, list):
        return []

    signal_index_set = set(signal_message_indices or [])
    context_index_set = set(context_message_indices or [])
    excluded_index_set = set(excluded_message_indices or [])
    messages: list[dict[str, Any]] = []
    for index, item in enumerate(raw_messages):
        if isinstance(item, dict):
            index_value = item.get("index", item.get("messageIndex", index))
            role = (
                item.get("role")
                or item.get("sender")
                or item.get("author")
                or item.get("username")
                or item.get("source")
                or "message"
            )
            text_value = (
                item.get("text")
                or item.get("content")
                or item.get("message")
                or item.get("raw")
                or item.get("body")
                or ""
            )
        else:
            index_value = index
            role = "message"
            text_value = "" if item is None else str(item)

        normalized_index = _coerce_int(index_value)
        messages.append(
            {
                "index": str(index_value),
                "role": str(role).strip() or "message",
                "text": str(text_value).strip(),
                "classifications": _message_classifications(
                    normalized_index,
                    signal_message_indices=signal_index_set,
                    context_message_indices=context_index_set,
                    excluded_message_indices=excluded_index_set,
                ),
            }
        )
    return messages


def _normalize_stage_results(raw_results: Any) -> list[dict[str, str]]:
    if not isinstance(raw_results, list):
        return []

    normalized: list[dict[str, str]] = []
    for item in raw_results:
        if isinstance(item, dict):
            stage_id = item.get("stageId", item.get("id", ""))
            outcome = item.get("outcome", item.get("decision", ""))
            score = item.get("score", item.get("scoreAtStage", ""))
            reason = item.get("reason", item.get("note", ""))
            normalized.append(
                {
                    "stage_id": str(stage_id or ""),
                    "outcome": str(outcome or ""),
                    "score": "" if score is None else str(score),
                    "reason": str(reason or ""),
                }
            )
        else:
            normalized.append({"stage_id": "", "outcome": "", "score": "", "reason": str(item)})
    return normalized


def _normalize_int_list(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    out: list[int] = []
    for item in value:
        number = _coerce_int(item)
        # The mod counts its messages with 32 bits
        if number is not None and abs(number) < 2**31:
            out.append(number)
    return out


def _normalize_str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        normalized = str(item).strip()
        if normalized:
            out.append(normalized)
    return out


def _coerce_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _message_classifications(
    message_index: int | None,
    *,
    signal_message_indices: set[int],
    context_message_indices: set[int],
    excluded_message_indices: set[int],
) -> list[dict[str, str]]:
    if message_index is None:
        return []

    classifications: list[dict[str, str]] = []
    if message_index in excluded_message_indices:
        classifications.append({"label": "Excluded", "tone": "excluded"})
    if message_index in context_message_indices:
        classifications.append({"label": "Context", "tone": "context"})
    if message_index in signal_message_indices:
        classifications.append({"label": "Signal", "tone": "signal"})
    return classifications


def _row_count(database_path: Path, table: str) -> int:
    """Number of all entries, for the lists that only show the newest."""
    with sqlite3.connect(database_path) as connection:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _admin_runs(database_path: Path, limit: int = ADMIN_RUN_LIST_LIMIT) -> list[sqlite3.Row]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """
            SELECT
                tr.id,
                tr.created_at,
                tr.status,
                tr.upload_count,
                tr.case_count,
                tr.output_log,
                COALESCE(u.username, 'unknown') AS started_by
            FROM training_runs tr
            LEFT JOIN users u ON u.id = tr.started_by_user_id
            ORDER BY tr.created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()


def _delete_training_case(database_path: Path, case_db_id: int) -> dict[str, Any] | None:
    def _delete(connection) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT id, case_id FROM training_cases WHERE id = ? FOR UPDATE",
            (case_db_id,),
        ).fetchone()
        if row is None:
            return None

        connection.execute("DELETE FROM training_cases WHERE id = ?", (case_db_id,))
        case_id = str(row["case_id"])
        upload_ids = [
            int(upload["upload_id"])
            for upload in connection.execute(
                "SELECT upload_id FROM upload_cases WHERE case_id = ? ORDER BY upload_id", (case_id,)
            ).fetchall()
        ]
        connection.execute("DELETE FROM upload_cases WHERE case_id = ?", (case_id,))
        for upload_id in upload_ids:
            # The stored file still has the case. A count of 0 keeps the backfill from indexing it again.
            connection.execute(
                """
                UPDATE uploads SET case_count = 0
                WHERE id = ? AND NOT EXISTS (SELECT 1 FROM upload_cases uc WHERE uc.upload_id = uploads.id)
                """,
                (upload_id,),
            )
        return {"id": int(row["id"]), "case_id": str(row["case_id"])}

    return sqlite3.run_in_transaction(database_path, _delete)


def _update_training_case_status(
    database_path: Path,
    case_db_id: int,
    *,
    status: str,
) -> dict[str, Any] | None:
    normalized_status = str(status or "").strip().lower()
    if normalized_status not in {"approved", "rejected"}:
        raise ValueError(f"Unsupported case status: {status}")

    def _update(connection) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT id, case_id, status FROM training_cases WHERE id = ? AND content_deleted_at IS NULL FOR UPDATE",
            (case_db_id,),
        ).fetchone()
        if row is None:
            return None

        current_status = str(row["status"] or "").strip().lower()
        case_id = str(row["case_id"])
        if current_status == normalized_status:
            return {
                "id": int(row["id"]),
                "case_id": case_id,
                "status": current_status,
                "changed": False,
                "notice": f"Case {_short_admin_case_id(case_id)} is already {normalized_status}.",
            }

        if current_status != "submitted":
            return {
                "id": int(row["id"]),
                "case_id": case_id,
                "status": current_status,
                "changed": False,
                "error": f"Only submitted cases can be marked as {normalized_status}.",
                "status_code": 409,
            }

        connection.execute(
            "UPDATE training_cases SET status = ?, updated_at = ? WHERE id = ?",
            (normalized_status, _now_utc_iso(), case_db_id),
        )
        return {
            "id": int(row["id"]),
            "case_id": case_id,
            "status": normalized_status,
            "changed": True,
            "notice": f"{normalized_status.capitalize()} case {_short_admin_case_id(case_id)}.",
        }

    return sqlite3.run_in_transaction(database_path, _update)


def _approve_training_cases(database_path: Path, listed: dict[int, str]) -> tuple[list[int], int]:
    """Approve waiting cases together. Return the approved ones and the number of those that were left out.

    ``listed`` has the date of the last update that the list showed for each case. A case with a later one may
    have another chat by now, so nobody has judged it yet. It is left out, like those that somebody rejected or
    deleted in the meantime.
    """

    def _approve(connection) -> tuple[list[int], int]:
        rows = connection.execute(
            f"""
            SELECT id, status, updated_at FROM training_cases
            WHERE id IN ({", ".join("?" for _ in listed)})
            ORDER BY id
            FOR UPDATE
            """,
            tuple(listed),
        ).fetchall()
        waiting = [
            int(row["id"])
            for row in rows
            if row["status"] == "submitted" and str(row["updated_at"]) == listed[int(row["id"])]
        ]
        if waiting:
            connection.execute(
                f"""
                UPDATE training_cases SET status = 'approved', updated_at = ?
                WHERE id IN ({", ".join("?" for _ in waiting)})
                """,
                (_now_utc_iso(), *waiting),
            )
        already_approved = sum(row["status"] == "approved" for row in rows)
        return waiting, len(listed) - len(waiting) - already_approved

    return sqlite3.run_in_transaction(database_path, _approve)


def _update_training_case_label(
    database_path: Path,
    case_db_id: int,
    *,
    label: str,
) -> dict[str, Any] | None:
    normalized_label = str(label or "").strip().lower()
    if normalized_label not in CORRECTED_CASE_LABELS:
        raise ValueError(f"Unsupported case label: {label}")

    def _update(connection) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT id, case_id, label FROM training_cases WHERE id = ? AND content_deleted_at IS NULL FOR UPDATE",
            (case_db_id,),
        ).fetchone()
        if row is None:
            return None

        current_label = str(row["label"] or "").strip().lower()
        case_id = str(row["case_id"])
        if current_label == normalized_label:
            return {
                "id": int(row["id"]),
                "case_id": case_id,
                "label": current_label,
                "changed": False,
                "notice": f"Case {_short_admin_case_id(case_id)} is already marked as {normalized_label}.",
            }

        connection.execute(
            "UPDATE training_cases SET label = ?, updated_at = ? WHERE id = ?",
            (normalized_label, _now_utc_iso(), case_db_id),
        )
        return {
            "id": int(row["id"]),
            "case_id": case_id,
            "label": normalized_label,
            "changed": True,
            "notice": f"Marked case {_short_admin_case_id(case_id)} as {normalized_label}.",
        }

    return sqlite3.run_in_transaction(database_path, _update)


def _delete_rejected_training_case_content(database_path: Path) -> dict[str, Any]:
    def _delete(connection) -> list[str]:
        rows = connection.execute(
            """
            SELECT id, case_id
            FROM training_cases
            WHERE status = 'rejected' AND content_deleted_at IS NULL
            ORDER BY updated_at ASC, id ASC
            FOR UPDATE
            """
        ).fetchall()
        _clear_case_content(connection, rows)
        return [str(row["case_id"]) for row in rows]

    case_ids = sqlite3.run_in_transaction(database_path, _delete)
    return {"deleted_cases": len(case_ids), "case_ids": case_ids}


def _clear_restored_case_content(database_path: Path) -> int:
    """Delete content again that a release before this one brought back when it deleted another upload."""

    def _delete(connection) -> int:
        rows = connection.execute(
            """
            SELECT tc.id, tc.case_id
            FROM training_cases tc
            WHERE tc.content_deleted_at IS NOT NULL
              AND (
                  tc.status <> 'rejected'
                  OR tc.payload_json <> '{}'
                  OR EXISTS (SELECT 1 FROM upload_cases uc WHERE uc.case_id = tc.case_id)
              )
            ORDER BY tc.id ASC
            FOR UPDATE
            """
        ).fetchall()
        _clear_case_content(connection, rows)
        return len(rows)

    return sqlite3.run_in_transaction(database_path, _delete)


def _clear_case_content(connection, rows: list[Any]) -> None:
    """Leave only the ID and the date of cases, which blocks the return of their content."""
    deleted_at = _now_utc_iso()
    for start in range(0, len(rows), 200):
        batch = rows[start : start + 200]
        placeholders = ", ".join("?" for _ in batch)
        connection.execute(
            f"""
            UPDATE training_cases
            SET
                status = 'rejected',
                updated_at = ?,
                created_by_user_id = NULL,
                created_by_client_identity_id = NULL,
                source_upload_id = NULL,
                label = '',
                outcome = '',
                tag_ids_json = '[]',
                payload_json = '{{}}',
                content_deleted_at = ?
            WHERE id IN ({placeholders})
            """,
            (deleted_at, deleted_at, *(int(row["id"]) for row in batch)),
        )
        connection.execute(
            f"DELETE FROM upload_cases WHERE case_id IN ({placeholders})",
            tuple(str(row["case_id"]) for row in batch),
        )


def _create_audit_log(
    database_path: Path,
    actor_user_id: int | None,
    action: str,
    target_type: str = "",
    target_id: int | None = None,
    details: str = "",
    source_ip: str = "",
    user_agent: str = "",
) -> None:
    with sqlite3.connect(database_path) as connection:
        _insert_audit_log(
            connection,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            details=details,
            source_ip=source_ip,
            user_agent=user_agent,
        )
        connection.commit()


def _insert_audit_log(
    connection,
    *,
    actor_user_id: int | None,
    action: str,
    target_type: str = "",
    target_id: int | None = None,
    details: str = "",
    source_ip: str = "",
    user_agent: str = "",
) -> None:
    """Write an audit entry inside the caller's transaction."""
    connection.execute(
        """
        INSERT INTO audit_logs (created_at, actor_user_id, action, target_type, target_id, details, source_ip, user_agent)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _now_utc_iso(),
            int(actor_user_id) if actor_user_id is not None else None,
            (action or "").strip() or "unknown.action",
            (target_type or "").strip(),
            target_id,
            (details or "").strip(),
            (source_ip or "").strip()[:80],
            (user_agent or "").strip()[:300],
        ),
    )


def _admin_audit_logs(database_path: Path, limit: int = ADMIN_AUDIT_LOG_LIST_LIMIT) -> list[sqlite3.Row]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            """
            SELECT
                a.id,
                a.created_at,
                a.action,
                a.target_type,
                a.target_id,
                a.details,
                a.source_ip,
                a.user_agent,
                COALESCE(u.username, 'unknown') AS actor_username
            FROM audit_logs a
            LEFT JOIN users u ON u.id = a.actor_user_id
            ORDER BY a.created_at DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
