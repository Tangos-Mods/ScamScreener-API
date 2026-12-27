"""What strangers can make the hub do: bodies, storage, statistics and slow rules."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.training_hub.core import scrub_matching, training_data, upload_workflow
from app.training_hub.core.common import _address_group, _request_client_ip
from app.training_hub.core.content_scrubbing import _create_content_scrub_rule
from app.training_hub.core.recovery import _run_retention_cleanup
from app.training_hub.http import live_api_metrics, persistent_api_metrics
from app.training_hub.http.body_limit import RequestBodyLimitMiddleware
from app.training_hub.http.live_api_metrics import LiveApiRequestMetrics
from app.training_hub.http.persistent_api_metrics import PersistentApiMetricsRecorder
from app.training_hub.infra import db as sqlite3
from tests.training_hub_support import (
    Hub,
    anonymous_headers,
    anonymous_upload,
    case_payload,
    confirm_admin,
    csrf_token,
    encode_cases,
    hub,  # noqa: F401
    mariadb_only,
)

MEGABYTE = 1024 * 1024


async def _request(
    app: Any, path: str, chunks: AsyncIterator[bytes], headers: dict[str, str]
) -> tuple[int, dict[bytes, bytes], int]:
    """Send a request without a server in between. Returns status, headers and how many bytes the app read."""
    read = 0
    sent: list[dict[str, Any]] = []

    async def _receive() -> dict[str, Any]:
        nonlocal read
        try:
            chunk = await anext(chunks)
        except StopAsyncIteration:
            return {"type": "http.request", "body": b"", "more_body": False}
        read += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def _send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")] + [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("203.0.113.9", 5000),
        "server": ("testserver", 80),
        "state": {},
    }
    await app(scope, _receive, _send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    assert sum(message["type"] == "http.response.start" for message in sent) == 1
    return start["status"], dict(start["headers"]), read


async def _fields(count: int) -> AsyncIterator[bytes]:
    for index in range(count):
        yield b"&f%d=" % index + b"x" * (512 * 1024)


FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded", "origin": "http://testserver"}


@pytest.mark.parametrize("path", ["/logout", "/account/clients/link", "/admin/backups/restore", "/dashboard/upload", "/nowhere"])
def test_a_stranger_cannot_make_the_hub_read_a_large_form(hub: Hub, path: str) -> None:
    status, _, read = asyncio.run(_request(hub.create_app(), path, _fields(64), FORM_HEADERS))

    assert status in (303, 404, 413)
    assert read <= MEGABYTE


@pytest.mark.parametrize("path", ["/logout", "/admin/backups/restore", "/dashboard/upload"])
def test_an_announced_size_above_the_limit_is_refused_unread(hub: Hub, path: str) -> None:
    app = hub.with_settings(backup_restore_max_bytes=20 * MEGABYTE).create_app()
    headers = {**FORM_HEADERS, "content-length": str(200 * MEGABYTE)}

    status, response_headers, read = asyncio.run(_request(app, path, _fields(400), headers))

    assert (status, read) == (413 if path == "/logout" else 303, 0)
    # A client that is still sending has to be able to read the answer.
    assert b"connection" not in response_headers


@pytest.mark.parametrize(
    ("path", "limit"), [("/dashboard/upload", 5 * MEGABYTE), ("/admin/backups/restore", 20 * MEGABYTE)]
)
def test_the_page_explains_a_file_that_is_too_large(hub: Hub, path: str, limit: int) -> None:
    app = hub.with_settings(max_upload_bytes=5 * MEGABYTE, backup_restore_max_bytes=20 * MEGABYTE).create_app()
    client = TestClient(app)
    hub.login(client, hub.add_user("owner", admin=True))
    cookie = "; ".join(f"{item.name}={item.value}" for item in client.cookies.jar)
    headers = {**FORM_HEADERS, "content-length": str(30 * MEGABYTE), "cookie": cookie}

    status, _, read = asyncio.run(_request(app, path, _fields(60), headers))
    assert (status, read) == (413, 0)

    response = client.post(
        path, headers={"content-length": str(30 * MEGABYTE), "origin": "http://testserver"}, content=b"unread"
    )
    assert response.status_code == 413
    assert "text/html" in response.headers["content-type"] and "no-store" in response.headers["cache-control"]
    assert f"The file is bigger than the limit of {limit // MEGABYTE} MB." in response.text
    assert "content-security-policy" in response.headers


def test_only_admins_can_send_a_backup(hub: Hub) -> None:
    client = TestClient(hub.create_app(), follow_redirects=False)
    hub.add_user("owner", admin=True)
    hub.login(client, hub.add_user("alice"))
    files = {"backup_file": ("backup.tar.gz", b"x" * 1000, "application/gzip")}

    response = client.post("/admin/backups/restore", files=files)
    assert response.status_code == 403
    assert "Admin access required." in response.text

    client.cookies.clear()
    response = client.post("/admin/backups/restore", files=files)
    assert (response.status_code, response.headers["location"]) == (303, "/login")
    assert "no-store" in response.headers["cache-control"]


def test_large_files_of_admins_wait_on_the_data_volume(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    before = tempfile.tempdir
    directories = []
    original = tempfile.TemporaryFile
    monkeypatch.setattr(
        tempfile, "TemporaryFile", lambda *args, **kwargs: directories.append(tempfile.gettempdir()) or original(*args, **kwargs)
    )
    with TestClient(hub.create_app()) as client:
        hub.login(client, hub.add_user("owner", admin=True))
        confirm_admin(hub.settings, client)
        response = client.post(
            "/admin/backups/restore",
            data={"csrf_token": csrf_token(client)},
            files={"backup_file": ("backup.tar.gz", b"x" * (3 * MEGABYTE), "application/gzip")},
        )
        assert response.status_code == 400
        assert "not a readable backup archive" in response.text
        assert str(hub.settings.storage_dir / "tmp") in directories
    assert tempfile.tempdir == before


def test_uploads_up_to_the_limit_still_work(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    hub.login(client, hub.add_user("alice"))
    token = csrf_token(client)
    text = "x" * 900_000

    def _send(count: int) -> int:
        payload = encode_cases(*(case_payload(f"case-{count}-{index}", text) for index in range(count)))
        files = {"training_file": ("cases.jsonl", payload, "application/x-ndjson")}
        return client.post("/dashboard/upload", data={"csrf_token": token}, files=files).status_code

    assert _send(5) == 201
    assert _send(7) == 413


@pytest.mark.parametrize("pause_seconds", [30, 0.01], ids=["stops", "trickles"])
def test_a_body_that_does_not_arrive_in_time_is_given_up(pause_seconds: float) -> None:
    async def _app(scope: Any, receive: Any, send: Any) -> None:
        body = b"".join([chunk async for chunk in Request(scope, receive).stream()])
        raise AssertionError(f"read {body!r}")

    async def _slow() -> AsyncIterator[bytes]:
        while True:
            yield b"a"
            await asyncio.sleep(pause_seconds)

    async def _app_with_error_page(scope: Any, receive: Any, send: Any) -> None:
        try:
            await _app(scope, receive, send)
        except AssertionError:
            raise
        except Exception:
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"internal details"})

    app = RequestBodyLimitMiddleware(_app_with_error_page, limit_for=lambda path: 1000, idle_timeout_seconds=0.05)
    started = time.monotonic()
    status, _, _ = asyncio.run(_request(app, "/logout", _slow(), FORM_HEADERS))

    assert status == 408
    assert time.monotonic() - started < 5


def test_a_slow_but_steady_upload_may_take_longer() -> None:
    async def _app(scope: Any, receive: Any, send: Any) -> None:
        body = b"".join([chunk async for chunk in Request(scope, receive).stream()])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": str(len(body)).encode()})

    async def _steady() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"a" * 10_000
            await asyncio.sleep(0.03)

    app = RequestBodyLimitMiddleware(_app, limit_for=lambda path: None, idle_timeout_seconds=0.2)
    status, _, read = asyncio.run(_request(app, "/api/v1/client/uploads", _steady(), {}))

    assert (status, read) == (200, 100_000)


def test_the_body_timeout_does_not_limit_the_answer() -> None:
    async def _slow_app(scope: Any, receive: Any, send: Any) -> None:
        assert (await receive())["body"] == b"a=1"
        assert not (await receive())["more_body"]
        # Starlette waits here for a disconnect while a page is still being built.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(receive(), 0.2)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def _run() -> list[dict[str, Any]]:
        messages = iter([{"type": "http.request", "body": b"a=1", "more_body": True}, {"type": "http.request", "body": b"", "more_body": False}])
        sent: list[dict[str, Any]] = []

        async def _receive() -> dict[str, Any]:
            for message in messages:
                return message
            await asyncio.sleep(30)
            raise AssertionError

        async def _send(message: dict[str, Any]) -> None:
            sent.append(message)

        app = RequestBodyLimitMiddleware(_slow_app, limit_for=lambda path: 1000, idle_timeout_seconds=0.05)
        await app({"type": "http", "path": "/logout", "headers": []}, _receive, _send)
        return sent

    assert asyncio.run(_run())[0]["status"] == 200


def test_the_mod_gets_the_known_answer_for_large_or_interrupted_uploads(hub: Hub) -> None:
    app = hub.with_settings(max_upload_bytes=MEGABYTE).create_app()
    payload = b"x" * (MEGABYTE + 1)
    response = TestClient(app).post(
        "/api/v1/client/uploads/anonymous", content=payload, headers=anonymous_headers("client-1", payload)
    )
    assert (response.status_code, response.json()) == (413, {"detail": f"File exceeds limit ({MEGABYTE} bytes)."})


# --- Uploads at the same time


def test_only_a_few_uploads_are_processed_at_once(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    running = peak = 0
    lock = threading.Lock()
    original = upload_workflow._parse_training_upload_payload

    def _parse(payload: bytes) -> Any:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return original(payload)

    monkeypatch.setattr(upload_workflow, "_parse_training_upload_payload", _parse)
    client = TestClient(hub.create_app())

    def _send(index: int) -> int:
        return anonymous_upload(client, f"client-{index}", encode_cases(case_payload(f"case-{index}"))).status_code

    with ThreadPoolExecutor(max_workers=10) as executor:
        assert list(executor.map(_send, range(20))) == [201] * 20
    assert peak <= 2


def test_uploads_are_sent_away_when_too_many_wait(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    original = upload_workflow._parse_training_upload_payload
    monkeypatch.setattr(
        upload_workflow, "_parse_training_upload_payload", lambda payload: release.wait(20) and original(payload)
    )
    app = hub.create_app()
    client = TestClient(app)

    def _send(index: int) -> Any:
        return anonymous_upload(client, f"client-{index}", encode_cases(case_payload(f"case-{index}")))

    with ThreadPoolExecutor(max_workers=22) as executor:
        waiting = [executor.submit(_send, index) for index in range(22)]
        deadline = time.monotonic() + 15
        while app.state.upload_queue._pending < 22 and time.monotonic() < deadline:
            time.sleep(0.01)
        refused = _send(99)
        release.set()
        assert [future.result().status_code for future in waiting] == [201] * 22
    assert (refused.status_code, refused.headers["retry-after"]) == (503, "10")
    assert _send(100).status_code == 201


# --- Storage


def _accept(hub: Hub, client_id: str, payload: bytes, source_ip: str = "203.0.113.9") -> str:
    result = upload_workflow._accept_training_upload(
        hub.settings, client_id=client_id, payload=payload, original_name="a.jsonl", source_ip=source_ip, user_agent=""
    )
    return str(result.get("error") or result["status"])


def test_one_address_cannot_fill_the_storage_with_new_client_ids(hub: Hub) -> None:
    limited = hub.with_settings(max_upload_bytes_per_day_per_ip=250_000)

    def _send(index: int, source_ip: str) -> str:
        return _accept(limited, f"client-{source_ip}-{index}", encode_cases(case_payload(f"case-{index}", "x" * 100_000)), source_ip)

    refused = "Daily upload size limit reached for your IP."
    assert [_send(index, "203.0.113.9") for index in range(3)] == ["accepted", "accepted", refused]
    assert _send(4, "203.0.113.10") == "accepted"
    # Most IPv6 lines have a whole /56 network, and every address in it can be used.
    assert [_send(index, f"2001:db8:0:1{index}::1") for index in range(10, 13)] == ["accepted", "accepted", refused]
    assert _send(14, "2001:db8:0:210::1") == "accepted"


def test_cleaning_up_addresses_does_not_reset_the_daily_limit(hub: Hub) -> None:
    limited = hub.with_settings(max_uploads_per_day_per_ip=1, retention_ip_days=1)
    assert _accept(limited, "client-1", encode_cases(case_payload("case-1"))) == "accepted"
    _run_retention_cleanup(limited.settings)
    assert _accept(limited, "client-2", encode_cases(case_payload("case-2"))) == "Daily upload count limit reached for your IP."


def test_quotas_count_what_is_stored(hub: Hub) -> None:
    """Text outside ASCII takes three times the space of the request."""
    payload = encode_cases(case_payload("case-1", "ä" * 100_000)).replace(b"\\u00e4", "ä".encode())
    limited = hub.with_settings(max_upload_bytes_per_day_per_user=400_000)

    assert len(payload) < 250_000
    assert _accept(limited, "client-1", payload) == "Daily upload size limit reached for this client ID."


@pytest.mark.parametrize("counted_by", ["client", "address"])
def test_quarantined_cases_count_even_when_the_rest_is_a_duplicate(hub: Hub, counted_by: str) -> None:
    owner = hub.add_user("owner", admin=True)
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=owner, pattern_text="secret", match_mode="contains", use_regex=False
    )
    option = "max_uploads_per_day_per_user" if counted_by == "client" else "max_uploads_per_day_per_ip"
    limited = hub.with_settings(**{option: 3})

    def _upload(number: int) -> str:
        return _accept(limited, "client-1", encode_cases(case_payload("harmless"), case_payload(f"case-{number}", f"secret {number}")))

    results = [_upload(number) for number in range(5)]
    assert results[:3] == ["accepted", "duplicate", "duplicate"]
    assert all("Daily upload count limit reached" in result for result in results[3:])
    assert len(list(hub.settings.quarantine_dir.iterdir())) == 3
    # Sending a known file again costs nothing.
    assert _upload(1) == "duplicate"

    stored = int(hub.scalar("SELECT SUM(size_bytes) FROM uploads")) + int(
        hub.scalar("SELECT SUM(size_bytes) FROM upload_quarantine_files")
    )
    full = hub.with_settings(global_upload_storage_cap_bytes=stored + 100)
    assert _accept(full, "client-2", encode_cases(case_payload("case-9"))) == "Global upload storage capacity reached."


@pytest.mark.parametrize(
    ("option", "limit", "refused"),
    [
        ("max_upload_bytes_per_day_per_user", 250_000, "Daily upload size limit reached for this client ID."),
        ("max_upload_cases_per_day_per_user", 5, "Daily case-count limit reached for this client ID."),
    ],
)
def test_quarantined_cases_count_with_their_size_and_number(hub: Hub, option: str, limit: int, refused: str) -> None:
    owner = hub.add_user("owner", admin=True)
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=owner, pattern_text="secret", match_mode="contains", use_regex=False
    )
    limited = hub.with_settings(**{option: limit})

    def _upload(number: int) -> str:
        held_back = case_payload(f"case-{number}", "secret" + "x" * 100_000)
        return _accept(limited, "client-1", encode_cases(case_payload(f"harmless-{number}"), held_back))

    assert [_upload(number) for number in range(3)] == ["accepted", "accepted", refused]


def test_uploads_leave_room_on_the_disk(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The database has the same disk by default, and it needs several times the size of the uploads."""
    disk = shutil.disk_usage(hub.settings.storage_dir)
    payload = encode_cases(case_payload("case-1"))

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: disk._replace(free=1024**3 - 1))
    assert _accept(hub, "client-1", payload) == "Global upload storage capacity reached."
    assert "the disk is almost full" in caplog.text

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: disk._replace(free=1024**3))
    assert _accept(hub, "client-1", payload) == "accepted"


