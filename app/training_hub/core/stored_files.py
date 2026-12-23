"""Upload and quarantine files on disk.

Files are named after the SHA-256 of their content, so several uploads can share one file. A file may only
be deleted when no upload refers to it any more. The hub runs as a single process, so a process-wide lock is
enough to keep that check and the deletion together while other requests store files.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
from collections.abc import Iterable
from pathlib import Path

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3

logger = logging.getLogger(__name__)

_FILES_LOCK = threading.RLock()
_PAYLOAD_FILE_NAME_RE = re.compile(r"^([0-9a-f]{64})\.jsonl$")
_REFERENCE_BATCH_SIZE = 200


def _payload_file_path(directory: Path, payload_sha256: str) -> Path:
    return directory / f"{payload_sha256}.jsonl"


def _write_payload(target_path: Path, payload: bytes) -> None:
    """Store content-addressed bytes. Safe when several uploads write the same file at once."""
    with _FILES_LOCK:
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


def _delete_unreferenced_payload_files(settings: TrainingHubSettings, payload_hashes: Iterable[str]) -> int:
    """Delete the files for these hashes unless an upload still needs them. Call it after the commit."""
    hashes = sorted({value for value in payload_hashes if _PAYLOAD_FILE_NAME_RE.match(f"{value}.jsonl")})
    if not hashes:
        return 0
    removed = 0
    with _FILES_LOCK:
        referenced = _referenced_payload_hashes(settings, hashes)
        for payload_sha256 in hashes:
            if payload_sha256 in referenced:
                continue
            for directory in (settings.uploads_dir, settings.quarantine_dir):
                removed += _unlink(_payload_file_path(directory, payload_sha256))
    return removed


def _delete_orphaned_payload_files(settings: TrainingHubSettings, modified_before_epoch: float) -> int:
    """Delete old files that no upload refers to."""
    candidates: set[str] = set()
    removed = 0
    for directory in (settings.uploads_dir, settings.quarantine_dir):
        if not directory.is_dir():
            continue
        for file_path in directory.iterdir():
            try:
                if not file_path.is_file() or file_path.stat().st_mtime >= modified_before_epoch:
                    continue
            except FileNotFoundError:
                continue
            match = _PAYLOAD_FILE_NAME_RE.match(file_path.name)
            if match is not None:
                candidates.add(match.group(1))
            elif file_path.name.startswith(".") and file_path.name.endswith(".tmp"):
                removed += _unlink(file_path)
    return removed + _delete_unreferenced_payload_files(settings, candidates)


def _referenced_payload_hashes(settings: TrainingHubSettings, hashes: list[str]) -> set[str]:
    referenced: set[str] = set()
    with sqlite3.connect(settings.database_path) as connection:
        for start in range(0, len(hashes), _REFERENCE_BATCH_SIZE):
            batch = tuple(hashes[start : start + _REFERENCE_BATCH_SIZE])
            placeholders = ", ".join("?" for _ in batch)
            for table in ("uploads", "upload_quarantine_files"):
                rows = connection.execute(
                    f"SELECT DISTINCT payload_sha256 FROM {table} WHERE payload_sha256 IN ({placeholders})", batch
                ).fetchall()
                referenced.update(str(row[0]) for row in rows)
    return referenced


def _unlink(file_path: Path) -> int:
    try:
        file_path.unlink()
        return 1
    except FileNotFoundError:
        return 0
    except OSError:
        logger.exception("Failed to delete stored file %s.", file_path)
        return 0
