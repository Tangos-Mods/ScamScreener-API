from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.datastructures import Headers

from app.marketguard_api import rate_limit
from app.marketguard_api.rate_limit import InMemoryRateLimiter, client_identity


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1_700_000_040.0]  # the start of a minute
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def test_limiter_counts_per_key_and_starts_over_with_the_next_window(clock: list[float]) -> None:
    limiter = InMemoryRateLimiter()

    assert [limiter.allow("a", 2, 60) for _ in range(3)] == [(True, 0), (True, 0), (False, 60)]
    assert limiter.allow("b", 2, 60) == (True, 0)
    clock[0] += 59
    assert limiter.allow("a", 2, 60) == (False, 1)
    clock[0] += 1
    assert limiter.allow("a", 2, 60) == (True, 0)


def test_limiter_forgets_finished_windows(clock: list[float]) -> None:
    """Every request used to walk through the keys of the last twelve minutes."""
    limiter = InMemoryRateLimiter()
    for index in range(1_000):
        limiter.allow(f"client-{index}", 1, 60)
    clock[0] += 60
    limiter.allow("next", 1, 60)

    assert sum(len(counts) for _start, counts in limiter._windows.values()) == 1


@pytest.mark.parametrize("jump", [-3_600, 3_600])
def test_limiter_survives_a_clock_jump(clock: list[float], jump: int) -> None:
    limiter = InMemoryRateLimiter()
    assert limiter.allow("a", 1, 60) == (True, 0)
    clock[0] += jump
    assert limiter.allow("a", 1, 60) == (True, 0)
    assert limiter.allow("a", 1, 60) == (False, 60)


@pytest.mark.parametrize(
    ("peer", "forwarded_for", "expected"),
    [
        # Only a trusted proxy may name the client.
        ("172.31.255.10", "203.0.113.7", "203.0.113.7"),
        ("10.1.2.3", "203.0.113.7", "203.0.113.7"),
        ("198.51.100.1", "203.0.113.7", "198.51.100.1"),
        ("172.31.255.10", "", "172.31.255.10"),
        # One IPv6 line usually has a whole /56, so its addresses count as one client.
        ("172.31.255.10", "2001:db8:1:200:aaaa::1", "2001:db8:1:200::/56"),
        ("172.31.255.10", "2001:DB8:1:2ff:bbbb::2", "2001:db8:1:200::/56"),
        ("2001:db8:1:300::9", "", "2001:db8:1:300::/56"),
        ("172.31.255.10", "::ffff:203.0.113.7", "203.0.113.7"),
        # Free text would give every request its own limit.
        ("172.31.255.10", "anything", "172.31.255.10"),
        ("testclient", "", "testclient"),
        (None, "", "unknown"),
    ],
)
def test_client_identity(peer: str | None, forwarded_for: str, expected: str) -> None:
    request = SimpleNamespace(
        client=SimpleNamespace(host=peer) if peer else None,
        headers=Headers({"X-Forwarded-For": forwarded_for} if forwarded_for else {}),
    )

    assert client_identity(request, {"172.31.255.10", "10.0.0.0/8", "not a network/x"}) == expected