def test_the_log_warns_before_the_storage_is_full(hub: Hub, caplog: pytest.LogCaptureFixture) -> None:
    limited = hub.with_settings(global_upload_storage_cap_bytes=500_000)
    for index in range(6):
        _accept(limited, f"client-{index}", encode_cases(case_payload(f"case-{index}", "x" * 100_000)))
    messages = [record.getMessage() for record in caplog.records if record.name == training_data.__name__]

    assert len([message for message in messages if "80 % full" in message]) == 1
    assert len([message for message in messages if "storage is full" in message]) == 2


# --- Addresses


@pytest.mark.parametrize(
    ("forwarded", "expected"),
    [
        ("198.51.100.7", "198.51.100.7"),
        ("198.51.100.7, 10.0.0.1", "198.51.100.7"),
        ("2001:DB8::0001", "2001:db8::1"),
        ("::ffff:198.51.100.7", "198.51.100.7"),
        ("x" * 200, "172.20.0.2"),
        ("'; DROP TABLE users", "172.20.0.2"),
        ("fe80::1%" + "a" * 100, "172.20.0.2"),
        ("", "172.20.0.2"),
    ],
)
def test_forwarded_values_that_are_no_address_are_ignored(hub: Hub, forwarded: str, expected: str) -> None:
    settings = hub.with_settings(trusted_proxies={"172.20.0.2"}).settings
    scope = {"type": "http", "client": ("172.20.0.2", 1), "headers": [(b"x-forwarded-for", forwarded.encode())]}
    assert _request_client_ip(Request(scope), settings) == expected


