from __future__ import annotations

import os
import re
import resource
import subprocess
from pathlib import Path

import pytest
import yaml

from app.marketguard_api.main import create_marketguard_app
from test_marketguard_api import _marketguard_settings, _noop_marketguard_services

_ROOT = Path(__file__).resolve().parents[1]


def test_hub_entrypoint_disables_tls_for_managed_internal_db(tmp_path: Path) -> None:
    output = _run_entrypoint(
        tmp_path,
        {
            "SCAMSCREENER_APP_MODE": "hub",
            "SCAMSCREENER_DB_MANAGED": "true",
            "TRAINING_HUB_SECRET_KEY": "x" * 32,
        },
        [
            "TRAINING_HUB_DB_DRIVER",
            "TRAINING_HUB_DB_HOST",
            "TRAINING_HUB_DB_PORT",
            "TRAINING_HUB_DB_NAME",
            "TRAINING_HUB_DB_USER",
            "TRAINING_HUB_DB_PASSWORD",
            "TRAINING_HUB_DB_REQUIRE_TLS",
            "TRAINING_HUB_DB_SSL_CA",
        ],
    )

    assert output["TRAINING_HUB_DB_DRIVER"] == "mariadb"
    assert output["TRAINING_HUB_DB_HOST"] == "scamscreener-db"
    assert output["TRAINING_HUB_DB_PORT"] == "3306"
    assert output["TRAINING_HUB_DB_NAME"] == "scamscreener_hub"
    assert output["TRAINING_HUB_DB_USER"] == "scamscreener"
    assert output["TRAINING_HUB_DB_PASSWORD"] == "db-pass"
    assert output["TRAINING_HUB_DB_REQUIRE_TLS"] == "false"
    assert output["TRAINING_HUB_DB_SSL_CA"] == ""


def test_api_entrypoint_disables_tls_for_managed_internal_db(tmp_path: Path) -> None:
    output = _run_entrypoint(
        tmp_path,
        {
            "SCAMSCREENER_APP_MODE": "api",
            "SCAMSCREENER_DB_MANAGED": "true",
            "MARKETGUARD_REDIS_ENABLED": "false",
        },
        [
            "MARKETGUARD_DB_DRIVER",
            "MARKETGUARD_DB_HOST",
            "MARKETGUARD_DB_PORT",
            "MARKETGUARD_DB_NAME",
            "MARKETGUARD_DB_USER",
            "MARKETGUARD_DB_PASSWORD",
            "MARKETGUARD_DB_REQUIRE_TLS",
            "MARKETGUARD_DB_SSL_CA",
        ],
    )

    assert output["MARKETGUARD_DB_DRIVER"] == "mariadb"
    assert output["MARKETGUARD_DB_HOST"] == "scamscreener-db"
    assert output["MARKETGUARD_DB_PORT"] == "3306"
    assert output["MARKETGUARD_DB_NAME"] == "scamscreener_hub"
    assert output["MARKETGUARD_DB_USER"] == "scamscreener"
    assert output["MARKETGUARD_DB_PASSWORD"] == "db-pass"
    assert output["MARKETGUARD_DB_REQUIRE_TLS"] == "false"
    assert output["MARKETGUARD_DB_SSL_CA"] == ""


@pytest.mark.parametrize(("password_exists", "enabled"), [(True, "true"), (False, "false")])
def test_api_starts_without_its_optional_cache(tmp_path: Path, password_exists: bool, enabled: str) -> None:
    """Redis only saves work. While it was down, no API container came up again."""
    password_file = tmp_path / "redis-password"
    if password_exists:
        password_file.write_text("redis-pass", encoding="utf-8")
    output = _run_entrypoint(
        tmp_path,
        {
            "SCAMSCREENER_APP_MODE": "api",
            "SCAMSCREENER_REDIS_MANAGED": "true",
            "MARKETGUARD_REDIS_ENABLED": "true",
            "SCAMSCREENER_REDIS_PASSWORD_FILE": str(password_file),
        },
        ["MARKETGUARD_REDIS_ENABLED"],
        python_exit_code=1,  # what the entrypoint's connection check reports for a closed port
    )

    assert output["UVICORN_ARGS"].startswith("app.marketguard_api.main:create_app ")
    assert output["MARKETGUARD_REDIS_ENABLED"] == enabled


