"""Shared fixtures for the Training Hub tests.

Every test that uses the ``hub`` fixture runs on SQLite. Production runs on MariaDB, which enforces
foreign keys, column lengths and row locks that SQLite does not. Set ``TRAINING_HUB_TEST_MARIADB_URL``
to a disposable server (for example ``mariadb://root:secret@127.0.0.1:3306``) to run the same tests
there as well. Each test creates and drops its own database, so never point it at a server with real data.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pymysql
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.training_hub.config.settings import CSRF_COOKIE_NAME, SESSION_COOKIE_NAME, TrainingHubSettings
from app.training_hub.core.auth_flow import _create_auth_flow
from app.training_hub.core.session_auth import _create_session
from app.training_hub.core.session_auth_revoke import _session_token_hash
from app.training_hub.core.storage import _init_database
from app.training_hub.core.storage_fs import _ensure_storage
from app.training_hub.infra import db as sqlite3
from app.training_hub.main import create_training_hub_app
from app.training_hub.routes.public_utils import ADMIN_CONFIRM_COOKIE_NAME, ADMIN_CONFIRM_TTL_MINUTES

MARIADB_URL_ENV = "TRAINING_HUB_TEST_MARIADB_URL"
_MARIADB_SERVER_URL = os.environ.get(MARIADB_URL_ENV, "").strip().rstrip("/")
DATABASE_DRIVERS = ("sqlite", "mariadb") if _MARIADB_SERVER_URL else ("sqlite",)
# For behavior that SQLite does not have. Without a server, pytest reports these tests as skipped.
mariadb_only = pytest.mark.parametrize("hub", [name for name in DATABASE_DRIVERS if name == "mariadb"], indirect=True)


class Hub:
    """One isolated Training Hub with its own database and storage directory."""

    def __init__(self, settings: TrainingHubSettings, driver: str) -> None:
        self.settings = settings
        self.driver = driver

    def with_settings(self, **overrides: Any) -> Hub:
        return Hub(replace(self.settings, **overrides), self.driver)

    def create_app(self) -> FastAPI:
        return create_training_hub_app(self.settings)

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with sqlite3.connect(self.settings.database_path) as connection:
            cursor = connection.execute(sql, params)
            connection.commit()
            return int(cursor.lastrowid)

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with sqlite3.connect(self.settings.database_path) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row.items()) for row in connection.execute(sql, params).fetchall()]

    def scalar(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        with sqlite3.connect(self.settings.database_path) as connection:
            row = connection.execute(sql, params).fetchone()
        return None if row is None else row[0]

    def add_user(self, name: str, *, admin: bool = False, provider: str = "github") -> int:
        created_at = "2026-01-01T00:00:00Z"
        if admin:
            self.settings.admin_subjects.add(f"subject-{name}")
        user_id = self.execute(
            """
            INSERT INTO users (created_at, username, password_hash, is_admin)
            VALUES (?, ?, '', ?)
            """,
            (created_at, name, 1 if admin else 0),
        )
        self.execute(
            """
            INSERT INTO external_identities (created_at, updated_at, user_id, provider, issuer, subject, username)
            VALUES (?, ?, ?, ?, 'https://github.com', ?, ?)
            """,
            (created_at, created_at, user_id, provider, f"subject-{name}", name),
        )
        return user_id

    def login(self, client: TestClient, user_id: int) -> str:
        token = _create_session(
            self.settings.database_path,
            user_id=user_id,
            ttl_minutes=self.settings.session_ttl_minutes,
            secret_key=self.settings.secret_key,
        )
        client.cookies.set(SESSION_COOKIE_NAME, token)
        return token


def confirm_admin(settings: TrainingHubSettings, client: TestClient) -> None:
    """What the confirmation with GitHub leaves behind."""
    token_hash = _session_token_hash(str(client.cookies[SESSION_COOKIE_NAME]), settings.secret_key)
    with sqlite3.connect(settings.database_path) as connection:
        session_id, user_id = connection.execute(
            "SELECT id, user_id FROM sessions WHERE token_sha256 = ?", (token_hash,)
        ).fetchone()
    flow = _create_auth_flow(
        settings,
        user_id=int(user_id),
        flow_type="admin-confirm",
        payload={"session_id": int(session_id)},
        ttl_minutes=ADMIN_CONFIRM_TTL_MINUTES,
    )
    client.cookies.set(ADMIN_CONFIRM_COOKIE_NAME, str(flow["token"]))


def csrf_token(client: TestClient) -> str:
    client.get("/login")
    return str(client.cookies.get(CSRF_COOKIE_NAME))


def case_payload(case_id: str, text: str = "hello there", *, label: str = "risk", outcome: str = "review") -> dict[str, Any]:
    return {
        "format": "training_case_v2",
        "schemaVersion": 2,
        "caseId": case_id,
        "caseData": {
            "label": label,
            "messages": [{"index": 0, "role": "message", "text": text}],
            "caseSignalTagIds": ["middleman-claim"],
        },
        "observedPipeline": {"outcomeAtCapture": outcome, "scoreAtCapture": 42, "decidedByStageId": "stage.rule"},
    }


def encode_cases(*cases: dict[str, Any]) -> bytes:
    return "\n".join(json.dumps(case, ensure_ascii=True, separators=(",", ":")) for case in cases).encode("utf-8")


def anonymous_headers(client_id: str, payload: bytes, **overrides: str) -> dict[str, str]:
    payload_sha = hashlib.sha256(payload).hexdigest()
    normalized = client_id.strip().lower()
    return {
        "Content-Type": "application/x-ndjson",
        "User-Agent": "ScamScreener/2.3.0+1.21.5",
        "X-ScamScreener-Filename": "training-cases-v2.jsonl",
        "X-ScamScreener-Client-Id": client_id,
        "X-ScamScreener-Payload-Sha256": payload_sha,
        "X-ScamScreener-Handshake-Sha256": hashlib.sha256(f"{normalized}:{payload_sha}".encode()).hexdigest(),
        **overrides,
    }


def anonymous_upload(client: TestClient, client_id: str, payload: bytes, **header_overrides: str):
    return client.post(
        "/api/v1/client/uploads/anonymous",
        content=payload,
        headers=anonymous_headers(client_id, payload, **header_overrides),
    )


def _mariadb_server_connection():
    parsed = urlsplit(_MARIADB_SERVER_URL)
    return pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=int(parsed.port or 3306),
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        autocommit=True,
    )


@pytest.fixture(params=DATABASE_DRIVERS)
def hub(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Hub]:
    driver = str(request.param)
    database_name = f"hubtest_{secrets.token_hex(8)}"
    database_url = ""
    if driver == "mariadb":
        with _mariadb_server_connection() as server, server.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE `{database_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        database_url = f"{_MARIADB_SERVER_URL}/{database_name}"
    settings = TrainingHubSettings(
        host="127.0.0.1",
        port=8080,
        database_url=database_url,
        secret_key="unit-test-secret-key-with-enough-length",
        session_ttl_minutes=60,
        max_upload_bytes=5 * 1024 * 1024,
        storage_dir=tmp_path / "data",
        pipeline_command="",
        project_root=tmp_path,
        admin_subjects={"1001"},
        trusted_proxies=set(),
        public_base_url="http://testserver",
        github_oauth_client_id="github-client",
        github_oauth_client_secret="github-secret",
        github_oauth_allowed_logins=("owner",),
        enforce_https=False,
        enable_rate_limit=False,
        enforce_origin_check=False,
    )
    _ensure_storage(settings)
    _init_database(settings.database_path)
    try:
        yield Hub(settings, driver)
    finally:
        if driver == "mariadb":
            with _mariadb_server_connection() as server, server.cursor() as cursor:
                cursor.execute(f"DROP DATABASE IF EXISTS `{database_name}`")
