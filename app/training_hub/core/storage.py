from __future__ import annotations

from pathlib import Path

from ..infra import db as sqlite3
from .storage_fs import _ensure_storage
from .storage_schema_mariadb import _init_database_mariadb
from .storage_schema_sqlite import _init_database_sqlite


def _init_database(database_path: Path | str) -> None:
    if sqlite3.is_mariadb_target(database_path):
        _init_database_mariadb(database_path)
        return
    _init_database_sqlite(database_path)

