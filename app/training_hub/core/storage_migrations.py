"""Bring databases of older releases to the current schema.

Every step only runs when something is missing, so a normal start changes nothing, and an interrupted
upgrade simply continues with the next start. Older releases keep working on an upgraded database: they create
the dropped tables again, and the columns they expect are still there, only empty.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from ..infra import db as sqlite3

logger = logging.getLogger(__name__)

# Columns that were added after the first release: table, column, SQLite definition, MariaDB definition.
_ADDED_COLUMNS = (
    ("users", "mfa_enabled", "INTEGER NOT NULL DEFAULT 0", "TINYINT NOT NULL DEFAULT 0"),
    ("users", "failed_login_attempts", "INTEGER NOT NULL DEFAULT 0", "INT NOT NULL DEFAULT 0"),
    ("users", "lockout_until", "TEXT", "VARCHAR(40) NULL"),
    ("uploads", "client_identity_id", "INTEGER", "BIGINT NULL"),
    ("uploads", "source_ip", "TEXT NOT NULL DEFAULT ''", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("uploads", "user_agent", "TEXT NOT NULL DEFAULT ''", "VARCHAR(300) NOT NULL DEFAULT ''"),
    ("training_cases", "created_by_client_identity_id", "INTEGER", "BIGINT NULL"),
    ("training_cases", "payload_json", "TEXT NOT NULL DEFAULT '{}'", "LONGTEXT NOT NULL DEFAULT '{}'"),
    ("training_cases", "content_deleted_at", "TEXT", "VARCHAR(40) NULL"),
    ("audit_logs", "source_ip", "TEXT NOT NULL DEFAULT ''", "VARCHAR(80) NOT NULL DEFAULT ''"),
    ("audit_logs", "user_agent", "TEXT NOT NULL DEFAULT ''", "VARCHAR(300) NOT NULL DEFAULT ''"),
    ("content_scrub_rules", "match_count", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
)

# Anonymous uploads and system events have no account, and accounts have no email address. Older releases
# required them. The last value is the MariaDB type.
_NULLABLE_COLUMNS = (
    ("uploads", "user_id", "BIGINT"),
    ("audit_logs", "actor_user_id", "BIGINT"),
    ("training_cases", "created_by_user_id", "BIGINT"),
    ("users", "email", "VARCHAR(254)"),
)

# Passwords, second factors and emailed exports of older releases. GitHub checks who somebody is.
_DROPPED_TABLES = (
    "password_reset_tokens",
    "admin_mfa_challenges",
    "user_totp_factors",
    "user_passkeys",
    "user_backup_codes",
    "data_export_requests",
)

# Personal data that older releases stored and the hub does not need: table, column, empty value.
_CLEARED_COLUMNS = (
    ("users", "email", "NULL"),
    ("users", "password_hash", "''"),
    ("users", "mfa_enabled", "0"),
    ("users", "last_login_at", "NULL"),
    ("external_identities", "email", "''"),
    ("external_identities", "last_login_at", "NULL"),
    ("external_identities", "updated_at", "created_at"),  # Was the time of the last sign-in.
    ("sessions", "remote_addr", "''"),
    ("sessions", "user_agent", "''"),
    ("external_auth_states", "source_ip", "''"),
    ("external_auth_states", "user_agent", "''"),
    ("auth_flow_tokens", "source_ip", "''"),
    ("auth_flow_tokens", "user_agent", "''"),
)

# These values must match exactly, as they do in SQLite and in the application. Otherwise two different case
# IDs or rules can collide on the unique indexes.
_EXACT_COLLATION = "utf8mb4_nopad_bin"
_EXACT_TEXT_COLUMNS = (
    ("client_identities", "normalized_client_id", 128),
    ("training_cases", "case_id", 128),
    ("upload_cases", "case_id", 128),
    ("content_scrub_rules", "pattern_text", 256),
)

# Indexes that were added after their table. CREATE TABLE IF NOT EXISTS does not add them to an existing table.
_MARIADB_INDEXES = (
    ("audit_logs", "idx_audit_logs_target", ("target_type", "target_id")),
    ("rate_limit_hits", "idx_rate_limit_bucket_start", ("bucket_start",)),
    ("training_cases", "idx_training_cases_created_at", ("created_at",)),
    ("training_cases", "idx_training_cases_created_by_client_identity", ("created_by_client_identity_id",)),
    ("training_cases", "idx_training_cases_updated_at", ("updated_at",)),
)

# Seconds. MariaDB waits for a whole day by default when another transaction still uses a table.
_MARIADB_LOCK_WAIT_SECONDS = 60
_MARIADB_UPGRADE_LOCK = "training_hub_schema_upgrade"


def _upgrade_sqlite_tables(connection: sqlite3.Connection) -> None:
    for table, column, sqlite_definition, _ in _ADDED_COLUMNS:
        if column not in _sqlite_columns(connection, table):
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sqlite_definition}")
    for table, column, _ in _NULLABLE_COLUMNS:
        if _sqlite_columns(connection, table)[column]:
            _make_sqlite_column_nullable(connection, table, column)
    for table in _DROPPED_TABLES:
        if _sqlite_columns(connection, table):
            connection.execute(f"DROP TABLE {table}")
    _clear_unneeded_personal_data(connection)


def _clear_unneeded_personal_data(connection: sqlite3.Connection) -> None:
    for table, column, empty in _CLEARED_COLUMNS:
        filled = f"{column} IS NOT NULL" if empty == "NULL" else f"{column} <> {empty}"
        # Look first: an UPDATE would wait for every row another process is using, even without a match.
        if connection.execute(f"SELECT 1 FROM {table} WHERE {filled} LIMIT 1").fetchone() is not None:
            connection.execute(f"UPDATE {table} SET {column} = {empty} WHERE {filled}")
    # Older releases wrote the address into the text of a security alert too.
    alerts = connection.execute(
        "SELECT id, details FROM audit_logs WHERE action = 'security.alert.raised' AND details LIKE ?", ("%;ip=%",)
    ).fetchall()
    for alert in alerts:
        details = re.sub(r";ip=[^;]*", "", str(alert[1]))
        connection.execute("UPDATE audit_logs SET details = ? WHERE id = ?", (details, alert[0]))


def _sqlite_columns(connection: sqlite3.Connection, table: str) -> dict[str, bool]:
    """Column names of a table, and whether each one is NOT NULL."""
    return {str(row[1]): bool(row[3]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}


def _make_sqlite_column_nullable(connection: sqlite3.Connection, table: str, column: str) -> None:
    """SQLite cannot change a column, so copy the table. The caller creates the indexes afterwards."""
    create_sql = str(
        connection.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
    )
    nullable_sql, changes = re.subn(rf"(\b{column}\s+\w+)\s+NOT\s+NULL", r"\1", create_sql, count=1)
    copy_sql, renames = re.subn(rf'(CREATE\s+TABLE\s+)"?{table}"?', rf"\1{table}__migration", nullable_sql, count=1)
    if changes != 1 or renames != 1:
        raise RuntimeError(f"Table {table} has an unexpected definition and cannot be upgraded.")
    columns = ", ".join(_sqlite_columns(connection, table))
    connection.execute(f"DROP TABLE IF EXISTS {table}__migration")
    connection.execute(copy_sql)
    connection.execute(f"INSERT INTO {table}__migration ({columns}) SELECT {columns} FROM {table}")
    connection.execute(f"DROP TABLE {table}")
    connection.execute(f"ALTER TABLE {table}__migration RENAME TO {table}")


def _begin_mariadb_upgrade(connection: sqlite3.Connection) -> None:
    """Let one process upgrade at a time. MariaDB releases the lock when the connection closes."""
    connection.execute(f"SET SESSION lock_wait_timeout = {_MARIADB_LOCK_WAIT_SECONDS}")
    row = connection.execute(
        "SELECT GET_LOCK(CONCAT(DATABASE(), ?), ?)", (f".{_MARIADB_UPGRADE_LOCK}", _MARIADB_LOCK_WAIT_SECONDS)
    ).fetchone()
    if row is None or row[0] != 1:
        raise RuntimeError("Another process is still upgrading the Training Hub database.")


def _upgrade_mariadb_tables(connection: sqlite3.Connection) -> None:
    columns = {
        (str(row[0]), str(row[1])): (str(row[2]) == "YES", str(row[3] or ""))
        for row in connection.execute(
            """
            SELECT table_name, column_name, is_nullable, collation_name
            FROM information_schema.columns
            WHERE table_schema = DATABASE()
            """
        ).fetchall()
    }
    changes: dict[str, list[str]] = {}
    for table, column, _, mariadb_definition in _ADDED_COLUMNS:
        if (table, column) not in columns:
            changes.setdefault(table, []).append(f"ADD COLUMN {column} {mariadb_definition}")
    for table, column, mariadb_type in _NULLABLE_COLUMNS:
        nullable, _ = columns[(table, column)]
        if not nullable:
            changes.setdefault(table, []).append(f"MODIFY {column} {mariadb_type} NULL")
    for table, column, length in _EXACT_TEXT_COLUMNS:
        _, collation = columns[(table, column)]
        if collation != _EXACT_COLLATION:
            changes.setdefault(table, []).append(
                f"MODIFY {column} VARCHAR({length}) CHARACTER SET utf8mb4 COLLATE {_EXACT_COLLATION} NOT NULL"
            )
    for table, clauses in changes.items():
        logger.info("Upgrading table %s: %s", table, "; ".join(clauses))
        connection.execute(f"ALTER TABLE {table} {', '.join(clauses)}")

    indexes = _mariadb_indexes(connection)
    for table, name, index_columns in _MARIADB_INDEXES:
        if (table, name) not in indexes:
            connection.execute(f"CREATE INDEX {name} ON {table} ({', '.join(index_columns)})")
    _ensure_unique_client_uploads(connection, indexes)
    existing_tables = {table for table, _ in columns}
    for table in _DROPPED_TABLES:
        if table in existing_tables:
            logger.info("Dropping table %s, which is no longer used.", table)
            connection.execute(f"DROP TABLE {table}")
    _clear_unneeded_personal_data(connection)


def _mariadb_indexes(connection: sqlite3.Connection) -> dict[tuple[str, str], bool]:
    """Index names of all tables, and whether each one is unique."""
    return {
        (str(row[0]), str(row[1])): int(row[2]) == 0
        for row in connection.execute(
            """
            SELECT DISTINCT table_name, index_name, non_unique
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
            """
        ).fetchall()
    }


def _ensure_unique_client_uploads(connection: sqlite3.Connection, indexes: dict[tuple[str, str], bool]) -> None:
    """Hubs that ran a release from before anonymous uploads never got this index.

    They can have the same upload twice. Nothing is deleted then: the hub works with a plain index too, because
    it locks the client while it stores an upload.
    """
    name = "idx_uploads_client_identity_sha"
    is_unique = indexes.get(("uploads", name))
    if is_unique:
        return
    duplicate = connection.execute(
        """
        SELECT 1
        FROM uploads
        WHERE client_identity_id IS NOT NULL
        GROUP BY client_identity_id, payload_sha256
        HAVING COUNT(*) > 1
        LIMIT 1
        """
    ).fetchone()
    if duplicate is not None:
        logger.warning("Some clients have stored the same upload twice, so index %s cannot be unique yet.", name)
        if is_unique is None:
            connection.execute(f"CREATE INDEX {name} ON uploads (client_identity_id, payload_sha256)")
        return
    drop = f"DROP INDEX {name}, " if is_unique is False else ""
    connection.execute(f"ALTER TABLE uploads {drop}ADD UNIQUE INDEX {name} (client_identity_id, payload_sha256)")


def _allow_repeated_client_uploads(database_target: Path | str) -> None:
    """Prepare for the backup of a hub that has the same upload twice, see _ensure_unique_client_uploads."""
    name = "idx_uploads_client_identity_sha"
    with sqlite3.connect(database_target) as connection:
        if sqlite3._is_mariadb_dsn(database_target):
            connection.execute(f"SET SESSION lock_wait_timeout = {_MARIADB_LOCK_WAIT_SECONDS}")
            connection.execute(
                f"ALTER TABLE uploads DROP INDEX {name}, ADD INDEX {name} (client_identity_id, payload_sha256)"
            )
        else:
            connection.execute(f"DROP INDEX IF EXISTS {name}")
            connection.execute(f"CREATE INDEX {name} ON uploads(client_identity_id, payload_sha256)")
        connection.commit()
