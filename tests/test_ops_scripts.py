from __future__ import annotations

import argparse
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]


def test_update_runs_preflight_build_up_and_health_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    update_module = _load_script_module("scamscreener_update_test", "update.py")
    compose_ops = update_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "preflight.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    calls: list[tuple[str, object]] = []

    monkeypatch.setattr(compose_ops, "require_command", lambda name: calls.append(("require", name)))
    monkeypatch.setattr(
        compose_ops,
        "run_command",
        lambda command, *, cwd, capture_output=False: calls.append(("command", command)) or SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: calls.append(("compose", args)) or SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "wait_for_service_health",
        lambda _context, service_name, timeout_seconds, **_kwargs: calls.append(
            ("wait", (service_name, timeout_seconds))
        ),
    )
    monkeypatch.setattr(
        compose_ops,
        "write_deployment_auth_marker",
        lambda _context, mode="external": calls.append(("marker", mode)),
    )

    args = argparse.Namespace(skip_preflight=False, skip_pull=False, health_timeout=120, log_tail_lines=40)

    assert update_module.run_update(context, args) == 0
    assert ("require", "docker") in calls
    assert ("require", "bash") in calls
    assert ("command", ["bash", str(tmp_path / "scripts" / "preflight.sh")]) in calls
    assert ("compose", ["build", "--pull"]) in calls
    # Redis is off here. Compose ignores services of inactive profiles, so an old one would keep running.
    assert ("compose", ["--profile", "marketguard-redis", "rm", "--stop", "--force", "scamscreener-redis"]) in calls
    assert ("compose", ["up", "-d", "--remove-orphans"]) in calls
    assert ("wait", ("scamscreener-db", 120)) in calls
    assert ("wait", ("scamscreener-hub", 120)) in calls
    assert ("wait", ("scamscreener-api", 120)) in calls
    assert ("wait", ("marketguard-hub", 120)) in calls
    # A Caddy that cannot read its configuration restarts for ever and still counts as running in between.
    recreate = calls.index(("compose", ["up", "-d", "--force-recreate", "caddy"]))
    assert ("wait", ("caddy", 120)) in calls[recreate:]
    assert ("marker", "external") in calls
    assert ("compose", ["ps"]) in calls


def test_update_waits_for_optional_redis_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    update_module = _load_script_module("scamscreener_update_redis_test", "update.py")
    compose_ops = update_module.compose_ops
    context = _compose_context(
        compose_ops,
        tmp_path,
        env_contents=(
            "TRAINING_HUB_ENV=production\n"
            "MARKETGUARD_REDIS_ENABLED=true\n"
            "SCAMSCREENER_REDIS_MANAGED=true\n"
        ),
    )
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "preflight.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    compose_calls: list[list[str]] = []
    waits: list[str] = []

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(
        compose_ops,
        "run_command",
        lambda command, *, cwd, capture_output=False: SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: compose_calls.append(args) or SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "wait_for_service_health",
        lambda _context, service_name, timeout_seconds, **_kwargs: waits.append(service_name),
    )
    monkeypatch.setattr(
        compose_ops,
        "write_deployment_auth_marker",
        lambda _context, mode="external": None,
    )

    args = argparse.Namespace(skip_preflight=False, skip_pull=True, health_timeout=90, log_tail_lines=40)
    assert update_module.run_update(context, args) == 0
    assert "scamscreener-redis" in waits
    assert "marketguard-hub" in waits
    assert compose_calls == [
        ["ps", "-q", "scamscreener-hub"],
        ["build"],
        ["up", "-d", "--remove-orphans"],
        ["up", "-d"],
        ["up", "-d", "--force-recreate", "caddy"],
        ["ps"],
    ]