def test_garbage_in_forwarded_for_does_not_break_an_upload(hub: Hub) -> None:
    client = TestClient(hub.with_settings(trusted_proxies={"*"}, enable_rate_limit=True).create_app())
    payload = encode_cases(case_payload("case-1"))
    assert anonymous_upload(client, "client-1", payload, **{"X-Forwarded-For": "y" * 300}).status_code == 201


def test_rate_limits_treat_an_ipv6_network_as_one_visitor(hub: Hub) -> None:
    assert _address_group("2001:db8:0:1ff:2:3:4:5") == _address_group("2001:db8:0:100::9") != _address_group("2001:db8:0:200::9")
    client = TestClient(hub.with_settings(trusted_proxies={"*"}, enable_rate_limit=True).create_app())

    def _send(index: int, network: str) -> int:
        payload = encode_cases(case_payload(f"case-{index}"))
        headers = {"X-Forwarded-For": f"{network}::{index + 1:x}"}
        return anonymous_upload(client, f"client-{index}", payload, **headers).status_code

    assert [_send(index, f"2001:db8:0:1{index:02x}") for index in range(13)] == [201] * 12 + [429]
    assert _send(20, "2001:db8:0:200") == 201


# --- Statistics


def test_invented_paths_do_not_grow_the_statistics() -> None:
    metrics = LiveApiRequestMetrics()
    for _ in range(50):
        metrics.finish_request(metrics.start_request("/api/v1/client/uploads/anonymous", "ScamScreener/2.3.0+1.21.5"))
    for index in range(5000):
        metrics.finish_request(metrics.start_request(f"/api/{index}/" + "x" * 5000, f"ScamScreener/{index}+{'1' * 5000}"))

    assert len(metrics._entry_total) <= live_api_metrics._MAX_TRACKED_ENTRIES
    assert set(metrics._entry_total) == set(metrics._entry_today) == set(metrics._entry_recent)
    assert max(len(endpoint) + len(agent) for endpoint, agent in metrics._entry_total) <= 320
    snapshot = metrics.snapshot()
    assert snapshot["totalSinceStart"] == sum(metrics._entry_total.values()) == 5050
    entries = {(entry["endpoint"], entry["agent"]): entry for entry in snapshot["entries"]}
    assert entries[("/api/v1/client/uploads/anonymous", "2.3.0 1.21.5")]["totalSinceStart"] == 50
    assert entries[live_api_metrics.OTHER_ENTRY]["requestsLast60s"] > 4000


