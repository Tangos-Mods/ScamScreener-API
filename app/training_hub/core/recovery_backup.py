"""Signed backups of the database and the stored files.

The archive keeps the layout of the first release, so older and newer hubs can restore each other's backups:
``database_export.json`` has the tables that release knew. Tables added later are in a second file that older
hubs ignore. Sessions, login tokens and rate limits are never part of a backup, and everybody has to sign in
again after a restore. Otherwise it would bring back sessions that were revoked in the meantime.

Rows and files are streamed. The export of a busy hub is far larger than the memory it runs with.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import shutil
import tarfile
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import IO, Any

from ..config.settings import TrainingHubSettings
from ..infra import db as sqlite3
from .common import _now_utc_iso
from .storage_migrations import _allow_repeated_client_uploads
from .stored_files import _FILES_LOCK

logger = logging.getLogger(__name__)

BACKUP_FORMAT_VERSION = 1
BACKUP_FORMAT = "scamscreener_training_hub_backup"
BACKUP_MANIFEST_FORMAT = "scamscreener_training_hub_backup_manifest"
BACKUP_TABLE_ORDER = [
    "users",
    "sessions",
    "client_identities",
    "access_policies",
    "uploads",
    "training_runs",
    "training_cases",
    "upload_cases",
    "audit_logs",
    "password_reset_tokens",
    "admin_mfa_challenges",
    "auth_flow_tokens",
    "user_totp_factors",
    "user_passkeys",
    "user_backup_codes",
    "rate_limit_hits",
]
BACKUP_TABLE_COLUMNS: dict[str, set[str]] = {
    "users": {
        "id",
        "created_at",
        "username",
        "email",
        "password_hash",
        "is_admin",
        "mfa_enabled",
        "last_login_at",
        "failed_login_attempts",
        "lockout_until",
    },
    "sessions": {
        "id",
        "created_at",
        "user_id",
        "token_sha256",
        "expires_at",
        "revoked_at",
        "remote_addr",
        "user_agent",
        "revoke_reason",
    },
    "uploads": {
        "id",
        "created_at",
        "user_id",
        "client_identity_id",
        "original_file_name",
        "stored_path",
        "payload_sha256",
        "case_count",
        "size_bytes",
        "status",
        "duplicate_of_upload_id",
        "source_ip",
        "user_agent",
    },
    "client_identities": {
        "id",
        "created_at",
        "normalized_client_id",
        "linked_user_id",
        "linked_at",
        "last_seen_at",
    },
    "access_policies": {
        "policy_key",
        "policy_value",
        "updated_at",
        "updated_by_user_id",
    },
    "training_runs": {
        "id",
        "created_at",
        "started_by_user_id",
        "upload_count",
        "case_count",
        "status",
        "command",
        "bundle_path",
        "output_log",
    },
    "training_cases": {
        "id",
        "case_id",
        "created_at",
        "updated_at",
        "created_by_user_id",
        "created_by_client_identity_id",
        "source_upload_id",
        "status",
        "label",
        "outcome",
        "tag_ids_json",
        "payload_json",
        "content_deleted_at",
    },
    "upload_cases": {
        "id",
        "upload_id",
        "case_id",
        "label",
        "outcome",
        "tag_ids_json",
        "payload_json",
    },
    "audit_logs": {
        "id",
        "created_at",
        "actor_user_id",
        "action",
        "target_type",
        "target_id",
        "details",
        "source_ip",
        "user_agent",
    },
    "password_reset_tokens": {
        "id",
        "created_at",
        "user_id",
        "token_sha256",
        "expires_at",
        "consumed_at",
        "source_ip",
        "user_agent",
    },
    "admin_mfa_challenges": {
        "id",
        "created_at",
        "user_id",
        "token_sha256",
        "code_sha256",
        "expires_at",
        "consumed_at",
        "failed_attempts",
        "source_ip",
        "user_agent",
    },
    "auth_flow_tokens": {
        "id",
        "created_at",
        "user_id",
        "flow_type",
        "token_sha256",
        "payload_json",
        "expires_at",
        "consumed_at",
        "failed_attempts",
        "source_ip",
        "user_agent",
    },
    "user_totp_factors": {
        "id",
        "created_at",
        "user_id",
        "label",
        "encrypted_secret",
        "verified_at",
        "last_used_at",
    },
    "user_passkeys": {
        "id",
        "created_at",
        "user_id",
        "label",
        "credential_id",
        "public_key",
        "sign_count",
        "aaguid",
        "credential_device_type",
        "backed_up",
        "last_used_at",
    },
    "user_backup_codes": {
        "id",
        "created_at",
        "user_id",
        "code_sha256",
        "consumed_at",
    },
    "rate_limit_hits": {
        "bucket_key",
        "bucket_start",
        "count",
        "updated_at",
    },
}
# Added after the first release. Older hubs refuse unknown tables in database_export.json.
BACKUP_ADDITIONAL_TABLE_COLUMNS: dict[str, set[str]] = {
    "external_identities": {
        "id",
        "created_at",
        "updated_at",
        "user_id",
        "provider",
        "issuer",
        "subject",
        "email",
        "username",
        "last_login_at",
    },
    "content_scrub_rules": {
        "id",
        "created_at",
        "updated_at",
        "created_by_user_id",
        "match_mode",
        "pattern_text",
        "use_regex",
        "match_count",
        "is_enabled",
    },
    "upload_quarantine_files": {
        "upload_id",
        "payload_sha256",
        "created_at",
        "case_count",
        "size_bytes",
        "source_ip",
    },
}
# Short-lived rows. They are written as empty tables and cleared by a restore.
_TRANSIENT_TABLES = (
    "sessions",
    "password_reset_tokens",
    "admin_mfa_challenges",
    "auth_flow_tokens",
    "external_auth_states",
    "data_export_requests",
)
_EXCLUDED_TABLES = frozenset({*_TRANSIENT_TABLES, "rate_limit_hits"})
_EXPORT_FILE_NAME = "database_export.json"
_ADDITIONAL_EXPORT_FILE_NAME = "database_export_additional.json"
_MANIFEST_FILE_NAME = "manifest.json"
_MANIFEST_MAX_BYTES = 256 * 1024 * 1024
_ROW_BATCH_SIZE = 200
_COPY_CHUNK_SIZE = 1024 * 1024
_BACKUP_LOCK = threading.Lock()


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return _to_json(payload).encode("utf-8")


def _to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _manifest_signature(manifest_payload: dict[str, Any], secret_key: str) -> str:
    return hmac.new(
        (secret_key or "").encode("utf-8"),
        _canonical_json_bytes(manifest_payload),
        hashlib.sha256,
    ).hexdigest()


def _create_backup_archive(settings: TrainingHubSettings) -> dict[str, Any]:
    created_at = _now_utc_iso()
    backup_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_name = f"training-hub-backup-{backup_stamp}-{secrets.token_hex(4)}.tar.gz"
    backup_path = settings.backups_dir / backup_name

    with (
        _BACKUP_LOCK,
        tempfile.TemporaryDirectory(prefix="backup-build-", dir=str(settings.backups_dir)) as temp_dir_text,
    ):
        payload_dir = Path(temp_dir_text) / "backup"
        payload_dir.mkdir()
        with sqlite3.connect(settings.database_path) as connection:
            connection.row_factory = sqlite3.Row
            with _FILES_LOCK:
                _begin_snapshot(connection, settings.database_path)
                for directory in (settings.uploads_dir, settings.quarantine_dir, settings.bundles_dir):
                    _link_files(directory, payload_dir / directory.name)
            row_counts = _export_tables(connection, payload_dir / _EXPORT_FILE_NAME, created_at, BACKUP_TABLE_COLUMNS)
            row_counts |= _export_tables(
                connection, payload_dir / _ADDITIONAL_EXPORT_FILE_NAME, created_at, BACKUP_ADDITIONAL_TABLE_COLUMNS
            )

        partial_path = Path(temp_dir_text) / backup_name
        _write_archive(partial_path, payload_dir, created_at, settings.secret_key)
        partial_path.replace(backup_path)

    return {
        "backup_path": str(backup_path),
        "backup_name": backup_name,
        "created_at": created_at,
        "row_counts": row_counts,
        "size_bytes": int(backup_path.stat().st_size),
    }


def _begin_snapshot(connection, database_target) -> None:
    """Freeze what this connection reads, so that all exported tables show the same moment."""
    if sqlite3.is_mariadb_target(database_target):
        connection.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT")
        return
    connection.execute("BEGIN")
    connection.execute("SELECT COUNT(*) FROM users").fetchone()


def _link_files(source_dir: Path, target_dir: Path) -> None:
    """Collect the files without copying them. Stored files are never changed, only replaced or deleted."""
    target_dir.mkdir()
    for file_path in source_dir.iterdir():
        if not file_path.is_file() or file_path.is_symlink() or file_path.name.startswith("."):
            continue
        target_path = target_dir / file_path.name
        try:
            os.link(file_path, target_path)
        except OSError:
            # Not every volume driver supports hard links.
            shutil.copy2(file_path, target_path)


def _export_tables(
    connection, export_path: Path, created_at: str, table_columns: dict[str, set[str]]
) -> dict[str, int]:
    row_counts: dict[str, int] = {}
    with export_path.open("w", encoding="utf-8") as target:
        target.write(f'{{"created_at":{_to_json(created_at)},"format":{_to_json(BACKUP_FORMAT)},"tables":{{')
        for table_index, table in enumerate(sorted(table_columns)):
            target.write(f'{"," if table_index else ""}{_to_json(table)}:[')
            row_counts[table] = 0
            for row in _table_rows(connection, table, table_columns[table]):
                target.write(("," if row_counts[table] else "") + _to_json(row))
                row_counts[table] += 1
            target.write("]")
        target.write(f'}},"version":{BACKUP_FORMAT_VERSION}}}')
    return row_counts


def _table_rows(connection, table: str, columns: set[str]) -> Iterator[dict[str, Any]]:
    if table in _EXCLUDED_TABLES:
        return
    column_sql = ", ".join(sorted(columns))
    if "id" not in columns:
        for row in connection.execute(f"SELECT {column_sql} FROM {table}").fetchall():
            yield dict(row.items())
        return
    last_id = -1
    while True:
        rows = connection.execute(
            f"SELECT {column_sql} FROM {table} WHERE id > ? ORDER BY id LIMIT {_ROW_BATCH_SIZE}", (last_id,)
        ).fetchall()
        for row in rows:
            yield dict(row.items())
        if len(rows) < _ROW_BATCH_SIZE:
            return
        last_id = int(rows[-1]["id"])


class _HashingReader:
    def __init__(self, source: IO[bytes]) -> None:
        self._source = source
        self.digest = hashlib.sha256()

    def read(self, size: int = -1) -> bytes:
        chunk = self._source.read(size)
        self.digest.update(chunk)
        return chunk


def _write_archive(archive_path: Path, payload_dir: Path, created_at: str, secret_key: str) -> None:
    file_hashes: dict[str, str] = {}
    # Level 6 needs a fraction of the time of the default 9 for nearly the same size.
    with tarfile.open(archive_path, mode="w:gz", compresslevel=6) as archive:
        archive.add(payload_dir, arcname="backup", recursive=False)
        for path in sorted(payload_dir.rglob("*")):
            relative_path = path.relative_to(payload_dir).as_posix()
            if path.is_dir():
                archive.add(path, arcname=f"backup/{relative_path}", recursive=False)
                continue
            with path.open("rb") as source:
                reader = _HashingReader(source)
                # Built by hand, because gettarinfo() would store files with several hard links as links.
                member = tarfile.TarInfo(f"backup/{relative_path}")
                file_stat = os.fstat(source.fileno())
                member.size, member.mtime, member.mode = file_stat.st_size, int(file_stat.st_mtime), 0o600
                archive.addfile(member, reader)
            file_hashes[relative_path] = reader.digest.hexdigest()

        manifest: dict[str, Any] = {
            "format": BACKUP_MANIFEST_FORMAT,
            "version": BACKUP_FORMAT_VERSION,
            "created_at": created_at,
            "files": file_hashes,
        }
        manifest["signature_sha256"] = _manifest_signature(manifest, secret_key)
        content = _canonical_json_bytes(manifest)
        member = tarfile.TarInfo(f"backup/{_MANIFEST_FILE_NAME}")
        member.size, member.mtime, member.mode = len(content), int(datetime.now(timezone.utc).timestamp()), 0o600
        archive.addfile(member, io.BytesIO(content))


def _restore_backup_archive(
    settings: TrainingHubSettings, archive_source: Path | IO[bytes], *, keep_session_id: int | None = None
) -> dict[str, Any]:
    """Replace the database content and the stored files with those of a backup, or change nothing at all.

    ``keep_session_id`` is the session of the admin who runs the restore. It survives when the backup has the
    same account.
    """
    if isinstance(archive_source, Path):
        if not archive_source.exists():
            raise FileNotFoundError("Backup archive was not found.")
        with archive_source.open("rb") as archive_file:
            return _restore_backup_archive(settings, archive_file, keep_session_id=keep_session_id)

    with (
        _BACKUP_LOCK,
        tempfile.TemporaryDirectory(prefix="backup-restore-", dir=str(settings.backups_dir)) as temp_dir_text,
    ):
        temp_dir = Path(temp_dir_text)
        source_root = temp_dir / "backup"
        _extract_verified_files(archive_source, source_root, settings.secret_key)

        rows_dir = temp_dir / "rows"
        rows_dir.mkdir()
        _split_export(source_root / _EXPORT_FILE_NAME, rows_dir, BACKUP_TABLE_COLUMNS)
        additional_export = source_root / _ADDITIONAL_EXPORT_FILE_NAME
        has_additional_tables = additional_export.exists()
        if has_additional_tables:
            _split_export(additional_export, rows_dir, BACKUP_ADDITIONAL_TABLE_COLUMNS)

        directories = [settings.uploads_dir, settings.bundles_dir]
        if has_additional_tables:
            directories.append(settings.quarantine_dir)
        for directory in directories:
            staged_dir = source_root / directory.name
            staged_dir.mkdir(exist_ok=True)
            staged_dir.chmod(0o700)

        if _has_repeated_client_uploads(rows_dir / "uploads.jsonl"):
            _allow_repeated_client_uploads(settings.database_path)
        with sqlite3.connect(settings.database_path) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN IMMEDIATE")
            kept_session = _session_to_keep(connection, keep_session_id)
            kept_rows = {} if has_additional_tables else _additional_rows_to_keep(connection)
            _clear_tables(connection)
            row_counts = {
                table: _insert_rows(connection, table, rows_dir / f"{table}.jsonl", settings)
                for table in (*BACKUP_TABLE_ORDER, *BACKUP_ADDITIONAL_TABLE_COLUMNS)
                if table not in _EXCLUDED_TABLES
            }
            _restore_kept_rows(connection, kept_rows)
            _restore_kept_session(connection, kept_session)
            with (
                _FILES_LOCK,
                _replaced_directories({path: source_root / path.name for path in directories}, temp_dir),
            ):
                connection.commit()

    return {
        "restored_at": _now_utc_iso(),
        "row_counts": row_counts,
    }


def _extract_verified_files(archive_file: IO[bytes], target_root: Path, secret_key: str) -> None:
    """Extract the files listed in the signed manifest. Nothing is written before the signature was checked."""
    archive_file.seek(0)
    with tarfile.open(fileobj=archive_file, mode="r:*") as archive:
        manifest_member: tarfile.TarInfo | None = None
        for member in archive:
            if member.issym() or member.islnk():
                raise ValueError("Backup archive contains unsupported link entries.")
            if PurePosixPath(member.name).is_absolute() or ".." in PurePosixPath(member.name).parts:
                raise ValueError("Backup archive contains unsafe paths.")
            if not member.isfile() and not member.isdir():
                raise ValueError("Backup archive contains unsupported entries.")
            if member.isfile() and PurePosixPath(member.name).name == _MANIFEST_FILE_NAME and manifest_member is None:
                manifest_member = member
        if manifest_member is None:
            raise ValueError("Backup archive is missing manifest.json.")
        if manifest_member.size > _MANIFEST_MAX_BYTES:
            raise ValueError("Backup manifest is too large.")
        manifest_file = archive.extractfile(manifest_member)
        file_hashes = _verified_file_hashes(manifest_file.read() if manifest_file is not None else b"", secret_key)
        if _EXPORT_FILE_NAME not in file_hashes:
            raise ValueError("Backup archive is missing database_export.json.")
        archive_root = PurePosixPath(manifest_member.name).parent

    archive_file.seek(0)
    target_root.mkdir(mode=0o700)
    remaining = dict(file_hashes)
    with tarfile.open(fileobj=archive_file, mode="r:*") as archive:
        for member in archive:
            member_path = PurePosixPath(member.name)
            if not member.isfile() or member_path == archive_root / _MANIFEST_FILE_NAME:
                continue
            if not member_path.is_relative_to(archive_root):
                raise ValueError("Backup manifest does not match extracted files.")
            relative_path = member_path.relative_to(archive_root).as_posix()
            expected_hash = remaining.pop(relative_path, None)
            source = archive.extractfile(member)
            if expected_hash is None or source is None:
                raise ValueError("Backup manifest does not match extracted files.")
            target_path = target_root / relative_path
            target_path.parent.mkdir(parents=True, exist_ok=True)
            reader = _HashingReader(source)
            with target_path.open("xb") as target:
                shutil.copyfileobj(reader, target, _COPY_CHUNK_SIZE)
            if not hmac.compare_digest(reader.digest.hexdigest(), expected_hash):
                raise ValueError("Backup file integrity check failed.")
    if remaining:
        raise ValueError("Backup manifest references missing file.")


def _verified_file_hashes(manifest_content: bytes, secret_key: str) -> dict[str, str]:
    try:
        manifest = json.loads(manifest_content)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exception:
        raise ValueError("Backup manifest is invalid.") from exception
    if not isinstance(manifest, dict):
        raise ValueError("Backup manifest is invalid.")

    signature = str(manifest.pop("signature_sha256", "")).strip()
    if not signature:
        raise ValueError("Backup manifest signature is missing.")
    if str(manifest.get("format", "")) != BACKUP_MANIFEST_FORMAT:
        raise ValueError("Backup manifest format is invalid.")
    if manifest.get("version") != BACKUP_FORMAT_VERSION:
        raise ValueError("Backup manifest version is unsupported.")
    if not hmac.compare_digest(signature.encode("utf-8"), _manifest_signature(manifest, secret_key).encode("utf-8")):
        raise ValueError("Backup manifest signature is invalid.")

    file_hashes = manifest.get("files")
    if not isinstance(file_hashes, dict):
        raise ValueError("Backup manifest file list is invalid.")
    verified: dict[str, str] = {}
    for relative_path, expected_hash in file_hashes.items():
        path = PurePosixPath(relative_path)
        if not relative_path.strip() or path.is_absolute() or ".." in path.parts or "\\" in relative_path:
            raise ValueError("Backup manifest contains unsafe file path.")
        hash_text = str(expected_hash or "").strip().lower()
        if len(hash_text) != 64 or any(char not in "0123456789abcdef" for char in hash_text):
            raise ValueError("Backup manifest contains invalid file hash.")
        verified[path.as_posix()] = hash_text
    return verified


class _JsonReader:
    """Read a JSON file piece by piece."""

    def __init__(self, source: IO[str]) -> None:
        self._source = source
        self._decoder = json.JSONDecoder()
        self._buffer = ""
        self._position = 0

    def _fill(self) -> bool:
        chunk = self._source.read(_COPY_CHUNK_SIZE)
        self._buffer = self._buffer[self._position :] + chunk
        self._position = 0
        return bool(chunk)

    def peek(self) -> str:
        while True:
            while self._position < len(self._buffer):
                if not self._buffer[self._position].isspace():
                    return self._buffer[self._position]
                self._position += 1
            if not self._fill():
                raise ValueError("Backup database export is incomplete.")

    def skip(self, expected: str) -> None:
        if self.peek() != expected:
            raise ValueError("Backup database export is invalid.")
        self._position += 1

    def value(self) -> Any:
        self.peek()
        while True:
            try:
                value, end = self._decoder.raw_decode(self._buffer, self._position)
            except json.JSONDecodeError as exception:
                if not self._fill():
                    raise ValueError("Backup database export is invalid.") from exception
                continue
            # A number at the end of the buffer may continue in the next chunk.
            if end == len(self._buffer) and self._fill():
                continue
            self._position = end
            return value

    def members(self) -> Iterator[str]:
        """Yield the keys of an object. The caller has to read each value."""
        self.skip("{")
        while self.peek() != "}":
            key = self.value()
            self.skip(":")
            yield str(key)
            if self.peek() != "}":
                self.skip(",")
        self.skip("}")

    def elements(self) -> Iterator[Any]:
        self.skip("[")
        while self.peek() != "]":
            yield self.value()
            if self.peek() != "]":
                self.skip(",")
        self.skip("]")


def _split_export(export_path: Path, rows_dir: Path, table_columns: dict[str, set[str]]) -> None:
    """Check an export and write one file per table, because foreign keys need another order than the file has."""
    properties: dict[str, Any] = {}
    seen_tables: set[str] = set()
    with export_path.open("r", encoding="utf-8") as source:
        reader = _JsonReader(source)
        for key in reader.members():
            if key != "tables":
                properties[key] = reader.value()
                continue
            for table in reader.members():
                if table not in table_columns or table in seen_tables:
                    raise ValueError("Backup archive contains unexpected tables.")
                seen_tables.add(table)
                with (rows_dir / f"{table}.jsonl").open("w", encoding="utf-8") as target:
                    columns: set[str] | None = None
                    for row in reader.elements():
                        if not isinstance(row, dict) or not row:
                            raise ValueError(f"Backup row payload is invalid: {table}")
                        if not table_columns[table].issuperset(row):
                            raise ValueError(f"Backup row payload has unsupported columns: {table}")
                        if columns is None:
                            columns = set(row)
                        elif columns != set(row):
                            raise ValueError(f"Backup row payload has inconsistent columns: {table}")
                        target.write(_to_json(row) + "\n")
    if properties.get("format") != BACKUP_FORMAT:
        raise ValueError("Backup archive format is invalid.")
    if properties.get("version") != BACKUP_FORMAT_VERSION:
        raise ValueError("Backup archive version is unsupported.")


def _clear_tables(connection) -> None:
    # MariaDB checks this reference for every single row it deletes.
    connection.execute("UPDATE uploads SET duplicate_of_upload_id = NULL WHERE duplicate_of_upload_id IS NOT NULL")
    ordered = [table for table in reversed(BACKUP_TABLE_ORDER) if table not in _EXCLUDED_TABLES]
    for table in (*_TRANSIENT_TABLES, *BACKUP_ADDITIONAL_TABLE_COLUMNS, *ordered):
        connection.execute(f"DELETE FROM {table}")


def _insert_rows(connection, table: str, rows_path: Path, settings: TrainingHubSettings) -> int:
    if not rows_path.exists():
        return 0
    inserted = 0
    duplicate_references: list[tuple[int, int]] = []
    with rows_path.open("r", encoding="utf-8") as source:
        batch: list[dict[str, Any]] = []
        for line in source:
            row = json.loads(line)
            if table == "uploads":
                if row.get("duplicate_of_upload_id") is not None:
                    # The original can have a higher ID than its duplicate, so link them once all rows exist.
                    duplicate_references.append((int(row["duplicate_of_upload_id"]), int(row["id"])))
                    row["duplicate_of_upload_id"] = None
                directory = settings.quarantine_dir if row.get("status") == "quarantined" else settings.uploads_dir
                row["stored_path"] = _path_in_directory(directory, row.get("stored_path"))
            elif table == "training_runs":
                row["bundle_path"] = _path_in_directory(settings.bundles_dir, row.get("bundle_path"))
            batch.append(row)
            if len(batch) >= _ROW_BATCH_SIZE:
                _insert_batch(connection, table, batch)
                inserted += len(batch)
                batch = []
        _insert_batch(connection, table, batch)
        inserted += len(batch)
    connection.executemany("UPDATE uploads SET duplicate_of_upload_id = ? WHERE id = ?", duplicate_references)
    return inserted


def _has_repeated_client_uploads(rows_path: Path) -> bool:
    if not rows_path.exists():
        return False
    seen: set[tuple[Any, Any]] = set()
    with rows_path.open("r", encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            key = (row.get("client_identity_id"), row.get("payload_sha256"))
            if key[0] is not None and key in seen:
                return True
            seen.add(key)
    return False


def _insert_batch(connection, table: str, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    columns = list(rows[0])
    connection.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [tuple(row[column] for column in columns) for row in rows],
    )


def _path_in_directory(directory: Path, stored_path: Any) -> str:
    """The backup has absolute paths, but the hub it is restored to can use another storage directory."""
    file_name = PurePosixPath(str(stored_path or "").replace("\\", "/")).name
    return str(directory / file_name) if file_name else ""


def _additional_rows_to_keep(connection) -> dict[str, list[dict[str, Any]]]:
    """Read the tables an older backup does not contain, together with what identifies the row they belong to."""
    queries = {
        "external_identities": """
            SELECT t.*, u.username AS owner_key FROM external_identities t JOIN users u ON u.id = t.user_id
        """,
        "content_scrub_rules": """
            SELECT t.*, u.username AS owner_key FROM content_scrub_rules t
            LEFT JOIN users u ON u.id = t.created_by_user_id
        """,
        "upload_quarantine_files": """
            SELECT t.*, up.payload_sha256 AS owner_key FROM upload_quarantine_files t
            JOIN uploads up ON up.id = t.upload_id
        """,
    }
    return {
        table: [dict(row.items()) for row in connection.execute(query).fetchall()] for table, query in queries.items()
    }


def _restore_kept_rows(connection, kept_rows: dict[str, list[dict[str, Any]]]) -> None:
    if not kept_rows:
        return
    users = {
        int(row["id"]): str(row["username"]) for row in connection.execute("SELECT id, username FROM users").fetchall()
    }
    uploads = {
        int(row["id"]): str(row["payload_sha256"])
        for row in connection.execute("SELECT id, payload_sha256 FROM uploads").fetchall()
    }
    admin = connection.execute("SELECT MIN(id) FROM users WHERE is_admin = 1").fetchone()
    owners = {
        "external_identities": ("user_id", users),
        "content_scrub_rules": ("created_by_user_id", users),
        "upload_quarantine_files": ("upload_id", uploads),
    }
    for table, rows in kept_rows.items():
        owner_column, owner_keys = owners[table]
        kept: list[dict[str, Any]] = []
        for row in rows:
            owner_key = row.pop("owner_key")
            if owner_key is None or owner_keys.get(int(row[owner_column])) != str(owner_key):
                if table != "content_scrub_rules" or admin[0] is None:
                    continue
                row[owner_column] = int(admin[0])
            kept.append(row)
        for start in range(0, len(kept), _ROW_BATCH_SIZE):
            _insert_batch(connection, table, kept[start : start + _ROW_BATCH_SIZE])
        if len(kept) < len(rows):
            logger.warning("Restore dropped %s rows of %s whose owner is not in the backup.", len(rows) - len(kept), table)


def _session_to_keep(connection, session_id: int | None) -> dict[str, Any] | None:
    if session_id is None:
        return None
    row = connection.execute(
        "SELECT s.*, u.username AS owner_key FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.id = ?",
        (int(session_id),),
    ).fetchone()
    return dict(row.items()) if row is not None else None


def _restore_kept_session(connection, session: dict[str, Any] | None) -> None:
    if session is None:
        return
    username = session.pop("owner_key")
    user = connection.execute("SELECT username FROM users WHERE id = ?", (int(session["user_id"]),)).fetchone()
    if user is not None and str(user["username"]) == str(username):
        _insert_batch(connection, "sessions", [session])


@contextmanager
def _replaced_directories(replacements: dict[Path, Path], parking_dir: Path) -> Iterator[None]:
    """Swap directories in, and swap the previous ones back when the block fails."""
    replaced: list[tuple[Path, Path, Path]] = []
    try:
        for current_dir, staged_dir in replacements.items():
            previous_dir = parking_dir / f"previous-{current_dir.name}"
            current_dir.rename(previous_dir)
            replaced.append((current_dir, previous_dir, staged_dir))
            staged_dir.rename(current_dir)
        yield
    except BaseException:
        for current_dir, previous_dir, staged_dir in reversed(replaced):
            if current_dir.exists():
                current_dir.rename(staged_dir)
            previous_dir.rename(current_dir)
        raise