_ENV_FILE = """\
DUPLICATE=first
DUPLICATE=last
COMMENTED=true # shared cache
QUOTED="with # inside" # comment
SINGLE='with # inside'
GLUED=no#comment
LEADING=#hash
SPACED = value with spaces\x20\x20
export EXPORTED=yes
BACKTICKS=`kept`
EMPTY=
"""
# What `docker compose config` makes of the file above.
_ENV_VALUES = {
    "DUPLICATE": "last",
    "COMMENTED": "true",
    "QUOTED": "with # inside",
    "SINGLE": "with # inside",
    "GLUED": "no#comment",
    "LEADING": "#hash",
    "SPACED": "value with spaces",
    "EXPORTED": "yes",
    "BACKTICKS": "`kept`",
    "EMPTY": "",
}


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
def test_scripts_read_the_env_file_like_docker_compose(tmp_path: Path, line_end: str) -> None:
    """A different reading let preflight pass and then took the API offline."""
    compose_ops = _load_script_module("scamscreener_compose_env_test", "update.py").compose_ops
    env_file = tmp_path / "test.env"
    env_file.write_bytes(_ENV_FILE.replace("\n", line_end).encode())
    script = (_ROOT / "scripts" / "preflight.sh").read_text(encoding="utf-8")
    function = script[script.index("read_env_value() {") : script.index("require_non_empty_env() {")]
    reads = "\n".join(f"read_env_value {key}" for key in _ENV_VALUES)
    preflight = subprocess.run(
        ["bash", "-c", f'ENV_FILE="$1"\n{function}\n{reads}', "bash", str(env_file)],
        check=True,
        text=True,
        capture_output=True,
    )

    assert {key: compose_ops.read_env_value(env_file, key) for key in _ENV_VALUES} == _ENV_VALUES
    assert dict(zip(_ENV_VALUES, preflight.stdout.split("\n"))) == _ENV_VALUES
    assert compose_ops.read_env_value(env_file, "MISSING") == ""


def test_preflight_needs_the_number_of_the_admin(tmp_path: Path) -> None:
    """The hub would refuse to start without it, so say so while the old release is still running."""
    env_file = tmp_path / "test.env"
    env_file.write_text(
        (_ROOT / ".env.example").read_text(encoding="utf-8")
        + "TRAINING_HUB_ADMIN_SUBJECTS=1001, 1002\n"
        + "TRAINING_HUB_GITHUB_OAUTH_CLIENT_ID=id\n"
        + "TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET=secret\n"
        + "TRAINING_HUB_GITHUB_OAUTH_ALLOWED_LOGINS=*\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    docker.chmod(0o755)

    def _preflight() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(_ROOT / "scripts" / "preflight.sh")],
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "ENV_FILE": str(env_file)},
            text=True,
            capture_output=True,
        )

    result = _preflight()
    assert result.returncode == 0, result.stderr

    for wrong in ("", "admin", ",", "1001 1002"):
        with env_file.open("a", encoding="utf-8") as handle:
            handle.write(f"TRAINING_HUB_ADMIN_SUBJECTS={wrong}\n")
        result = _preflight()
        assert result.returncode == 1
        assert "TRAINING_HUB_ADMIN_SUBJECTS" in result.stderr

    with env_file.open("a", encoding="utf-8") as handle:
        handle.write("TRAINING_HUB_ADMIN_SUBJECTS=1001\nTRAINING_HUB_RETENTION_AUTO_ENABLED=false\n")
    result = _preflight()
    assert result.returncode == 1
    assert "TRAINING_HUB_RETENTION_AUTO_ENABLED" in result.stderr