def test_marketguard_hub_entrypoint_uses_market_app_mode(tmp_path: Path) -> None:
    output = _run_entrypoint(
        tmp_path,
        {
            "SCAMSCREENER_APP_MODE": "market",
            "TRAINING_HUB_TRUSTED_PROXIES": "127.0.0.1",
            "SCAMSCREENER_EXTRA_TRUSTED_PROXIES": "172.31.255.10",
        },
        ["MARKETGUARD_TRUSTED_PROXIES"],
    )

    assert output["MARKETGUARD_TRUSTED_PROXIES"] == "127.0.0.1,172.31.255.10"

    assert output["UVICORN_ARGS"].startswith("app.marketguard_hub.main:create_app ")


def test_app_may_open_as_many_connections_as_the_container(tmp_path: Path) -> None:
    """Docker starts a container with room for 1024, so a few hundred slow clients kept everybody else out."""
    output = _run_entrypoint(tmp_path, {"SCAMSCREENER_APP_MODE": "market"}, [])

    assert output["OPEN_FILES"] == str(resource.getrlimit(resource.RLIMIT_NOFILE)[1])


@pytest.mark.parametrize("mode", ["hub", "api", "market"])
def test_app_stops_before_docker_kills_it(tmp_path: Path, mode: str) -> None:
    """An open live metrics page is a response without an end; uvicorn waited for it until it was killed."""
    services = yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    [service] = [
        service
        for service in services.values()
        if isinstance(service["environment"], dict) and service["environment"].get("SCAMSCREENER_APP_MODE") == mode
    ]
    output = _run_entrypoint(
        tmp_path,
        {
            "SCAMSCREENER_APP_MODE": mode,
            "SCAMSCREENER_DB_MANAGED": "true",
            "MARKETGUARD_REDIS_ENABLED": "false",
            "TRAINING_HUB_SECRET_KEY": "x" * 32,
        },
        [],
    )

    timeout = re.search(r"--timeout-graceful-shutdown (\d+)(?: |$)", output["UVICORN_ARGS"])
    assert timeout is not None
    # After the running requests the app still has to store its metrics and stop its workers.
    assert int(timeout.group(1)) + 5 <= int(service["stop_grace_period"].removesuffix("s"))


@pytest.mark.parametrize("service", ["mariadb", "redis"])
def test_database_entrypoints_leave_the_runtime_directory_to_the_app(tmp_path: Path, service: str) -> None:
    """Both run as root and create the shared runtime directory; the hub then could not store its secret key."""
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()

    _run_database_entrypoint(tmp_path, service, {"SCAMSCREENER_SHARED_DIR": str(shared_dir)})

    owner = shared_dir.stat()
    chown_calls = (tmp_path / "chown.log").read_text(encoding="utf-8").splitlines()
    assert chown_calls == [f"{owner.st_uid}:{owner.st_gid} {shared_dir}/runtime"]


def test_redis_password_is_not_visible_in_the_process_list(tmp_path: Path) -> None:
    password = 'pa"ss\\word'
    output = _run_database_entrypoint(
        tmp_path,
        "redis",
        {"SCAMSCREENER_SHARED_DIR": str(tmp_path / "shared"), "SCAMSCREENER_REDIS_PASSWORD": password},
    )

    arguments, _, configuration = output.partition("\n")
    assert arguments.startswith("redis-server ARGS=- --bind 0.0.0.0 ")
    assert "requirepass" not in arguments and password not in arguments
    assert configuration.strip() == r'requirepass "pa\"ss\\word"'


