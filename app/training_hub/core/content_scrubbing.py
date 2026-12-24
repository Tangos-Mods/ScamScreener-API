from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..infra import db as sqlite3
from .common import _now_utc_iso
from .scrub_matching import count_plain_text_matches, find_regex_matches

logger = logging.getLogger(__name__)

CONTENT_SCRUB_MATCH_MODES = ("exact", "starts_with", "contains", "ends_with")
CONTENT_SCRUB_MATCH_MODE_LABELS = {
    "exact": "Exact",
    "starts_with": "Starts With",
    "contains": "Contains",
    "ends_with": "Ends With",
}
CONTENT_SCRUB_PATTERN_MAX_LENGTH = 256
CONTENT_SCRUB_MAX_RULES = 200
_CONTENT_SCRUB_PROTECTED_TOP_LEVEL_FIELDS = {"format", "schemaVersion", "caseId"}


@dataclass(frozen=True)
class _ContentScrubRule:
    id: int
    match_mode: str
    pattern_text: str
    use_regex: bool


def _normalize_content_scrub_rule_input(
    *,
    pattern_text: str,
    match_mode: str,
    use_regex: bool,
) -> tuple[str, str, bool]:
    normalized_pattern = str(pattern_text or "")
    if not normalized_pattern.strip():
        raise ValueError("Enter the text to look for.")
    if len(normalized_pattern) > CONTENT_SCRUB_PATTERN_MAX_LENGTH:
        raise ValueError(f"The text can have up to {CONTENT_SCRUB_PATTERN_MAX_LENGTH} characters.")
    if any(ord(char) < 32 and char not in "\t\r\n" for char in normalized_pattern):
        raise ValueError("The text has characters that cannot be used.")

    normalized_match_mode = str(match_mode or "").strip().lower()
    if normalized_match_mode not in CONTENT_SCRUB_MATCH_MODES:
        raise ValueError("Unsupported match mode.")

    normalized_use_regex = bool(use_regex)
    if normalized_use_regex:
        try:
            compiled = re.compile(normalized_pattern)
        except re.error as exc:
            raise ValueError(f"This is not a valid expression: {exc}.") from exc
        if compiled.search("") is not None:
            raise ValueError("This expression would match every text, even an empty one.")

    return normalized_pattern, normalized_match_mode, normalized_use_regex


def _admin_content_scrub_rules(database_path: Path | str) -> list[dict[str, Any]]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT
                id,
                created_at,
                updated_at,
                created_by_user_id,
                match_mode,
                pattern_text,
                use_regex,
                is_enabled,
                match_count
            FROM content_scrub_rules
            ORDER BY id ASC
            """
        ).fetchall()

    rules: list[dict[str, Any]] = []
    for row in rows:
        match_mode = str(row["match_mode"] or "").strip().lower()
        rules.append(
            {
                "id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
                "created_by_user_id": int(row["created_by_user_id"]) if row["created_by_user_id"] is not None else None,
                "match_mode": match_mode,
                "match_mode_label": CONTENT_SCRUB_MATCH_MODE_LABELS.get(match_mode, match_mode),
                "pattern_text": str(row["pattern_text"] or ""),
                "use_regex": int(row["use_regex"] or 0) == 1,
                "is_enabled": int(row["is_enabled"] or 0) == 1,
                "match_count": int(row["match_count"] or 0),
            }
        )
    return rules


def _create_content_scrub_rule(
    database_path: Path | str,
    *,
    actor_user_id: int,
    pattern_text: str,
    match_mode: str,
    use_regex: bool,
) -> dict[str, Any]:
    normalized_pattern, normalized_match_mode, normalized_use_regex = _normalize_content_scrub_rule_input(
        pattern_text=pattern_text,
        match_mode=match_mode,
        use_regex=use_regex,
    )
    now = _now_utc_iso()
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        count_row = connection.execute("SELECT COUNT(*) FROM content_scrub_rules").fetchone()
        existing_count = int(count_row[0] if count_row is not None else 0)
        if existing_count >= CONTENT_SCRUB_MAX_RULES:
            raise ValueError(f"You have reached the limit of {CONTENT_SCRUB_MAX_RULES} rules.")

        existing_rule = connection.execute(
            """
            SELECT id
            FROM content_scrub_rules
            WHERE match_mode = ? AND pattern_text = ? AND use_regex = ? AND is_enabled = 1
            """,
            (normalized_match_mode, normalized_pattern, 1 if normalized_use_regex else 0),
        ).fetchone()
        if existing_rule is not None:
            raise ValueError(f"Rule {int(existing_rule['id'])} already looks for this.")

        try:
            cursor = connection.execute(
                """
                INSERT INTO content_scrub_rules (
                    created_at,
                    updated_at,
                    created_by_user_id,
                    match_mode,
                    pattern_text,
                    use_regex,
                    match_count,
                    is_enabled
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 1)
                """,
                (
                    now,
                    now,
                    int(actor_user_id),
                    normalized_match_mode,
                    normalized_pattern,
                    1 if normalized_use_regex else 0,
                ),
            )
        except Exception as exception:
            if sqlite3.is_unique_violation(exception):
                # Another admin added it since the check above.
                raise ValueError("Another rule already looks for this.") from exception
            raise
        connection.commit()
        rule_id = int(cursor.lastrowid)

    return {
        "id": rule_id,
        "match_mode": normalized_match_mode,
        "pattern_text": normalized_pattern,
        "use_regex": normalized_use_regex,
    }


def _delete_content_scrub_rule(database_path: Path | str, rule_id: int) -> dict[str, Any] | None:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT id, match_mode, pattern_text, use_regex
            FROM content_scrub_rules
            WHERE id = ?
            """,
            (int(rule_id),),
        ).fetchone()
        if row is None:
            return None
        connection.execute("DELETE FROM content_scrub_rules WHERE id = ?", (int(rule_id),))
        connection.commit()

    return {
        "id": int(row["id"]),
        "match_mode": str(row["match_mode"] or ""),
        "pattern_text": str(row["pattern_text"] or ""),
        "use_regex": int(row["use_regex"] or 0) == 1,
    }