def test_auth_probe_asks_like_a_visitor_behind_the_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the proxy headers the hub redirects every path to HTTPS, which looked like legacy login."""
    import http.server
    import threading

    compose_ops = _load_script_module("scamscreener_probe_test", "update.py").compose_ops
    seen: list[tuple[str, str]] = []

    class _Hub(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - name given by http.server
            seen.append((self.headers["Host"], self.headers["X-Forwarded-Proto"]))
            self.send_response(404 if seen[-1] == ("hub.example.com", "https") else 307)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Hub)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def _run_command(command: list[str], *, cwd: Path, capture_output: bool = False) -> object:
        assert command[:4] == ["docker", "exec", "hub-container", "python"]
        return subprocess.run(
            [sys.executable, *command[4:]],
            env={"PORT": str(server.server_port), "TRAINING_HUB_PUBLIC_BASE_URL": "https://hub.example.com"},
            check=True,
            text=True,
            capture_output=True,
        )

    monkeypatch.setattr(compose_ops, "service_container_id", lambda _context, _name: "hub-container")
    monkeypatch.setattr(compose_ops, "run_command", _run_command)
    try:
        assert compose_ops.detect_running_auth_mode(_compose_context(compose_ops, tmp_path)) == "external"
    finally:
        server.shutdown()
        server.server_close()
    assert len(seen) == 2


def test_failed_update_names_the_way_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    update_module = _load_script_module("scamscreener_update_failure_test", "update.py")
    compose_ops = update_module.compose_ops

    def _run_compose(_context: object, args: list[str], *, capture_output: bool = False) -> object:
        if args[0] == "up":
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "external")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "external")
    monkeypatch.setattr(compose_ops, "run_compose", _run_compose)

    with pytest.raises(subprocess.CalledProcessError):
        update_module.run_update(
            _compose_context(compose_ops, tmp_path),
            argparse.Namespace(skip_preflight=True, skip_pull=True, health_timeout=1, log_tail_lines=1),
        )
    assert "run this script again" in capsys.readouterr().err


def test_update_works_right_after_an_interrupted_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose only finishes the half replaced containers in its first run and leaves them stopped."""
    update_module = _load_script_module("scamscreener_update_interrupted_test", "update.py")
    compose_ops = update_module.compose_ops
    starts: list[list[str]] = []

    def _run_compose(_context: object, args: list[str], *, capture_output: bool = False) -> object:
        if args[0] == "up":
            starts.append(args)
        return SimpleNamespace(stdout="running-container" if args[0] == "ps" and len(starts) >= 2 else "")

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "unavailable")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "external")
    monkeypatch.setattr(compose_ops, "write_deployment_auth_marker", lambda _context, _mode="external": None)
    monkeypatch.setattr(compose_ops, "run_compose", _run_compose)
    monkeypatch.setattr(compose_ops, "run_command", lambda *_args, **_kwargs: SimpleNamespace(stdout="healthy"))

    args = argparse.Namespace(skip_preflight=True, skip_pull=True, health_timeout=1, log_tail_lines=1)
    assert update_module.run_update(_compose_context(compose_ops, tmp_path), args) == 0


def test_named_project_never_touches_volumes_of_other_stacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compose_ops = _load_script_module("scamscreener_volumes_test", "compose_ops.py")
    context = _compose_context(compose_ops, tmp_path)
    context.env_file.write_text("COMPOSE_PROJECT_NAME=fresh\n", encoding="utf-8")
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    volumes = ["edge_caddy_data", "staging_scamscreener_data", "other_scamscreener_data"]
    monkeypatch.setattr(compose_ops, "list_docker_volumes", lambda *, cwd: volumes)

    assert compose_ops.resolve_named_volumes(context) == {}

    volumes.append("fresh_scamscreener_data")
    assert compose_ops.resolve_named_volumes(context) == {"scamscreener_data": "fresh_scamscreener_data"}


def test_update_rejects_running_legacy_local_auth_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    update_module = _load_script_module("scamscreener_update_legacy_auth_test", "update.py")
    compose_ops = update_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "preflight.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "local")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "")

    with pytest.raises(RuntimeError, match="migrate.md"):
        update_module.run_update(
            context,
            argparse.Namespace(skip_preflight=False, skip_pull=False, health_timeout=90, log_tail_lines=40),
        )


