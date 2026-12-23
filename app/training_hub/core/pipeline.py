from __future__ import annotations

import logging
import secrets
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

from ..infra import db as sqlite3
from ..config.settings import TrainingHubSettings

from .account_ops import _backfill_upload_case_index
from .admin_ops import _clear_restored_case_content
from .common import _now_utc_iso
from .training_data import _CASE_CONTENT_BATCH_SIZE, _batches, _corrected_label, _json_dumps, _load_case

logger = logging.getLogger(__name__)


def _run_training_pipeline(settings: TrainingHubSettings, started_by_user_id: int) -> dict[str, Any]:
    """Write one file with the current version of every approved case."""
    included_uploads: set[int] = set()
    included_cases = 0

    _backfill_upload_case_index(settings)
    _clear_restored_case_content(settings.database_path)
    with sqlite3.connect(settings.database_path) as connection:
        connection.row_factory = sqlite3.Row
        if connection.execute("SELECT id FROM uploads WHERE status = 'accepted' LIMIT 1").fetchone() is None:
            return {"status": "failed", "message": "No accepted uploads available for training.", "run_id": None, "output_log": ""}

        bundle_timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bundle_path = settings.bundles_dir / f"training-bundle-{bundle_timestamp}-{secrets.token_hex(4)}.jsonl"
        partial_path = bundle_path.with_name(f".{bundle_path.name}.tmp")
        try:
            with partial_path.open("w", encoding="utf-8", newline="\n") as target:
                for source_upload_id, case_json in _training_cases_for_bundle(connection):
                    if included_cases > 0:
                        target.write("\n")
                    target.write(case_json)
                    included_cases += 1
                    if source_upload_id is not None:
                        included_uploads.add(source_upload_id)
            if included_cases > 0:
                partial_path.replace(bundle_path)
        finally:
            partial_path.unlink(missing_ok=True)

    if included_cases == 0:
        return {
            "status": "failed",
            "message": "No approved cases available for training. Approve cases on their pages first.",
            "run_id": None,
            "output_log": "",
        }

    status = "prepared"
    output_log = f"Prepared training bundle with {len(included_uploads)} source files and {included_cases} cases at {bundle_path}."

    output_log = output_log.strip()
    if len(output_log) > 20_000:
        output_log = output_log[:20_000] + "\n... (truncated)"

    with sqlite3.connect(settings.database_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO training_runs (
                created_at,
                started_by_user_id,
                upload_count,
                case_count,
                status,
                command,
                bundle_path,
                output_log
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_utc_iso(),
                started_by_user_id,
                len(included_uploads),
                included_cases,
                status,
                "",
                str(bundle_path),
                output_log,
            ),
        )
        run_id = int(cursor.lastrowid)
        connection.commit()

    if status == "failed":
        return {
            "status": "failed",
            "message": "Bundle creation failed. Check Training Runs log.",
            "run_id": run_id,
            "output_log": output_log,
        }
    return {
        "status": "prepared",
        "message": "Training bundle built successfully.",
        "run_id": run_id,
        "output_log": output_log,
    }


# Only what an admin has approved. Rejected cases and those that nobody has reviewed yet stay out.
_USED_FOR_TRAINING = "tc.status = 'approved' AND tc.content_deleted_at IS NULL"


def _training_cases_for_bundle(connection) -> Iterator[tuple[int | None, str]]:
    """Return the source upload and the JSON of every case for training, each case once.

    The reviewed cases count, not the uploaded files. Those still have deleted cases and older versions, and
    what somebody else sent under the same caseId. A case needs an upload that has not expired yet.
    """
    rows = connection.execute(
        f"""
        SELECT DISTINCT tc.id
        FROM training_cases tc
        JOIN upload_cases uc ON uc.case_id = tc.case_id
        JOIN uploads up ON up.id = uc.upload_id
        WHERE {_USED_FOR_TRAINING} AND up.status = 'accepted'
        ORDER BY tc.id ASC
        """
    ).fetchall()
    for batch in _batches([int(row["id"]) for row in rows], _CASE_CONTENT_BATCH_SIZE):
        cases = connection.execute(
            f"""
            SELECT tc.id, tc.case_id, tc.label, tc.source_upload_id, tc.payload_json
            FROM training_cases tc
            WHERE tc.id IN ({", ".join("?" for _ in batch)}) AND {_USED_FOR_TRAINING}
            ORDER BY tc.id ASC
            """,
            tuple(batch),
        ).fetchall()
        for case in cases:
            payload = _load_case(str(case["payload_json"]))
            if not payload:
                logger.warning("Case %s is not part of the training bundle, its content cannot be read.", case["id"])
                continue
            corrected = _corrected_label(str(case["label"]), payload)
            case_json = _json_dumps(_with_corrected_label(payload, corrected)) if corrected else str(case["payload_json"])
            yield case["source_upload_id"], case_json


def _with_corrected_label(payload: dict[str, Any], label: str) -> dict[str, Any]:
    """Apply the label of an admin, and drop what the mod had derived from the old one.

    The mod sets the target label to the verdict of the player, and the calibration hints raise or lower the
    weight of a rule because of it. The admin has only judged the case and not the rules, so no new hints are
    made up.
    """
    case_data = payload.get("caseData")
    changed = {**payload, "caseData": {**(case_data if isinstance(case_data, dict) else {}), "label": label}}
    supervision = payload.get("supervision")
    if isinstance(supervision, dict):
        supervision = {**supervision}
        if isinstance(supervision.get("contextStage"), dict):
            supervision["contextStage"] = {**supervision["contextStage"], "targetLabel": label}
        if "fixedStageCalibrations" in supervision:
            supervision["fixedStageCalibrations"] = []
        changed["supervision"] = supervision
    return changed
