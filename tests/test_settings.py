import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pymysql
import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from app.training_hub.infra import db


def test_from_env_builds_non_tls_mariadb_dsn_for_local_compose(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("TRAINING_HUB_ENV", "development")
    monkeypatch.setenv("TRAINING_HUB_DB_DRIVER", "mariadb")
    monkeypatch.setenv("TRAINING_HUB_DB_HOST", "mariadb")
    monkeypatch.setenv("TRAINING_HUB_DB_PASSWORD", "local-pass")
    monkeypatch.setenv("TRAINING_HUB_DB_REQUIRE_TLS", "false")

    settings = settings_module.TrainingHubSettings.from_env()

    parsed = urlsplit(settings.database_url)
    assert parsed.scheme == "mariadb"
    assert parsed.hostname == "mariadb"
    assert parsed.query == ""


def test_from_env_builds_verified_tls_mariadb_dsn_for_production(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)
    monkeypatch.setenv("TRAINING_HUB_DB_HOST", "db.internal")

    settings = settings_module.TrainingHubSettings.from_env()

    parsed = urlsplit(settings.database_url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "mariadb"
    assert parsed.hostname == "db.internal"
    assert query["ssl_mode"] == ["verify-full"]
    assert query["ssl_ca"] == ["/etc/ssl/certs/db-ca.pem"]


def test_from_env_defaults_to_mariadb_in_production(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)

    settings = settings_module.TrainingHubSettings.from_env()

    parsed = urlsplit(settings.database_url)
    assert parsed.scheme == "mariadb"
    assert parsed.hostname == "127.0.0.1"


def test_from_env_allows_managed_internal_mariadb_without_tls_in_production(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)
    monkeypatch.setenv("SCAMSCREENER_DB_MANAGED", "true")
    monkeypatch.setenv("TRAINING_HUB_DB_REQUIRE_TLS", "false")
    monkeypatch.delenv("TRAINING_HUB_DB_SSL_CA", raising=False)
    monkeypatch.setenv("TRAINING_HUB_DB_HOST", "scamscreener-db")

    settings = settings_module.TrainingHubSettings.from_env()

    parsed = urlsplit(settings.database_url)
    assert parsed.scheme == "mariadb"
    assert parsed.hostname == "scamscreener-db"
    assert parsed.query == ""


@pytest.mark.parametrize(
    ("query", "encrypted"),
    [("", False), ("?ssl=false", False), ("?ssl_mode=disabled", False)]
    + [("?ssl=true", True), ("?ssl_mode=required", True), ("?ssl_mode=verify-ca", True), ("?ssl_mode=verify-full", True)],
)
def test_mariadb_connection_is_only_encrypted_when_the_dsn_asks_for_it(query: str, encrypted: bool) -> None:
    """Left to itself, PyMySQL uses TLS with every server that offers it, for more than 10 ms per connection."""
    params = db._mariadb_params_from_dsn(f"mariadb://hub:secret@db.example:3306/hub{query}")

    assert pymysql.connect(**params, defer_connect=True).ssl is encrypted


def test_from_env_derives_allowed_hosts_from_public_base_url(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)
    monkeypatch.setenv("TRAINING_HUB_ALLOWED_HOSTS", "")
    monkeypatch.setenv("TRAINING_HUB_PUBLIC_BASE_URL", "https://scamscreener.example.com")

    settings = settings_module.TrainingHubSettings.from_env()

    assert settings.public_base_url == "https://scamscreener.example.com"
    assert settings.allowed_hosts == {"scamscreener.example.com"}


def test_from_env_disables_api_docs_by_default_in_production(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)

    settings = settings_module.TrainingHubSettings.from_env()

    assert settings.api_docs_enabled is False


def test_from_env_allows_external_auth_in_production(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)
    monkeypatch.setenv("TRAINING_HUB_PUBLIC_BASE_URL", "https://scamscreener.example.com")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_ID", "github-client")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET", "github-secret")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS", "owner")

    settings = settings_module.TrainingHubSettings.from_env()

    assert settings.external_auth_enabled is True
    assert settings.github_oauth_enabled is True
    assert settings.admin_subjects == {"1001"}


def test_from_env_requires_external_auth_allowlist(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("TRAINING_HUB_PUBLIC_BASE_URL", "http://localhost:8080")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_ID", "github-client")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET", "github-secret")

    try:
        settings_module.TrainingHubSettings.from_env()
    except ValueError as exception:
        assert "GitHub OAuth allowlist" in str(exception)
    else:
        raise AssertionError("Expected allowlist validation error for GitHub OAuth.")


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"TRAINING_HUB_ADMIN_SUBJECTS": ""}, "TRAINING_HUB_ADMIN_SUBJECTS"),
        ({"TRAINING_HUB_ADMIN_SUBJECTS": "", "TRAINING_HUB_ADMIN_USERNAMES": "owner"}, "were replaced by"),
        ({"TRAINING_HUB_ADMIN_SUBJECTS": "", "TRAINING_HUB_ADMIN_EMAILS": "o@example.com"}, "were replaced by"),
        ({"TRAINING_HUB_ADMIN_SUBJECTS": "owner"}, "numeric GitHub user ids"),
        ({"TRAINING_HUB_ADMIN_SUBJECTS": "", "TRAINING_HUB_ENV": "development"}, "TRAINING_HUB_ADMIN_SUBJECTS"),
    ],
)
def test_from_env_refuses_to_start_when_a_stranger_could_become_admin(monkeypatch, overrides, message) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _set_production_env(monkeypatch)
    monkeypatch.setenv("TRAINING_HUB_PUBLIC_BASE_URL", "https://scamscreener.example.com")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_ID", "github-client")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET", "github-secret")
    monkeypatch.setenv("TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS", "*")
    assert settings_module.TrainingHubSettings.from_env().github_oauth_allowed_logins == ("*",)
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=message):
        settings_module.TrainingHubSettings.from_env()


