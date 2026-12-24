"""Upgrades from the first release, repeated starts and exact text columns."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.training_hub.core import storage_migrations
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.storage import _init_database
from app.training_hub.infra import db as sqlite3

from tests.training_hub_support import Hub, anonymous_upload, case_payload, encode_cases, hub, mariadb_only  # noqa: F401

SCHEMAS = Path(__file__).parent / "schemas"
CREATED_AT = "2026-04-01T00:00:00Z"
CLIENT_ID = "123e4567-e89b-12d3-a456-426614174000"


def replace_with_first_release(hub: Hub) -> None:
    """Swap the current tables of the hub for those of the first release, with one account and its data."""
    tables = [row["name"] for row in hub.rows(_LIST_TABLES[hub.driver])]
    script = (SCHEMAS / f"first_release_{hub.driver}.sql").read_text(encoding="utf-8")
    statements = [part for part in script.split(";\n") if part.strip()]
    with sqlite3.connect(hub.settings.database_path) as connection:
        if hub.driver == "mariadb":
            connection.execute("SET SESSION foreign_key_checks = 0")
        for table in tables:
            connection.execute(f"DROP TABLE {table}")
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO users (id, created_at, username, email, password_hash, is_admin) VALUES (7, ?, 'owner', 'o@example.com', 'x', 1)",
            (CREATED_AT,),
        )
        connection.execute(
            """
            INSERT INTO uploads (
                id, created_at, user_id, original_file_name, stored_path, payload_sha256, case_count, size_bytes, status,
                duplicate_of_upload_id, source_ip
            ) VALUES
                (3, ?, 7, 'a.jsonl', '/a', ?, 1, 10, 'accepted', NULL, '192.0.2.1'),
                (4, ?, 7, 'b.jsonl', '/a', ?, 1, 10, 'accepted', 3, '192.0.2.1')
            """,
            (CREATED_AT, "a" * 64, CREATED_AT, "b" * 64),
        )
        connection.execute(
            """
            INSERT INTO training_cases (id, case_id, created_at, updated_at, created_by_user_id, source_upload_id, status, tag_ids_json, payload_json)
            VALUES (5, 'case-a', ?, ?, 7, 3, 'approved', '[]', '{"caseId":"case-a"}')
            """,
            (CREATED_AT, CREATED_AT),
        )
        connection.execute(
            "INSERT INTO audit_logs (id, created_at, actor_user_id, action, details) VALUES (9, ?, 7, 'auth.login', '')",
            (CREATED_AT,),
        )
        connection.commit()


_LIST_TABLES = {
    "sqlite": "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
    "mariadb": "SELECT table_name AS name FROM information_schema.tables WHERE table_schema = DATABASE()",
}
_LIST_COLUMNS = {
    "sqlite": """
        SELECT t.name || '.' || c.name || CASE c."notnull" WHEN 1 THEN ' NOT NULL' ELSE '' END AS item
        FROM sqlite_master t JOIN pragma_table_info(t.name) c
        WHERE t.type = 'table'
    """,
    "mariadb": """
        SELECT CONCAT(table_name, '.', column_name, IF(is_nullable = 'NO', ' NOT NULL ', ' '), IFNULL(collation_name, '')) AS item
        FROM information_schema.columns WHERE table_schema = DATABASE()
    """,
}
_LIST_INDEXES = {
    "sqlite": """
        SELECT t.name || ':' || i."unique" || ':' || (SELECT GROUP_CONCAT(name) FROM pragma_index_info(i.name)) AS item
        FROM sqlite_master t JOIN pragma_index_list(t.name) i
        WHERE t.type = 'table'
    """,
    "mariadb": """
        SELECT CONCAT(table_name, ':', non_unique, ':', GROUP_CONCAT(column_name ORDER BY seq_in_index)) AS item
        FROM information_schema.statistics WHERE table_schema = DATABASE()
        GROUP BY table_name, index_name, non_unique
    """,
}


def schema_of(hub: Hub) -> set[str]:
    return {row["item"] for query in (_LIST_COLUMNS, _LIST_INDEXES) for row in hub.rows(query[hub.driver])}


def record_schema_changes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    changes: list[str] = []
    original = sqlite3._ConnectionWrapper.execute

    def _execute(self: Any, sql: str, params: Any = ()) -> Any:
        if str(sql).strip().upper().startswith(("ALTER ", "DROP ")):
            changes.append(str(sql))
        return original(self, sql, params)

    monkeypatch.setattr(sqlite3._ConnectionWrapper, "execute", _execute)
    return changes


def test_first_release_is_upgraded_without_losing_rows(hub: Hub) -> None:
    current_schema = schema_of(hub)
    replace_with_first_release(hub)

    _init_database(hub.settings.database_path)

    assert schema_of(hub) == current_schema
    assert hub.rows("SELECT id, user_id, duplicate_of_upload_id, client_identity_id, user_agent FROM uploads ORDER BY id") == [
        {"id": 3, "user_id": 7, "duplicate_of_upload_id": None, "client_identity_id": None, "user_agent": ""},
        {"id": 4, "user_id": 7, "duplicate_of_upload_id": 3, "client_identity_id": None, "user_agent": ""},
    ]
    assert hub.rows("SELECT id, case_id, status, payload_json, content_deleted_at FROM training_cases") == [
        {"id": 5, "case_id": "case-a", "status": "approved", "payload_json": '{"caseId":"case-a"}', "content_deleted_at": None}
    ]
    assert hub.rows("SELECT id, actor_user_id, action, user_agent FROM audit_logs") == [
        {"id": 9, "actor_user_id": 7, "action": "auth.login", "user_agent": ""}
    ]
    client = TestClient(hub.create_app())
    assert anonymous_upload(client, CLIENT_ID, encode_cases(case_payload("case-b"))).status_code == 201
    hub.login(client, 7)
    assert client.get("/admin/cases").status_code == 200


def test_upgrade_forgets_what_an_account_does_not_need(hub: Hub) -> None:
    replace_with_first_release(hub)
    hub.execute("UPDATE users SET last_login_at = ?", (CREATED_AT,))
    hub.execute(
        """
        INSERT INTO sessions (created_at, user_id, token_sha256, expires_at, remote_addr, user_agent)
        VALUES (?, 7, 'hash', '2099-01-01T00:00:00Z', '192.0.2.1', 'Firefox')
        """,
        (CREATED_AT,),
    )
    hub.execute("CREATE TABLE user_passkeys (id INTEGER)")
    hub.execute(
        """
        INSERT INTO audit_logs (created_at, actor_user_id, action, details)
        VALUES (?, 7, 'security.alert.raised', 'signal=auth.login.failed;ip=2001:db8::1;count=10;threshold=10')
        """,
        (CREATED_AT,),
    )
    _init_database(hub.settings.database_path)
    hub.add_user("member")
    hub.execute("UPDATE external_identities SET updated_at = '2026-05-05T05:05:05Z'")  # The last sign-in.

    _init_database(hub.settings.database_path)

    assert hub.scalar("SELECT details FROM audit_logs WHERE action = 'security.alert.raised'") == (
        "signal=auth.login.failed;count=10;threshold=10"
    )
    assert hub.scalar("SELECT COUNT(*) FROM external_identities WHERE updated_at <> created_at") == 0
    assert hub.rows("SELECT id, username, email, password_hash, is_admin, last_login_at FROM users WHERE id = 7") == [
        {"id": 7, "username": "owner", "email": None, "password_hash": "", "is_admin": 1, "last_login_at": None}
    ]
    assert hub.rows("SELECT token_sha256, remote_addr, user_agent FROM sessions") == [
        {"token_sha256": "hash", "remote_addr": "", "user_agent": ""}
    ]
    assert not {row["name"] for row in hub.rows(_LIST_TABLES[hub.driver])} & set(storage_migrations._DROPPED_TABLES)
    # Uploads keep the address for the daily limit until the cleanup finds it too old.
    assert hub.scalar("SELECT COUNT(*) FROM uploads WHERE source_ip = '192.0.2.1'") == 2
    # Accounts without an address do not get in each other's way.
    assert hub.add_user("first") != hub.add_user("second")


def test_another_start_changes_nothing(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    replace_with_first_release(hub)
    changes = record_schema_changes(monkeypatch)
    _init_database(hub.settings.database_path)
    assert changes
    changes.clear()

    _init_database(hub.settings.database_path)

    assert changes == []


def test_simultaneous_starts_upgrade_once(hub: Hub) -> None:
    current_schema = schema_of(hub)
    replace_with_first_release(hub)
    barrier = threading.Barrier(4)

    def _start(_: int) -> None:
        barrier.wait()
        _init_database(hub.settings.database_path)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(_start, range(4)))

    assert schema_of(hub) == current_schema
    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 2


def test_start_does_not_wait_for_open_transactions(hub: Hub) -> None:
    with sqlite3.connect(hub.settings.database_path) as reader:
        reader.execute("SELECT COUNT(*) FROM uploads").fetchone()
        reader.execute("SELECT COUNT(*) FROM training_cases").fetchone()
        started = time.monotonic()
        _init_database(hub.settings.database_path)
        assert time.monotonic() - started < 5


@mariadb_only
def test_client_uploads_that_are_stored_twice_are_kept(hub: Hub, caplog: pytest.LogCaptureFixture) -> None:
    unique_index = "uploads:0:client_identity_id,payload_sha256"
    assert unique_index in schema_of(hub)
    hub.execute("CREATE INDEX client_only ON uploads (client_identity_id)")
    hub.execute("DROP INDEX idx_uploads_client_identity_sha ON uploads")
    client_id = hub.execute(
        "INSERT INTO client_identities (created_at, normalized_client_id, last_seen_at) VALUES (?, 'client', ?)",
        (CREATED_AT, CREATED_AT),
    )
    for _ in range(2):
        last_upload = hub.execute(
            """
            INSERT INTO uploads (created_at, client_identity_id, original_file_name, stored_path, payload_sha256, case_count, size_bytes, status)
            VALUES (?, ?, 'a', '/a', ?, 1, 1, 'accepted')
            """,
            (CREATED_AT, client_id, "a" * 64),
        )

    _init_database(hub.settings.database_path)
    _init_database(hub.settings.database_path)

    assert hub.scalar("SELECT COUNT(*) FROM uploads") == 2
    assert any("cannot be unique" in record.message for record in caplog.records)
    assert unique_index not in schema_of(hub)
    assert unique_index.replace(":0:", ":1:") in schema_of(hub)

    hub.execute("DELETE FROM uploads WHERE id = ?", (last_upload,))
    _init_database(hub.settings.database_path)
    assert unique_index in schema_of(hub)


def test_ids_and_rules_are_compared_exactly(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    case_ids = ["case-a", "Case-A", "cäse-a", "case-a\u200b"]

    for case_id in case_ids:
        response = anonymous_upload(client, CLIENT_ID, encode_cases(case_payload(case_id, f"text of {case_id}")))
        assert response.status_code == 201
        assert response.json()["insertedCases"] == 1

    assert sorted(row["case_id"] for row in hub.rows("SELECT case_id FROM training_cases")) == sorted(case_ids)

    owner = hub.add_user("owner", admin=True)
    for pattern in ("Straße", "strasse", "STRASSE"):
        _create_content_scrub_rule(
            hub.settings.database_path, actor_user_id=owner, pattern_text=pattern, match_mode="contains", use_regex=False
        )
    assert hub.scalar("SELECT COUNT(*) FROM content_scrub_rules") == 3


@mariadb_only
def test_upgrade_gives_up_when_another_process_holds_the_lock(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage_migrations, "_MARIADB_LOCK_WAIT_SECONDS", 1)
    with sqlite3.connect(hub.settings.database_path) as other:
        storage_migrations._begin_mariadb_upgrade(other)
        with pytest.raises(RuntimeError, match="still upgrading"):
            _init_database(hub.settings.database_path)
    _init_database(hub.settings.database_path)
