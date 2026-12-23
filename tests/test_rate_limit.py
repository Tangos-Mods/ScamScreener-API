"""Request limits: counting, simultaneous clients and cleaning up old counters."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.training_hub.http import rate_limit
from app.training_hub.http.rate_limit import _DatabaseRateLimiter
from app.training_hub.infra import db as sqlite3

from tests.training_hub_support import Hub, hub, mariadb_only  # noqa: F401

WINDOW = 7200


@pytest.fixture(autouse=True)
def _fixed_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test must not start in one window and end in the next."""
    now = time.time()
    monkeypatch.setattr(rate_limit.time, "time", lambda: now)


def test_requests_above_the_limit_are_refused(hub: Hub) -> None:
    limiter = _DatabaseRateLimiter(hub.settings.database_path)

    results = [limiter.allow("ip:192.0.2.1", 3, WINDOW) for _ in range(5)]

    assert [allowed for allowed, _ in results] == [True, True, True, False, False]
    assert all(retry_after == 0 for allowed, retry_after in results if allowed)
    assert all(1 <= retry_after <= WINDOW for allowed, retry_after in results if not allowed)
    assert limiter.allow("ip:192.0.2.2", 3, WINDOW) == (True, 0)


def test_a_new_window_starts_from_zero(hub: Hub, monkeypatch: pytest.MonkeyPatch) -> None:
    limiter = _DatabaseRateLimiter(hub.settings.database_path)
    assert limiter.allow("ip:192.0.2.1", 1, 60)[0] is True
    allowed, retry_after = limiter.allow("ip:192.0.2.1", 1, 60)
    assert allowed is False

    later = rate_limit.time.time() + retry_after
    monkeypatch.setattr(rate_limit.time, "time", lambda: later)

    assert limiter.allow("ip:192.0.2.1", 1, 60)[0] is True


def test_new_clients_that_arrive_together_are_all_counted(hub: Hub) -> None:
    limiter = _DatabaseRateLimiter(hub.settings.database_path)
    threads = 8

    for round_number in range(15):
        barrier = threading.Barrier(threads)

        def _request(number: int) -> bool:
            barrier.wait()
            return limiter.allow(f"ip:{round_number}-{number}", 5, WINDOW)[0]

        with ThreadPoolExecutor(threads) as pool:
            assert all(pool.map(_request, range(threads)))

    assert hub.scalar("SELECT COUNT(*) FROM rate_limit_hits WHERE count = 1") == 15 * threads


def test_simultaneous_requests_of_one_client_cannot_pass_the_limit(hub: Hub) -> None:
    limiter = _DatabaseRateLimiter(hub.settings.database_path)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: limiter.allow("ip:192.0.2.1", 25, WINDOW)[0], range(60)))

    assert results.count(True) == 25


@mariadb_only
def test_a_client_does_not_wait_for_the_counter_of_another_one(hub: Hub) -> None:
    limiter = _DatabaseRateLimiter(hub.settings.database_path)
    limiter.allow("ip:192.0.2.1", 5, WINDOW)
    with sqlite3.connect(hub.settings.database_path) as other:
        other.execute(
            "UPDATE rate_limit_hits SET count = 2 WHERE bucket_key = 'ip:192.0.2.1' AND bucket_start = ?",
            (hub.scalar("SELECT bucket_start FROM rate_limit_hits"),),
        )
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(limiter.allow, "ip:192.0.2.2", 5, WINDOW).result(timeout=5) == (True, 0)
            assert pool.submit(
                _DatabaseRateLimiter(hub.settings.database_path).allow, "ip:192.0.2.3", 5, WINDOW
            ).result(timeout=5) == (True, 0)


def test_old_counters_are_deleted_at_most_once_a_minute(hub: Hub) -> None:
    now = int(rate_limit.time.time())
    for key, age in (("old", 3 * 3600), ("recent", 3600)):
        hub.execute(
            "INSERT INTO rate_limit_hits (bucket_key, bucket_start, count, updated_at) VALUES (?, ?, 1, '')", (key, now - age)
        )
    limiter = _DatabaseRateLimiter(hub.settings.database_path)

    limiter.allow("new", 5, WINDOW)
    assert {row["bucket_key"] for row in hub.rows("SELECT bucket_key FROM rate_limit_hits")} == {"recent", "new"}

    hub.execute("INSERT INTO rate_limit_hits (bucket_key, bucket_start, count, updated_at) VALUES ('old', 1, 1, '')")
    limiter.allow("new", 5, WINDOW)
    assert hub.scalar("SELECT COUNT(*) FROM rate_limit_hits WHERE bucket_key = 'old'") == 1


def test_a_failed_cleanup_does_not_refuse_the_request(
    hub: Hub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    original, calls = rate_limit.sqlite3.connect, []

    def _connect(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("cleanup failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(rate_limit.sqlite3, "connect", _connect)

    assert _DatabaseRateLimiter(hub.settings.database_path).allow("ip:192.0.2.1", 5, WINDOW) == (True, 0)
    assert "could not be deleted" in caplog.text