def _load_active_content_scrub_rules(database_path: Path | str) -> list[_ContentScrubRule]:
    with sqlite3.connect(database_path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """
            SELECT id, match_mode, pattern_text, use_regex
            FROM content_scrub_rules
            WHERE is_enabled = 1
            ORDER BY id ASC
            LIMIT ?
            """,
            (CONTENT_SCRUB_MAX_RULES,),
        ).fetchall()

    rules: list[_ContentScrubRule] = []
    for row in rows:
        pattern_text, match_mode, use_regex = _normalize_content_scrub_rule_input(
            pattern_text=str(row["pattern_text"] or ""),
            match_mode=str(row["match_mode"] or ""),
            use_regex=int(row["use_regex"] or 0) == 1,
        )
        rules.append(
            _ContentScrubRule(
                id=int(row["id"]),
                match_mode=match_mode,
                pattern_text=pattern_text,
                use_regex=use_regex,
            )
        )
    return rules


def _apply_content_scrub_rules_to_cases(
    database_path: Path | str,
    parsed_cases: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Split the cases into those without a match and those for the quarantine, and sum up the matches."""
    rules = _load_active_content_scrub_rules(database_path)
    plain_rules = [rule for rule in rules if not rule.use_regex]
    regex_rules = [rule for rule in rules if rule.use_regex]
    texts_by_case = [list(_scrubbable_texts(payload)) for payload in parsed_cases] if rules else []
    regex_matches: list[list[list[int]] | None] = [[] for _ in parsed_cases]
    if regex_rules:
        regex_matches = find_regex_matches(
            [(rule.match_mode, rule.pattern_text) for rule in regex_rules], texts_by_case
        )
        unchecked_cases = regex_matches.count(None)
        if unchecked_cases:
            logger.warning(
                "The regex scrub rules took too long for %s of %s cases of an upload. These cases go to quarantine.",
                unchecked_cases,
                len(parsed_cases),
            )

    accepted_cases: list[dict[str, Any]] = []
    quarantined_cases: list[dict[str, Any]] = []
    fields_scrubbed = 0
    per_rule_matches: Counter[int] = Counter()

    for case_index, payload in enumerate(parsed_cases):
        case_regex_matches = regex_matches[case_index]
        regex_texts, regex_counts = case_regex_matches or ([], [])
        matched_texts = set(regex_texts)
        for rule, match_count in zip(regex_rules, regex_counts):
            if match_count:
                per_rule_matches[rule.id] += match_count
        if plain_rules:
            for text_index, text in enumerate(texts_by_case[case_index]):
                for rule in plain_rules:
                    match_count = count_plain_text_matches(text, rule.pattern_text, rule.match_mode)
                    if match_count:
                        matched_texts.add(text_index)
                        per_rule_matches[rule.id] += match_count
        fields_scrubbed += len(matched_texts)
        if matched_texts or case_regex_matches is None:
            quarantined_cases.append(payload)
        else:
            accepted_cases.append(payload)

    return accepted_cases, quarantined_cases, {
        "rule_count": len(rules),
        "fields_scrubbed": fields_scrubbed,
        "replacements_removed": per_rule_matches.total(),
        "rule_matches": per_rule_matches,
    }


def _scrubbable_texts(payload: dict[str, Any]) -> Iterator[str]:
    """All texts of a case, apart from the fields that identify it."""
    pending: list[Any] = [
        value
        for key, value in payload.items()
        if not (key in _CONTENT_SCRUB_PROTECTED_TOP_LEVEL_FIELDS and isinstance(value, str))
    ]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            if value:
                yield value
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def _count_content_scrub_rule_matches(connection, rule_matches: dict[int, int]) -> None:
    """Add the matches of a stored upload to the counters. The fixed order keeps uploads from deadlocking."""
    for rule_id, match_count in sorted(rule_matches.items()):
        connection.execute(
            "UPDATE content_scrub_rules SET match_count = match_count + ? WHERE id = ?",
            (int(match_count), int(rule_id)),
        )


def _quarantine_storage_summary(quarantine_dir: Path | str) -> dict[str, int]:
    directory = Path(quarantine_dir)
    if not directory.exists() or not directory.is_dir():
        return {"file_count": 0, "case_count": 0, "size_bytes": 0}

    file_count = 0
    case_count = 0
    size_bytes = 0
    for file_path in sorted(directory.glob("*.jsonl")):
        if not file_path.is_file():
            continue
        file_count += 1
        try:
            size_bytes += int(file_path.stat().st_size)
        except OSError:
            continue
        try:
            with file_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        case_count += 1
        except OSError:
            continue

    return {"file_count": file_count, "case_count": case_count, "size_bytes": size_bytes}
