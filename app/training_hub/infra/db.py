from __future__ import annotations

import random
import sqlite3 as _sqlite3
import ssl
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TypeVar
from urllib.parse import parse_qs, unquote, urlsplit

try:
    import pymysql
except ImportError:  # pragma: no cover - exercised only when MariaDB mode is used without dependency
    pymysql = None

_T = TypeVar("_T")
_MARIADB_DUPLICATE_KEY = 1062
# A row is still referenced, or refers to one that does not exist.
_MARIADB_FOREIGN_KEY_ERRORS = frozenset({1451, 1452})
# Lock wait timeout, deadlock and "record has changed since last read": the transaction was rolled back
# or must be rolled back, and running it again is the documented way to handle it.
_MARIADB_TRANSIENT_ERRORS = frozenset({1020, 1205, 1213})


class Row:
    """Marker type used by the app to request mapping-like rows."""


class _DBRow:
    def __init__(self, columns: list[str], values: tuple[object, ...]) -> None:
        self._columns = columns
        self._values = values
        self._by_name = {name: values[index] for index, name in enumerate(columns)}

    def __getitem__(self, key: int | str):
        if isinstance(key, int):
            return self._values[key]
        return self._by_name[key]

    def __iter__(self):
        return iter(self._columns)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list[str]:
        return list(self._columns)

    def items(self):
        return self._by_name.items()

    def values(self):
        return self._by_name.values()


class _CursorWrapper:
    def __init__(self, cursor, row_factory) -> None:
        self._cursor = cursor
        self._row_factory = row_factory
        self._columns = [str(desc[0]) for desc in (cursor.description or [])]

    @property
    def rowcount(self) -> int:
        return int(getattr(self._cursor, "rowcount", 0) or 0)

    @property
    def lastrowid(self) -> int:
        return int(getattr(self._cursor, "lastrowid", 0) or 0)

    def fetchone(self):
        raw = self._cursor.fetchone()
        if raw is None:
            return None
        if self._row_factory is Row:
            return _DBRow(self._columns, tuple(raw))
        return raw

    def fetchall(self):
        rows = self._cursor.fetchall()
        if self._row_factory is Row:
            return [_DBRow(self._columns, tuple(row)) for row in rows]
        return rows


class _EmptyCursor:
    rowcount = 0
    lastrowid = 0

    @staticmethod
    def fetchone():
        return None

    @staticmethod
    def fetchall():
        return []


def _is_mariadb_dsn(value: object) -> bool:
    if isinstance(value, Path):
        return False
    text = str(value or "").strip().lower()
    return text.startswith("mariadb://") or text.startswith("mysql://")


def is_mariadb_target(value: object) -> bool:
    return _is_mariadb_dsn(value)


def _query_first(query: dict[str, list[str]], key: str) -> str:
    values = query.get(key)
    if not values:
        return ""
    return str(values[0] or "").strip()


def _mariadb_params_from_dsn(dsn: str) -> dict[str, object]:
    parsed = urlsplit(dsn)
    database = parsed.path.lstrip("/")
    if not database:
        raise ValueError("MariaDB DSN must include a database name, e.g. mariadb://user:pass@host:3306/dbname")
    params: dict[str, object] = {
        "host": parsed.hostname or "127.0.0.1",
        "port": int(parsed.port or 3306),
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": unquote(database),
        "charset": "utf8mb4",
        "autocommit": False,
    }
    tls_context = _mariadb_tls_context(parse_qs(parsed.query, keep_blank_values=True))
    if tls_context is None:
        # Without this, PyMySQL encrypts with every server that offers it, which makes connecting ten times slower.
        params["ssl_disabled"] = True
    else:
        params["ssl"] = tls_context
    return params


def _mariadb_tls_context(query: dict[str, list[str]]) -> ssl.SSLContext | None:
    """TLS settings of a DSN, or None for an unencrypted connection.

    PyMySQL silently connects without encryption when it only gets an empty dictionary, and without checking the
    certificate when no CA file is given. An explicit context cannot be misread.
    """
    mode = _query_first(query, "ssl_mode").lower()
    if not mode and _query_first(query, "ssl").lower() in {"1", "true", "yes", "on", "required"}:
        mode = "required"
    if mode not in {"required", "verify-ca", "verify-full"}:
        return None
    ca_file = unquote(_query_first(query, "ssl_ca"))
    context = ssl.create_default_context(cafile=ca_file or None)
    # The certificates that MariaDB and MySQL create for themselves do not pass the strict RFC 5280 checks.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    context.check_hostname = mode == "verify-full"
    if mode == "required" and not ca_file:
        context.verify_mode = ssl.CERT_NONE
    certificate = unquote(_query_first(query, "ssl_cert"))
    if certificate:
        context.load_cert_chain(certificate, keyfile=unquote(_query_first(query, "ssl_key")) or None)
    return context