def test_update_allows_runtime_probe_mismatch_when_external_marker_exists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    update_module = _load_script_module("scamscreener_update_marker_override_test", "update.py")
    compose_ops = update_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "preflight.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "local")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "external")
    monkeypatch.setattr(
        compose_ops,
        "run_command",
        lambda command, *, cwd, capture_output=False: SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "wait_for_service_health",
        lambda _context, service_name, timeout_seconds, **_kwargs: None,
    )
    monkeypatch.setattr(
        compose_ops,
        "write_deployment_auth_marker",
        lambda _context, mode="external": None,
    )

    result = update_module.run_update(
        context,
        argparse.Namespace(skip_preflight=False, skip_pull=True, health_timeout=90, log_tail_lines=40),
    )

    assert result == 0
    captured = capsys.readouterr()
    assert "deployment marker says OAuth/OIDC is already active" in captured.err


def test_caddyfile_routes_marketguard_hub() -> None:
    caddyfile = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text(encoding="utf-8")

    # Not /market*, which takes /marketplace and the like as well.
    assert "@market path /market /market/*" in caddyfile
    assert "uri strip_prefix /market" in caddyfile
    assert "import backend marketguard-hub:8082" in caddyfile
    assert "/api/v1/ready" in caddyfile


def test_caddyfile_names_the_client_itself() -> None:
    """The first entry of X-Forwarded-For comes from the visitor, who can put anything there."""
    caddyfile = (_ROOT / "Caddyfile").read_text(encoding="utf-8")

    assert "request_header @known_client X-Forwarded-For {client_ip}" in caddyfile
    assert "trusted_proxies_strict" in caddyfile
    # If the edge proxy only names Cloudflare, that has to do, or all visitors would share one rate limit.
    # Only the last entry: the visitor cannot put anything behind what the edge proxy appends.
    assert "@known_client not client_ip private_ranges" in caddyfile
    assert "vars_regexp last {http.request.header.X-Forwarded-For} ([^,\\s]+)\\s*$" in caddyfile
    assert "request_header @hidden_client X-Forwarded-For {re.last.1}" in caddyfile
    assert "header_up X-Forwarded-For {http.request.header.X-Forwarded-For}" in caddyfile


def test_caddyfile_gives_up_on_requests_that_never_finish() -> None:
    """Clients that sent a byte now and then could keep any number of connections open, at Caddy and at the apps."""
    lines = [line.strip() for line in (_ROOT / "Caddyfile").read_text(encoding="utf-8").splitlines()]

    assert "read_body 10m" in lines[lines.index("timeouts {") : lines.index(":80 {")]


def test_caddyfile_blocks_internal_routes_before_it_routes_anything() -> None:
    caddyfile = (_ROOT / "Caddyfile").read_text(encoding="utf-8")
    blocked = next(line.split() for line in caddyfile.splitlines() if line.strip().startswith("@internal path"))

    assert set(blocked[2:]) == {
        "/api/v1/health",
        "/api/v1/metrics",
        "/api/internal/*",
        "/internal/*",
        "/market/internal/*",
    }
    # `respond` outside of a `handle` is sorted behind every `handle` and never runs.
    assert caddyfile.index("handle @internal {") < caddyfile.index('respond @public "Forbidden" 403')
    assert caddyfile.index('respond @public "Forbidden" 403') < caddyfile.index("handle @market {")


