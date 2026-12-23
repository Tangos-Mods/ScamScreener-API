"""TLS settings of the database DSN."""

from __future__ import annotations

import ssl

import pymysql
import pytest

from app.training_hub.infra import db as sqlite3

from tests.training_hub_support import Hub, hub, mariadb_only  # noqa: F401


@pytest.mark.parametrize(
    ("query", "verify_mode", "check_hostname"),
    [
        ("ssl_mode=required", ssl.CERT_NONE, False),
        ("ssl=true", ssl.CERT_NONE, False),
        ("ssl=1", ssl.CERT_NONE, False),
        ("ssl_mode=verify-ca", ssl.CERT_REQUIRED, False),
        ("ssl_mode=verify-full", ssl.CERT_REQUIRED, True),
        ("ssl_mode=VERIFY-FULL&ssl=false", ssl.CERT_REQUIRED, True),
    ],
)
def test_dsn_that_asks_for_tls_gets_a_tls_context(query: str, verify_mode: ssl.VerifyMode, check_hostname: bool) -> None:
    context = sqlite3._mariadb_params_from_dsn(f"mariadb://hub:secret@db.example:3306/hub?{query}")["ssl"]

    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == verify_mode
    assert context.check_hostname is check_hostname


@pytest.mark.parametrize("query", ["", "?ssl=false", "?ssl_mode=disabled", "?charset=utf8mb4"])
def test_dsn_without_tls_stays_unencrypted(query: str) -> None:
    assert "ssl" not in sqlite3._mariadb_params_from_dsn(f"mariadb://hub:secret@db.example:3306/hub{query}")


@mariadb_only
def test_connections_are_encrypted_when_the_dsn_asks_for_it(hub: Hub) -> None:
    for query in ("ssl_mode=required", "ssl=true"):
        with sqlite3.connect(f"{hub.settings.database_url}?{query}") as connection:
            assert connection.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'").fetchone()[1]
    for query in ("ssl_mode=verify-ca", "ssl_mode=verify-full"):
        # The test server has a certificate that no public authority signed.
        with pytest.raises(pymysql.err.OperationalError, match="certificate verify failed"):
            sqlite3.connect(f"{hub.settings.database_url}?{query}")