class _ConnectionWrapper:
    def __init__(self, raw_connection, driver: str) -> None:
        self._connection = raw_connection
        self._driver = driver
        self.row_factory = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            try:
                self.rollback()
            except Exception:
                pass
        self.close()
        return False

    def _rewrite_sql(self, sql: str) -> str | None:
        statement = str(sql or "")
        normalized = statement.strip().lower()
        if self._driver == "mariadb":
            if normalized.startswith("pragma "):
                return None
            if normalized == "begin immediate":
                return "START TRANSACTION"
            return statement.replace("?", "%s")
        if normalized.endswith("for update"):
            # SQLite has no row locks. BEGIN IMMEDIATE already serializes writers there.
            return statement.rstrip()[: -len("for update")]
        return statement

    def execute(self, sql: str, params: tuple | list = ()):
        rewritten = self._rewrite_sql(sql)
        if rewritten is None:
            return _EmptyCursor()
        cursor = self._connection.cursor()
        cursor.execute(rewritten, tuple(params or ()))
        return _CursorWrapper(cursor, self.row_factory)

    def executemany(self, sql: str, rows: Iterable[tuple | list]) -> int:
        """Run one statement for many rows. PyMySQL sends multi-row INSERTs instead of one round trip per row."""
        batch = [tuple(row) for row in rows]
        rewritten = self._rewrite_sql(sql)
        if rewritten is None or not batch:
            return 0
        cursor = self._connection.cursor()
        cursor.executemany(rewritten, batch)
        return int(getattr(cursor, "rowcount", 0) or 0)

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()


def connect(database_target):
    if _is_mariadb_dsn(database_target):
        if pymysql is None:
            raise RuntimeError(
                "PyMySQL is required for MariaDB mode. Install dependencies from server/requirements.txt."
            )
        params = _mariadb_params_from_dsn(str(database_target))
        raw = pymysql.connect(**params)
        return _ConnectionWrapper(raw, "mariadb")
    raw = _sqlite3.connect(database_target)
    return _ConnectionWrapper(raw, "sqlite")


def _mariadb_error_code(exception: BaseException) -> int:
    if pymysql is None or not isinstance(exception, pymysql.err.MySQLError):
        return 0
    code = exception.args[0] if exception.args else 0
    return code if isinstance(code, int) else 0


def is_unique_violation(exception: BaseException) -> bool:
    if isinstance(exception, _sqlite3.IntegrityError):
        return "unique constraint failed" in str(exception).lower()
    return _mariadb_error_code(exception) == _MARIADB_DUPLICATE_KEY


def is_transient_conflict(exception: BaseException) -> bool:
    if isinstance(exception, _sqlite3.OperationalError):
        message = str(exception).lower()
        return "database is locked" in message or "database table is locked" in message
    return _mariadb_error_code(exception) in _MARIADB_TRANSIENT_ERRORS


def run_in_transaction(
    database_target,
    operation: Callable[[_ConnectionWrapper], _T],
    *,
    attempts: int = 5,
    retry_lost_races: bool = False,
) -> _T:
    """Run ``operation`` in one write transaction and commit it, or roll everything back.

    Deadlocks and lock timeouts are retried, so ``operation`` must be safe to run more than once. With
    ``retry_lost_races`` also when somebody else just inserted the same row, deleted a row this transaction
    refers to, or added a reference to a row it deletes.
    """
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            with connect(database_target) as connection:
                connection.row_factory = Row
                if connection._driver == "mariadb":
                    # By default a transaction keeps seeing the rows as they were at its first query, even
                    # after it waited for somebody who changed them.
                    connection.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
                connection.execute("BEGIN IMMEDIATE")
                result = operation(connection)
                connection.commit()
                return result
        except Exception as exception:
            lost_race = is_unique_violation(exception) or _mariadb_error_code(exception) in _MARIADB_FOREIGN_KEY_ERRORS
            if not (is_transient_conflict(exception) or (retry_lost_races and lost_race)) or attempt >= attempts:
                raise
            time.sleep(random.uniform(0.01, 0.05) * attempt)
    raise AssertionError("unreachable")