def test_invented_paths_are_forgotten_while_nobody_looks_at_the_statistics(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = count()
    monkeypatch.setattr(live_api_metrics, "time", SimpleNamespace(monotonic=lambda: float(next(clock))))
    metrics = LiveApiRequestMetrics()
    for index in range(2000):
        metrics.finish_request(metrics.start_request(f"/api/{index}"))

    assert sum(len(recent) for recent in metrics._entry_recent.values()) <= live_api_metrics._MAX_TRACKED_ENTRIES


def test_long_paths_and_versions_do_not_stop_the_stored_statistics(hub: Hub) -> None:
    client = TestClient(hub.create_app())
    client.get("/api/" + "a" * 300)
    client.get("/api/v1/unknown", headers={"User-Agent": "ScamScreener/" + "9" * 300 + "+1.21"})
    client.get("/api/v1/unknown", headers={"User-Agent": "curl/8"})

    assert client.app.state.persistent_api_metrics.flush()
    assert hub.scalar("SELECT total_count FROM api_request_metric_bucket_totals WHERE bucket = 'public_api'") == 3
    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals") == 3


def test_a_failed_flush_does_not_lose_or_pile_up_requests(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = PersistentApiMetricsRecorder(hub.settings.database_path)
    with monkeypatch.context() as patch:
        patch.setattr(persistent_api_metrics, "_upsert_bucket_total", lambda *args: 1 / 0)
        for round_number in range(3):
            for index in range(500):
                recorder.record_request("public_api", f"/api/{round_number}/{index}", "curl")
            assert not recorder.flush()
    assert len(recorder._entry_pending) <= persistent_api_metrics._MAX_PENDING_ENTRIES + 1
    assert recorder.flush()
    assert hub.scalar("SELECT SUM(total_count) FROM api_request_metric_endpoint_totals") == 1500


def test_real_paths_are_counted_when_the_statistics_are_rarely_stored(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    """MarketGuard only stores its counts when somebody looks at them."""
    clock = {"day": 1}

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return cls(2026, 1, clock["day"], tzinfo=tz)

    monkeypatch.setattr(persistent_api_metrics, "datetime", _Clock)
    recorder = PersistentApiMetricsRecorder(hub.settings.database_path)
    paths = [f"/api/v1/marketguard/{name}" for name in ("bazaar", "players", "lowestbin")]
    for day in range(1, 41):
        clock["day"] = min(day, 28)
        for agent in range(5):
            for path in paths:
                recorder.record_request("public_api", path, f"ScamScreener/2.{agent}")
    for index in range(1000):
        recorder.record_request("public_api", f"/api/{index}", "curl")
    for path in paths:
        recorder.record_request("public_api", path, "ScamScreener/2.0")
    assert recorder.flush()

    totals = "SELECT SUM(total_count) FROM api_request_metric_endpoint_totals"
    daily = "SELECT SUM(request_count) FROM api_request_metric_endpoint_daily"
    for path in paths:
        assert hub.scalar(f"{totals} WHERE endpoint = ?", (path,)) == 201
        assert hub.scalar(f"{daily} WHERE endpoint = ?", (path,)) == 66
    assert hub.scalar(totals) == 40 * 15 + 1000 + 3
    assert hub.scalar(daily) == 13 * 15 + 1000 + 3
    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals") <= 129


def test_merged_statistics_of_all_buckets_add_up(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistent_api_metrics, "_MAX_STORED_ENTRIES", 100)
    monkeypatch.setattr(persistent_api_metrics, "_PERSISTENT_QUERY_LIMIT", 10)
    recorder = PersistentApiMetricsRecorder(hub.settings.database_path)
    for bucket, count in (("public_api", 120), ("client_api", 100)):
        for index in range(count):
            for _ in range(3 if index < 20 else 1):
                recorder.record_request(bucket, f"/api/{index}", "curl")
        recorder._next_trim = 0.0
        assert recorder.flush()

    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals") <= 100
    for column, table in (("total_count", "totals"), ("request_count", "daily")):
        assert hub.scalar(f"SELECT SUM({column}) FROM api_request_metric_endpoint_{table}") == 300
    other = "SELECT SUM(total_count) FROM api_request_metric_endpoint_totals WHERE endpoint = '(other)'"
    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals WHERE endpoint = '(other)'") == 2
    shown = {row["endpoint"]: row for row in recorder.snapshot()["entries"]}
    assert shown["(other)"]["totalSinceStart"] == shown["(other)"]["requestsToday"] == hub.scalar(other)


@mariadb_only
def test_two_processes_do_not_merge_the_same_surplus_twice(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistent_api_metrics, "_MAX_STORED_ENTRIES", 100)
    target = hub.settings.database_path
    PersistentApiMetricsRecorder(target)._ensure_schema()
    with sqlite3.connect(target) as connection:
        connection.executemany(
            "INSERT INTO api_request_metric_endpoint_totals (bucket, endpoint, agent, total_count, updated_at) VALUES (?, ?, ?, ?, ?)",
            [("public_api", f"/api/{index}", "curl", 1, "2026-01-01T00:00:00Z") for index in range(300)],
        )
        connection.commit()
    both_counted = threading.Barrier(2)

    class _Connection:
        def __init__(self, connection: Any) -> None:
            self.connection = connection
            self.waited = False

        def execute(self, statement: str, *args: Any) -> Any:
            result = self.connection.execute(statement, *args)
            if not self.waited:
                self.waited = True
                both_counted.wait(5)
            return result

        def executemany(self, *args: Any) -> Any:
            return self.connection.executemany(*args)

    def _merge() -> None:
        sqlite3.run_in_transaction(
            target, lambda connection: persistent_api_metrics._merge_rare_entries(_Connection(connection), target)
        )

    with ThreadPoolExecutor(2) as pool:
        for future in [pool.submit(_merge) for _ in range(2)]:
            future.result()

    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals") == 51
    assert hub.scalar("SELECT SUM(total_count) FROM api_request_metric_endpoint_totals") == 300


def test_surplus_statistics_of_the_past_are_merged(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistent_api_metrics, "_MAX_STORED_ENTRIES", 100)
    monkeypatch.setattr(persistent_api_metrics, "_TRIM_BATCH_SIZE", 150)
    recorder = PersistentApiMetricsRecorder(hub.settings.database_path)
    recorder._ensure_schema()
    with sqlite3.connect(hub.settings.database_path) as connection:
        connection.executemany(
            "INSERT INTO api_request_metric_endpoint_totals (bucket, endpoint, agent, total_count, updated_at) VALUES (?, ?, ?, ?, ?)",
            [("public_api", f"/api/{index}", "curl", 1, "2026-01-01T00:00:00Z") for index in range(400)],
        )
        connection.commit()

    for _ in range(4):
        recorder.record_request("public_api", "/api/v1/marketguard/health", "curl")
        assert recorder.flush()

    assert hub.scalar("SELECT COUNT(*) FROM api_request_metric_endpoint_totals") <= 100
    assert hub.scalar("SELECT SUM(total_count) FROM api_request_metric_endpoint_totals") == 404
    query = "SELECT total_count FROM api_request_metric_endpoint_totals WHERE endpoint = ?"
    assert hub.scalar(query, ("/api/v1/marketguard/health",)) == 4
    assert hub.scalar(query, ("(other)",)) >= 300


# --- Regex rules


def _add_regex_rule(hub: Hub, pattern: str) -> None:
    owner = hub.scalar("SELECT id FROM users WHERE username = 'owner'") or hub.add_user("owner", admin=True)
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=int(owner), pattern_text=pattern, match_mode="contains", use_regex=True
    )


def test_a_slow_regex_rule_cannot_freeze_the_hub(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(scrub_matching, "REGEX_TIME_LIMIT_SECONDS", 1.5)
    _add_regex_rule(hub, r"(\w+\s?)+discord\.gg")
    client = TestClient(hub.create_app())
    longest_pause = 0.0
    done = threading.Event()

    def _watch() -> None:
        nonlocal longest_pause
        while not done.is_set():
            started = time.monotonic()
            time.sleep(0.01)
            longest_pause = max(longest_pause, time.monotonic() - started)

    watcher = threading.Thread(target=_watch)
    watcher.start()
    started = time.monotonic()
    response = anonymous_upload(client, "client-1", encode_cases(case_payload("ok"), case_payload("slow", "a" * 60)))
    duration = time.monotonic() - started
    done.set()
    watcher.join()

    assert (response.status_code, response.json()["acceptedCases"], response.json()["quarantinedCases"]) == (201, 1, 1)
    assert duration < 4
    assert longest_pause < 1
    assert "took too long for 1 of 2 cases" in caplog.text
    assert "aaaa" not in caplog.text


def test_regex_and_plain_rules_are_counted_together(hub: Hub) -> None:
    _add_regex_rule(hub, r"discord\.gg/\w+")
    _create_content_scrub_rule(
        hub.settings.database_path, actor_user_id=1, pattern_text="secret", match_mode="contains", use_regex=False
    )
    cases = [
        case_payload("both", "secret discord.gg/abc discord.gg/def"),
        case_payload("none", "häää \ud83d\ude00 \ud800"),
        case_payload("plain", "secret secret"),
        case_payload("regex", "discord.gg/abc"),
    ]
    assert _accept(hub, "client-1", encode_cases(*cases)) == "accepted"

    assert [row["match_count"] for row in hub.rows("SELECT match_count FROM content_scrub_rules ORDER BY id")] == [3, 3]
    assert [row["case_id"] for row in hub.rows("SELECT case_id FROM training_cases")] == ["none"]
    assert "Quarantined 3 cases after 6 rule matches across 3 fields using 2 rules." in hub.scalar(
        "SELECT details FROM audit_logs WHERE action = 'upload.accepted'"
    )


def test_regex_matches_are_summed_up_per_rule() -> None:
    rules = [("contains", "gg"), ("contains", "o")]
    cases = [["gg", "no", "gg gg"], ["no"], ["yes"]]
    assert scrub_matching.find_regex_matches(rules, cases) == [[[0, 1, 2], [3, 1]], [[0], [0, 1]], [[], [0, 0]]]


def test_a_rule_process_without_a_result_sends_everything_to_quarantine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scrub_matching, "__file__", "/nonexistent.py")
    assert scrub_matching.find_regex_matches([("contains", "a")], [["a"], ["b"]]) == [None, None]