def _compose_services() -> dict[str, dict]:
    return yaml.safe_load((_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


def test_scripts_reach_the_services_of_every_profile() -> None:
    compose_ops = _load_script_module("scamscreener_profiles_test", "compose_ops.py")
    profiles = {profile for service in _compose_services().values() for profile in service.get("profiles", [])}

    assert set(compose_ops.ALL_PROFILES) == {"--profile", *profiles}


def test_image_does_not_depend_on_the_umask_of_the_checkout() -> None:
    """With umask 077, git writes files that only their owner can read, and the apps run as another user."""
    steps = (_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copied = [step.split()[1] for step in steps if step.startswith("COPY ") and step.split()[1].isalpha()]

    make_readable = steps.index(f"RUN chmod -R a+rX {' '.join(copied)}")
    assert not any(step.startswith("COPY ") for step in steps[make_readable:])


def test_containers_only_get_the_secrets_they_use() -> None:
    hub_secrets = {
        "TRAINING_HUB_SECRET_KEY",
        "TRAINING_HUB_GITHUB_OAUTH_CLIENT_SECRET",
        "TRAINING_HUB_AUTHELIA_OIDC_CLIENT_SECRET",
        "TRAINING_HUB_SMTP_PASSWORD",
    }
    secrets = hub_secrets | {
        "MARKETGUARD_HYPIXEL_API_KEY",
        "MARKETGUARD_DATABASE_URL",
        "MARKETGUARD_DB_PASSWORD",
        "MARKETGUARD_REDIS_PASSWORD",
        "MARKETGUARD_REDIS_URL",
        "TRAINING_HUB_DATABASE_URL",
        "TRAINING_HUB_DB_PASSWORD",
    }
    services = _compose_services()

    def _received(name: str) -> set[str]:
        if "env_file" not in services[name]:
            return set()
        return {secret for secret in secrets if services[name]["environment"].get(secret, "from env_file") != ""}

    assert _received("caddy") == set()
    assert _received("marketguard-hub") == set()
    assert _received("scamscreener-redis") == set()
    assert _received("scamscreener-api").isdisjoint(hub_secrets)
    assert _received("scamscreener-hub").isdisjoint({"MARKETGUARD_HYPIXEL_API_KEY"})
    assert _received("scamscreener-hub") >= hub_secrets


@pytest.mark.parametrize(
    "service", ["scamscreener-redis", "scamscreener-hub", "scamscreener-api", "marketguard-hub", "caddy"]
)
def test_containers_drop_their_capabilities(service: str) -> None:
    compose_service = _compose_services()[service]

    assert compose_service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in compose_service["security_opt"]


def test_one_broken_service_does_not_keep_the_proxy_down() -> None:
    services = _compose_services()

    assert services["caddy"]["depends_on"] == ["scamscreener-hub", "scamscreener-api", "marketguard-hub"]
    assert "depends_on" not in services["marketguard-hub"]


def test_every_app_behind_caddy_trusts_its_address() -> None:
    services = _compose_services()
    caddy_ip = services["caddy"]["networks"]["scamscreener_net"]["ipv4_address"]

    for name in ("scamscreener-hub", "scamscreener-api", "marketguard-hub"):
        assert services[name]["environment"]["SCAMSCREENER_EXTRA_TRUSTED_PROXIES"] == caddy_ip


def test_compose_marketguard_hub_healthcheck_uses_allowed_host_header() -> None:
    compose_file = (Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8")

    assert "/internal/health" in compose_file
    assert "headers={'Host': host, 'X-Forwarded-Proto': 'https'}" in compose_file


def test_reset_aborts_without_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_module = _load_script_module("scamscreener_reset_abort_test", "reset.py")
    compose_ops = reset_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)

    compose_calls: list[list[str]] = []

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(reset_module, "_confirm_reset", lambda _skip_prompt, **_kwargs: False)
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: compose_calls.append(args) or SimpleNamespace(stdout=""),
    )

    with pytest.raises(RuntimeError, match="Reset aborted by user."):
        reset_module.run_reset(context, argparse.Namespace(yes=False, prune_images=False))

    assert compose_calls == []


def test_reset_runs_down_with_volumes_and_optional_image_prune(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_module = _load_script_module("scamscreener_reset_run_test", "reset.py")
    compose_ops = reset_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)

    compose_calls: list[list[str]] = []

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(reset_module, "_confirm_reset", lambda _skip_prompt, **_kwargs: True)
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: compose_calls.append(args) or SimpleNamespace(stdout=""),
    )

    assert reset_module.run_reset(context, argparse.Namespace(yes=True, prune_images=True)) == 0
    assert compose_calls == [
        # Every profile: a Redis that is switched off by now would otherwise keep the data volume alive.
        ["--profile", "marketguard-redis", "down", "--volumes", "--remove-orphans", "--rmi", "local"],
        ["ps"],
    ]


def test_migrate_backs_up_state_and_restarts_with_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    migrate_module = _load_script_module("scamscreener_migrate_run_test", "migrate.py")
    compose_ops = migrate_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)
    (tmp_path / "scripts").mkdir(exist_ok=True)
    (tmp_path / "scripts" / "preflight.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    compose_calls: list[list[str]] = []
    command_calls: list[list[str]] = []
    update_calls: list[argparse.Namespace] = []
    order: list[str] = []

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "deployment_state_exists", lambda _context: True)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "local")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "")
    monkeypatch.setattr(
        compose_ops,
        "resolve_named_volumes",
        lambda _context: {
            "scamscreener_data": "project_scamscreener_data",
            "scamscreener_db_data": "project_scamscreener_db_data",
        },
    )
    monkeypatch.setattr(compose_ops, "backup_repo_tree", lambda _context, destination_dir: destination_dir / "repo")
    monkeypatch.setattr(
        compose_ops,
        "backup_named_volume",
        lambda volume_name, destination_dir, archive_name, *, cwd: order.append(archive_name),
    )
    monkeypatch.setattr(
        compose_ops,
        "run_command",
        lambda command, *, cwd, capture_output=False: command_calls.append(command) or SimpleNamespace(stdout=""),
    )
    monkeypatch.setattr(
        compose_ops,
        "run_compose",
        lambda _context, args, *, capture_output=False: (
            compose_calls.append(args) or order.append("down") or SimpleNamespace(stdout="")
        ),
    )
    monkeypatch.setattr(
        migrate_module.update_script,
        "run_update",
        lambda _context, args: update_calls.append(args) or 0,
    )

    backup_dir = tmp_path / "backups"
    result = migrate_module.run_migrate(
        context,
        argparse.Namespace(
            skip_preflight=False,
            skip_pull=True,
            health_timeout=75,
            log_tail_lines=55,
            backup_dir=backup_dir,
        ),
    )

    assert result == 0
    assert command_calls == [["bash", str(tmp_path / "scripts" / "preflight.sh")]]
    assert compose_calls == [["--profile", "marketguard-redis", "down", "--remove-orphans"]]
    # Files copied from a running MariaDB cannot be restored.
    assert order == ["down", "scamscreener-data-pre-oauth.tar.gz", "scamscreener-db-pre-oauth.tar.gz"]
    # The archives hold password hashes, the database root password and the session key.
    assert backup_dir.stat().st_mode & 0o777 == 0o700
    assert len(update_calls) == 1
    assert update_calls[0].skip_preflight is True
    assert update_calls[0].skip_pull is True
    assert update_calls[0].health_timeout == 75
    assert update_calls[0].log_tail_lines == 55
    assert (backup_dir / "manifest.json").is_file()


