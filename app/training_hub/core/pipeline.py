from __future__ import annotations

import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..infra import db as sqlite3
from ..config.settings import TrainingHubSettings

from .account_ops import _backfill_upload_case_index
from .admin_ops import _clear_restored_case_content
from .common import _now_utc_iso


def _run_training_pipeline(
    settings: TrainingHubSettings,
    started_by_user_id: int,
    bundle_override_path: Path | None = None,
) -> dict[str, Any]:
    included_uploads = 0
    included_cases = 0

    if bundle_override_path is not None:
        bundle_path = bundle_override_path
        if not bundle_path.exists():
            return {
                "status": "failed",
                "message": "Dataset bundle file does not exist.",
                "run_id": None,
                "output_log": "",
            }
        included_uploads = 1
        included_cases = _count_non_empty_lines(bundle_path)
        if included_cases <= 0:
            return {"status": "failed", "message": "Dataset bundle is empty.", "run_id": None, "output_log": ""}
    else:
        _backfill_upload_case_index(settings)
        _clear_restored_case_content(settings.database_path)
        with sqlite3.connect(settings.database_path) as connection:
            upload_ids = [
                int(row[0])
                for row in connection.execute(
                    "SELECT id FROM uploads WHERE status = 'accepted' ORDER BY created_at ASC, id ASC"
                ).fetchall()
            ]
            if not upload_ids:
                return {"status": "failed", "message": "No accepted uploads available for training.", "run_id": None, "output_log": ""}

            bundle_timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bundle_path = settings.bundles_dir / f"training-bundle-{bundle_timestamp}-{secrets.token_hex(4)}.jsonl"
            partial_path = bundle_path.with_name(f".{bundle_path.name}.tmp")
            try:
                with partial_path.open("w", encoding="utf-8", newline="\n") as target:
                    for upload_id in upload_ids:
                        # The index instead of the uploaded file: cases an admin deleted are gone from it.
                        case_rows = connection.execute(
                            "SELECT payload_json FROM upload_cases WHERE upload_id = ? ORDER BY id ASC", (upload_id,)
                        ).fetchall()
                        for case_row in case_rows:
                            if included_cases > 0:
                                target.write("\n")
                            target.write(str(case_row[0]))
                            included_cases += 1
                        included_uploads += 1 if case_rows else 0
                if included_uploads > 0:
                    partial_path.replace(bundle_path)
            finally:
                partial_path.unlink(missing_ok=True)

        if included_uploads == 0:
            return {"status": "failed", "message": "No readable upload files found on disk.", "run_id": None, "output_log": ""}

    status = "prepared"
    output_log = f"Prepared training bundle with {included_uploads} source files and {included_cases} cases at {bundle_path}."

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
                included_uploads,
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


def _count_non_empty_lines(file_path: Path) -> int:
    if not file_path.exists():
        return 0
    with file_path.open("r", encoding="utf-8") as source:
        return sum(1 for line in source if line.strip())