@pytest.mark.parametrize(
    ("reply", "healthy"),
    [("PONG", True), ("NOAUTH Authentication required.", False), ("WRONGPASS invalid username-password pair", False)],
)
def test_redis_healthcheck_needs_an_answer_not_just_a_connection(tmp_path: Path, reply: str, healthy: bool) -> None:
    """redis-cli exits with 0 even if Redis refuses the password."""
    password_file = tmp_path / "password"
    password_file.write_text("redis-pass", encoding="utf-8")
    bin_dir = _fake_commands(
        tmp_path,
        {"redis-cli": f'printf "%s\\n" "$*" > "{tmp_path}/arguments"\nprintf "%s\\n" "{reply}"'},
    )

    result = subprocess.run(
        ["sh", str(_ROOT / "docker" / "redis-healthcheck.sh")],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "SCAMSCREENER_REDIS_PASSWORD_FILE": str(password_file)},
        text=True,
        capture_output=True,
    )

    assert (result.returncode == 0) is healthy
    assert "redis-pass" not in (tmp_path / "arguments").read_text(encoding="utf-8")


def test_caddy_routes_every_documented_api_path_to_the_api() -> None:
    """Whatever is not listed there ends up at the Training Hub, which answers 404."""
    settings = _marketguard_settings()
    service, bazaar_service = _noop_marketguard_services(settings)
    app = create_marketguard_app(settings=settings, service=service, bazaar_service=bazaar_service)
    caddyfile = (_ROOT / "Caddyfile").read_text(encoding="utf-8")
    matcher = re.search(r"@marketguard_api\s+(?:\{\s*)?path ([^\n]+)", caddyfile)

    assert matcher is not None
    assert set(app.openapi()["paths"]) <= set(matcher.group(1).split())


def _fake_commands(tmp_path: Path, commands: dict[str, str]) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in commands.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    return bin_dir


def _run_database_entrypoint(tmp_path: Path, service: str, extra_env: dict[str, str]) -> str:
    """Run the entrypoint with the server and everything that needs root replaced by recorders."""
    bin_dir = _fake_commands(
        tmp_path,
        {
            "chown": f'printf "%s\\n" "$*" >> "{tmp_path}/chown.log"',
            "setpriv": 'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"',
            "mariadbd": "exit 0",
            "docker-entrypoint.sh": "exit 0",
            "redis-server": 'printf "redis-server ARGS=%s\\n" "$*"\n[ "$1" != "-" ] || cat',
        },
    )
    result = subprocess.run(
        ["sh", str(_ROOT / "docker" / f"{service}-entrypoint.sh")],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", **extra_env},
        check=True,
        text=True,
        capture_output=True,
    )
    return result.stdout


def _run_entrypoint(
    tmp_path: Path, extra_env: dict[str, str], keys: list[str], *, python_exit_code: int = 0
) -> dict[str, str]:
    runtime_dir = tmp_path / "runtime" / "mariadb"
    runtime_dir.mkdir(parents=True)
    (runtime_dir / "app-password").write_text("db-pass", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    (bin_dir / "python").write_text(f"#!/bin/sh\nexit {python_exit_code}\n", encoding="utf-8")
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    uvicorn_lines = ["#!/bin/sh", 'printf "UVICORN_ARGS=%s\\n" "$*"', 'printf "OPEN_FILES=%s\\n" "$(ulimit -Sn)"']
    uvicorn_lines.extend(f'printf "{key}=%s\\n" "${{{key}:-}}"' for key in keys)
    (bin_dir / "uvicorn").write_text("\n".join(uvicorn_lines) + "\n", encoding="utf-8")

    for path in bin_dir.iterdir():
        path.chmod(0o755)

    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bin_dir}:{env['PATH']}",
            "SCAMSCREENER_DB_PASSWORD_FILE": str(runtime_dir / "app-password"),
            "SCAMSCREENER_DB_HOST": "scamscreener-db",
            "SCAMSCREENER_DB_PORT": "3306",
            "SCAMSCREENER_DB_NAME": "scamscreener_hub",
            "SCAMSCREENER_DB_USER": "scamscreener",
        }
    )
    env.update(extra_env)

    script_path = Path(__file__).resolve().parents[1] / "docker" / "entrypoint.sh"
    result = subprocess.run(
        ["sh", "-c", 'ulimit -Sn 256 && exec sh "$0"', str(script_path)],
        env=env,
        check=True,
        text=True,
        capture_output=True,
    )
    lines = [line for line in result.stdout.splitlines() if "=" in line]
    return dict(line.split("=", 1) for line in lines)