def test_migrate_rejects_already_external_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    migrate_module = _load_script_module("scamscreener_migrate_external_test", "migrate.py")
    compose_ops = migrate_module.compose_ops
    context = _compose_context(compose_ops, tmp_path)

    monkeypatch.setattr(compose_ops, "require_command", lambda _name: None)
    monkeypatch.setattr(compose_ops, "deployment_state_exists", lambda _context: True)
    monkeypatch.setattr(compose_ops, "detect_running_auth_mode", lambda _context: "external")
    monkeypatch.setattr(compose_ops, "read_deployment_auth_marker", lambda _context: "")

    with pytest.raises(RuntimeError, match="scripts/update.py"):
        migrate_module.run_migrate(
            context,
            argparse.Namespace(
                skip_preflight=True,
                skip_pull=False,
                health_timeout=75,
                log_tail_lines=55,
                backup_dir=tmp_path / "backups",
            ),
        )


def _compose_context(compose_ops_module, tmp_path: Path, *, env_contents: str = "TRAINING_HUB_ENV=production\n"):
    compose_file = tmp_path / "docker-compose.yml"
    env_file = tmp_path / ".env.production"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    env_file.write_text(env_contents, encoding="utf-8")
    return compose_ops_module.ComposeContext(
        repo_root=tmp_path,
        compose_file=compose_file,
        env_file=env_file,
    )


def _load_script_module(module_name: str, filename: str):
    scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    script_path = scripts_dir / filename
    spec = spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