def test_from_env_loads_site_legal_configuration(monkeypatch) -> None:
    _clear_training_hub_env(monkeypatch)
    settings_module = _load_settings_module()
    monkeypatch.setattr(settings_module, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("TRAINING_HUB_SITE_PROJECT_CLASSIFICATION", "Private non-commercial community project")
    monkeypatch.setenv("TRAINING_HUB_SITE_OPERATOR_NAME", "Pankraz01 (Tango)")
    monkeypatch.setenv("TRAINING_HUB_SITE_POSTAL_ADDRESS", "@tango_cgn")
    monkeypatch.setenv("TRAINING_HUB_SITE_CONTACT_CHANNEL", "Discord: @tango_cgn")
    monkeypatch.setenv("TRAINING_HUB_SITE_PRIVACY_CONTACT", "Discord DM: @tango_cgn")
    monkeypatch.setenv("TRAINING_HUB_SITE_HOSTING_LOCATION", "Ashburn, Virginia, USA")

    settings = settings_module.TrainingHubSettings.from_env()

    assert settings.site_project_classification == "Private non-commercial community project"
    assert settings.site_operator_name == "Pankraz01 (Tango)"
    assert settings.site_postal_address == "@tango_cgn"
    assert settings.site_contact_channel == "Discord: @tango_cgn"
    assert settings.site_privacy_contact == "Discord DM: @tango_cgn"
    assert settings.site_hosting_location == "Ashburn, Virginia, USA"
    assert settings.site_operator_identity_complete is False


def test_marketguard_from_env_builds_mariadb_and_redis_urls(monkeypatch) -> None:
    marketguard_module = _load_marketguard_module()
    monkeypatch.setattr(marketguard_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _clear_marketguard_env(monkeypatch)
    monkeypatch.setenv("MARKETGUARD_DB_HOST", "db.internal")
    monkeypatch.setenv("MARKETGUARD_DB_PASSWORD", "db-pass")
    monkeypatch.setenv("MARKETGUARD_DB_REQUIRE_TLS", "true")
    monkeypatch.setenv("MARKETGUARD_DB_SSL_CA", "/etc/ssl/certs/db-ca.pem")
    monkeypatch.setenv("MARKETGUARD_REDIS_ENABLED", "true")
    monkeypatch.setenv("MARKETGUARD_REDIS_HOST", "redis.internal")
    monkeypatch.setenv("MARKETGUARD_REDIS_PASSWORD", "redis-pass")

    settings = marketguard_module.MarketGuardSettings.from_env()

    parsed_db = urlsplit(settings.database_url)
    parsed_redis = urlsplit(settings.redis_url)
    db_query = parse_qs(parsed_db.query)
    assert parsed_db.scheme == "mariadb"
    assert parsed_db.hostname == "db.internal"
    assert db_query["ssl_mode"] == ["verify-full"]
    assert db_query["ssl_ca"] == ["/etc/ssl/certs/db-ca.pem"]
    assert parsed_redis.scheme == "redis"
    assert parsed_redis.hostname == "redis.internal"


def test_marketguard_from_env_allows_cache_features_to_be_disabled(monkeypatch) -> None:
    marketguard_module = _load_marketguard_module()
    monkeypatch.setattr(marketguard_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _clear_marketguard_env(monkeypatch)
    monkeypatch.setenv("MARKETGUARD_DB_PASSWORD", "db-pass")
    monkeypatch.setenv("MARKETGUARD_LOCAL_CACHE_ENABLED", "false")
    monkeypatch.setenv("MARKETGUARD_REDIS_ENABLED", "false")

    settings = marketguard_module.MarketGuardSettings.from_env()

    assert settings.local_cache_enabled is False
    assert settings.redis_enabled is False
    assert settings.redis_url == ""


def test_marketguard_from_env_loads_player_query_configuration(monkeypatch) -> None:
    marketguard_module = _load_marketguard_module()
    monkeypatch.setattr(marketguard_module, "load_dotenv", lambda *_args, **_kwargs: None)
    _clear_marketguard_env(monkeypatch)
    monkeypatch.setenv("MARKETGUARD_DB_PASSWORD", "db-pass")
    monkeypatch.setenv("MARKETGUARD_HYPIXEL_API_KEY", "test-hypixel-key")
    monkeypatch.setenv("MARKETGUARD_PLAYERS_RATE_LIMIT_PER_MINUTE", "7")
    monkeypatch.setenv("MARKETGUARD_PLAYERS_MAX_UPSTREAM_CONCURRENCY", "6")

    settings = marketguard_module.MarketGuardSettings.from_env()

    assert settings.hypixel_api_key == "test-hypixel-key"
    assert settings.players_rate_limit_per_minute == 7
    assert settings.players_max_upstream_concurrency == 6


def _clear_training_hub_env(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith("TRAINING_HUB_") or key == "SCAMSCREENER_DB_MANAGED":
            monkeypatch.delenv(key, raising=False)


def _clear_marketguard_env(monkeypatch) -> None:
    for key in list(os.environ):
        if key.startswith("MARKETGUARD_") or key.startswith("SCAMSCREENER_REDIS_"):
            monkeypatch.delenv(key, raising=False)


def _set_production_env(monkeypatch) -> None:
    monkeypatch.setenv("TRAINING_HUB_ENV", "production")
    monkeypatch.setenv("TRAINING_HUB_ALLOWED_HOSTS", "scamscreener.example.com")
    monkeypatch.setenv("TRAINING_HUB_DB_PASSWORD", "prod-pass")
    monkeypatch.setenv("TRAINING_HUB_DB_REQUIRE_TLS", "true")
    monkeypatch.setenv("TRAINING_HUB_DB_SSL_CA", "/etc/ssl/certs/db-ca.pem")
    monkeypatch.setenv("TRAINING_HUB_SECRET_KEY", "x" * 32)
    monkeypatch.setenv("TRAINING_HUB_ADMIN_SUBJECTS", "1001")
    monkeypatch.setenv("TRAINING_HUB_ENFORCE_HTTPS", "true")


def _load_settings_module():
    settings_path = Path(__file__).resolve().parents[1] / "app" / "training_hub" / "config" / "settings.py"
    spec = spec_from_file_location("training_hub_test_settings", settings_path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_marketguard_module():
    settings_path = Path(__file__).resolve().parents[1] / "app" / "marketguard_api" / "config.py"
    spec = spec_from_file_location("marketguard_test_settings", settings_path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module
