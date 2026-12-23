"""Behaviour while Hypixel, MariaDB or the clock misbehave, and right after a restart."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest

from app.marketguard_api import client as client_module
from app.marketguard_api.exceptions import HypixelRateLimitError, HypixelUpstreamError, MarketGuardStorageError
from app.marketguard_api.main import create_marketguard_app
from app.marketguard_api.refresher import MarketSnapshotRefresher
from test_marketguard_api import (
    _auction,
    _epoch_millis,
    _marketguard_bazaar_service,
    _marketguard_player_service,
    _marketguard_service,
    _marketguard_settings,
    _MemoryMarketGuardStorage,
    _noop_marketguard_services,
    _relative_snapshot_time,
    _request_without_lifespan,
    _seed_bazaar_snapshot,
    _seed_lowestbin_snapshot,
    _single_cycle_sleep,
)
from app.marketguard_api.service import _clock_datetime

_NOW = 1_800_000_000.0


class _Hypixel:
    """Upstream double: counts requests, can be switched off and can hold an answer back."""

    def __init__(self) -> None:
        self.requests = 0
        self.price = 100_000_000
        self.status_code = 200
        self.headers: dict[str, str] = {}
        self.may_answer = asyncio.Event()
        self.may_answer.set()

    async def __call__(self, _request: httpx.Request) -> httpx.Response:
        self.requests += 1
        await self.may_answer.wait()
        if self.status_code != 200:
            return httpx.Response(self.status_code, headers=self.headers, json={"success": False, "cause": "down"})
        return httpx.Response(
            200,
            json={
                "success": True,
                "totalPages": 1,
                "lastUpdated": _epoch_millis(2025, 3, 1, 12, 0) + self.requests,
                "auctions": [_auction("HYPERION", self.price, item_name="Hyperion")],
            },
        )


def _stored_snapshot(age_seconds: float) -> _MemoryMarketGuardStorage:
    storage = _MemoryMarketGuardStorage(retention_days=45)
    _seed_lowestbin_snapshot(
        storage,
        snapshot_last_updated=_epoch_millis(2025, 3, 1, 11, 0),
        item_prices={"HYPERION": 5.0},
        generated_at=_clock_datetime(_NOW - age_seconds),
    )
    return storage


def test_requests_during_a_long_outage_share_one_upstream_attempt() -> None:
    """Every waiting request used to start its own fetch, one after the other, each waiting for the timeout."""

    async def _exercise() -> tuple[list[Any], int, int]:
        hypixel = _Hypixel()
        hypixel.status_code = 503
        hypixel.may_answer.clear()
        clock = [_NOW]
        service = _marketguard_service(
            _marketguard_settings(),
            hypixel,
            clock=lambda: clock[0],
            storage=_stored_snapshot(age_seconds=900),
        )
        waiting = [asyncio.create_task(service.get_lowest_bins_v2()) for _ in range(20)]
        while hypixel.requests == 0:
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.05)
        hypixel.may_answer.set()
        results = await asyncio.gather(*waiting, return_exceptions=True)
        # The next callers must not pay for the same failure again right away ...
        for _ in range(5):
            with pytest.raises(HypixelUpstreamError):
                await service.get_lowest_bins_v2()
        during_outage = hypixel.requests
        # ... but the service has to recover on its own once Hypixel is back.
        hypixel.status_code = 200
        clock[0] += 10
        recovered = await service.get_lowest_bins_v2()
        assert recovered.items["HYPERION"].price == 100_000_000.0
        await service.aclose()
        return results, during_outage, hypixel.requests

    results, during_outage, total = asyncio.run(_exercise())

    assert all(isinstance(result, HypixelUpstreamError) for result in results)
    assert during_outage == 1
    assert total == 2


def test_request_during_the_first_refresh_after_a_restart_gets_the_stored_snapshot() -> None:
    """A restart used to block every caller until the first complete Hypixel fetch was through."""

    async def _exercise() -> tuple[Any, int]:
        hypixel = _Hypixel()
        hypixel.may_answer.clear()
        settings = _marketguard_settings()
        service = _marketguard_service(
            settings, hypixel, clock=lambda: _NOW, storage=_stored_snapshot(age_seconds=90)
        )
        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_single_cycle_sleep())
        await refresher.start()
        while hypixel.requests == 0:
            await asyncio.sleep(0.001)
        snapshot = await asyncio.wait_for(service.get_lowest_bins_v2(), timeout=2)
        requests = hypixel.requests
        await refresher.stop()
        await service.aclose()
        return snapshot, requests

    snapshot, requests = asyncio.run(_exercise())

    assert snapshot.items["HYPERION"].price == 5.0
    assert snapshot.is_stale is True
    assert requests == 1


def test_requests_between_failed_refreshes_get_the_stored_snapshot_right_away() -> None:
    """Until the first success, requests still refreshed on their own and waited for Hypixel to answer."""

    async def _exercise() -> tuple[int, int]:
        hypixel = _Hypixel()
        hypixel.status_code = 503
        clock = [_NOW]
        settings = _marketguard_settings()
        service = _marketguard_service(
            settings, hypixel, clock=lambda: clock[0], storage=_stored_snapshot(age_seconds=90)
        )
        start_delay_is_over = asyncio.Event()
        delays = [start_delay_is_over, asyncio.Event()]

        async def _sleep(_delay: float) -> None:
            await delays.pop(0).wait()

        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_sleep)
        await refresher.start()
        assert (await service.get_lowest_bins_v2()).is_stale is True
        before_the_first_attempt = hypixel.requests

        start_delay_is_over.set()
        assert await refresher.wait_for_first_refresh(timeout=5)
        by_the_refresher = hypixel.requests
        clock[0] += 10
        assert (await service.get_lowest_bins_v2()).is_stale is True
        await refresher.stop()
        await service.aclose()
        return before_the_first_attempt, hypixel.requests - by_the_refresher

    assert asyncio.run(_exercise()) == (0, 0)


def test_request_without_any_snapshot_does_not_wait_for_the_next_scheduled_refresh() -> None:
    async def _exercise() -> Any:
        hypixel = _Hypixel()
        hypixel.status_code = 503
        clock = [_NOW]
        settings = _marketguard_settings()
        service = _marketguard_service(settings, hypixel, clock=lambda: clock[0])
        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_single_cycle_sleep())
        await refresher.start()
        assert await refresher.wait_for_first_refresh(timeout=5)
        hypixel.status_code = 200
        clock[0] += 10
        snapshot = await service.get_lowest_bins_v2()
        await refresher.stop()
        await service.aclose()
        return snapshot

    assert asyncio.run(_exercise()).items["HYPERION"].price == 100_000_000.0


def test_scheduled_refreshes_do_not_label_healthy_data_as_stale() -> None:
    """The refresher starts when the TTL runs out, so in normal operation data is a bit older than the TTL."""

    async def _exercise() -> list[bool]:
        hypixel = _Hypixel()
        clock = [_NOW]
        settings = _marketguard_settings(cache_ttl_seconds=60, stale_if_error_seconds=300)
        service = _marketguard_service(settings, hypixel, clock=lambda: clock[0])
        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_single_cycle_sleep())
        await refresher.start()
        assert await refresher.wait_for_first_refresh(timeout=5)

        stale = []
        # TTL + interval jitter + time the refresh itself takes.
        clock[0] = _NOW + 60 + 6 + 10
        stale.append((await service.get_lowest_bins_v2()).is_stale)
        # The scheduled refresh failed: from now on the data really is behind.
        hypixel.status_code = 503
        with pytest.raises(HypixelUpstreamError):
            await service.refresh()
        stale.append((await service.get_lowest_bins_v2()).is_stale)
        hypixel.status_code = 200
        await service.refresh()
        stale.append((await service.get_lowest_bins_v2()).is_stale)
        # No failure, but the refresher is long overdue.
        clock[0] += 120
        stale.append((await service.get_lowest_bins_v2()).is_stale)
        await refresher.stop()
        await service.aclose()
        return stale

    assert asyncio.run(_exercise()) == [False, True, False, True]


@pytest.mark.parametrize("dataset", ["lowestbin", "bazaar"])
def test_snapshot_from_the_future_does_not_block_refreshes(dataset: str) -> None:
    """After the clock was set back, a snapshot looked fresh until the clock had caught up with it."""

    async def _exercise() -> tuple[bool, int]:
        clock = [_NOW + 86_400]
        requests = 0

        async def _handler(_request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            quick_status = dict.fromkeys(
                ("buyPrice", "sellPrice", "buyVolume", "sellVolume", "buyMovingWeek", "sellMovingWeek"), requests
            )
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "totalPages": 1,
                    "lastUpdated": _epoch_millis(2025, 3, 1, 12, 0) + requests,
                    "auctions": [_auction("HYPERION", requests)],
                    "products": {"A": {"quick_status": quick_status}},
                },
            )

        build = _marketguard_service if dataset == "lowestbin" else _marketguard_bazaar_service
        service = build(_marketguard_settings(), _handler, clock=lambda: clock[0])
        read = service.get_lowest_bins_v2 if dataset == "lowestbin" else service.get_bazaar
        await read()
        clock[0] = _NOW
        snapshot = await read()
        await service.aclose()
        return snapshot.is_stale, requests

    assert asyncio.run(_exercise()) == (False, 2)


@pytest.mark.parametrize(
    ("stale_if_error_seconds", "status_code", "status"), [(300, 503, "down"), (600, 200, "ok")]
)
def test_readiness_agrees_with_the_answers_after_a_failed_refresh(
    stale_if_error_seconds: int, status_code: int, status: str
) -> None:
    """With a stale limit as short as the TTL, requests get an error although the grace period is not over yet."""
    settings = _marketguard_settings(
        cache_ttl_seconds=300, stale_if_error_seconds=stale_if_error_seconds, readiness_fresh_grace_seconds=120
    )
    storage = _MemoryMarketGuardStorage(retention_days=45)
    generated_at = _relative_snapshot_time(330)
    _seed_lowestbin_snapshot(
        storage, snapshot_last_updated=1, item_prices={"HYPERION": 5.0}, generated_at=generated_at
    )
    _seed_bazaar_snapshot(storage, snapshot_last_updated=1, generated_at=generated_at)
    hypixel = _Hypixel()
    hypixel.status_code = 503
    lowestbin_service = _marketguard_service(settings, hypixel, storage=storage)
    bazaar_service = _marketguard_bazaar_service(settings, hypixel, storage=storage)

    def _get(path: str) -> httpx.Response:
        # Only the services remember something here, so no cache of an app hides their state.
        app = create_marketguard_app(settings=settings, service=lowestbin_service, bazaar_service=bazaar_service)
        return _request_without_lifespan(app, "GET", path, {})

    # Until a refresh has failed nothing is wrong with the data, neither without the background refresher ...
    assert _get("/api/v1/ready").status_code == 200
    # ... nor with it.
    for service in (lowestbin_service, bazaar_service):
        service.disable_inline_refresh()
    assert (_get("/api/v2/lowestbin").status_code, _get("/api/v1/ready").status_code) == (200, 200)

    for service, path, expected in (
        (lowestbin_service, "/api/v2/lowestbin", [status, "ok"]),
        (bazaar_service, "/api/v1/bazaar", [status, status]),
    ):
        with pytest.raises(HypixelUpstreamError):
            asyncio.run(service.refresh())
        ready = _get("/api/v1/ready")
        assert (_get(path).status_code, ready.status_code) == (status_code, status_code)
        assert [ready.json()[dataset]["status"] for dataset in ("lowestbinV2", "bazaar")] == expected


def test_readiness_notices_that_requests_cannot_read_the_averages() -> None:
    """Right after a start, requests need them as well. The age of the snapshot alone looked fine."""
    settings = _marketguard_settings()
    storage = _MemoryMarketGuardStorage(retention_days=45)
    _seed_lowestbin_snapshot(storage, snapshot_last_updated=1, item_prices={"HYPERION": 5.0})
    _seed_bazaar_snapshot(storage, snapshot_last_updated=1)

    def _down(*_args: Any, **_kwargs: Any) -> None:
        raise MarketGuardStorageError("MariaDB is overloaded.")

    storage.get_averages = _down
    app = create_marketguard_app(
        settings=settings,
        service=_marketguard_service(settings, _Hypixel(), storage=storage),
        bazaar_service=_marketguard_bazaar_service(settings, _Hypixel(), storage=storage),
    )

    assert _request_without_lifespan(app, "GET", "/api/v2/lowestbin", {}).status_code == 503
    ready = _request_without_lifespan(app, "GET", "/api/v1/ready", {})
    assert (ready.status_code, ready.json()["lowestbinV2"]["status"]) == (503, "down")


def test_mariadb_restart_does_not_interrupt_the_price_data() -> None:
    async def _exercise() -> list[Any]:
        clock = [_NOW]
        storage = _MemoryMarketGuardStorage(retention_days=45)
        settings = _marketguard_settings()
        service = _marketguard_service(settings, _Hypixel(), clock=lambda: clock[0], storage=storage)
        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_single_cycle_sleep())
        await refresher.start()
        assert await refresher.wait_for_first_refresh(timeout=5)

        def _down(*_args: Any, **_kwargs: Any) -> None:
            raise MarketGuardStorageError("MariaDB is restarting.")

        for method in ("read_lowestbin_snapshot", "write_lowestbin_snapshot", "get_averages"):
            setattr(storage, method, _down)
        results: list[Any] = [await service.get_lowest_bins_v2()]
        clock[0] += 200
        with pytest.raises(MarketGuardStorageError):
            await service.refresh()
        results.append(await service.get_lowest_bins_v2())
        clock[0] += 200
        with pytest.raises(MarketGuardStorageError):
            await service.get_lowest_bins_v2()
        await refresher.stop()
        await service.aclose()
        return results

    up_to_date, behind = asyncio.run(_exercise())

    assert up_to_date.items["HYPERION"].avg_7d == 100_000_000.0
    assert up_to_date.is_stale is False
    assert behind.items == up_to_date.items
    assert behind.is_stale is True


def test_shutdown_cancels_a_running_refresh() -> None:
    async def _exercise() -> set[str]:
        hypixel = _Hypixel()
        hypixel.may_answer.clear()
        settings = _marketguard_settings()
        service = _marketguard_service(settings, hypixel, clock=lambda: _NOW)
        refresher = MarketSnapshotRefresher("lowestbin", service, settings, sleep=_single_cycle_sleep())
        await refresher.start()
        while hypixel.requests == 0:
            await asyncio.sleep(0.001)
        await asyncio.wait_for(refresher.stop(), timeout=2)
        await asyncio.wait_for(service.aclose(), timeout=2)
        return {task.get_name() for task in asyncio.all_tasks() if task is not asyncio.current_task()}

    assert asyncio.run(_exercise()) == set()


@pytest.mark.parametrize(
    ("retry_after", "expected_delay"),
    [(None, 15.0), (5, 15.0), (120, 120.0), (86_400, 900.0)],
)
def test_refresher_waits_as_long_as_hypixel_asks_for(retry_after: int | None, expected_delay: float) -> None:
    """Retrying after 15 s although Hypixel asked for two minutes keeps the rate limit alive."""
    delays: list[float] = []
    finished = threading.Event()

    class _RateLimitedService:
        async def refresh(self) -> None:
            raise HypixelRateLimitError("rate limited", retry_after_seconds=retry_after)

        def disable_inline_refresh(self) -> None: ...

        def enable_inline_refresh(self) -> None: ...

    async def _sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 2:
            finished.set()
            await asyncio.Event().wait()

    async def _exercise() -> None:
        settings = _marketguard_settings(background_refresh_retry_seconds=15)
        refresher = MarketSnapshotRefresher("lowestbin", _RateLimitedService(), settings, sleep=_sleep)
        await refresher.start()
        while not finished.is_set():
            await asyncio.sleep(0.001)
        await refresher.stop()

    asyncio.run(_exercise())

    assert delays[1] == expected_delay


class _HypixelPlayers:
    """Upstream double for player lookups, which lists the requests that were sent with the key."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.rate_limited: dict[str, str] | None = None  # headers of HTTP 429 answers
        self.answers: dict[str, dict[str, Any]] = {
            "/v2/resources/skyblock/skills": {"skills": {}},
            "/v2/player": {"player": {"displayname": "Tester"}},
            "/v2/skyblock/profiles": {"profiles": []},
            "/v2/skyblock/profile": {"profile": {"profile_id": "c" * 32, "members": {"b" * 32: {}}}},
            "/v2/skyblock/museum": {"members": {}},
        }

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if "API-Key" in request.headers:
            self.sent.append(request.url.path)
            if self.rate_limited is not None:
                cause = {"success": False, "cause": "Key throttle", "throttle": True}
                return httpx.Response(429, headers=self.rate_limited, json=cause)
        return httpx.Response(200, json={"success": True, **self.answers[request.url.path]})


def _player_api(hypixel, *, mojang: httpx.Response | None = None):
    async def _mojang(_request: httpx.Request) -> httpx.Response:
        return mojang or httpx.Response(404)

    settings = _marketguard_settings(hypixel_api_key="test-hypixel-key", players_rate_limit_per_minute=0)
    lowestbin_service, bazaar_service = _noop_marketguard_services(settings)
    return create_marketguard_app(
        settings=settings,
        service=lowestbin_service,
        bazaar_service=bazaar_service,
        player_service=_marketguard_player_service(settings, hypixel, _mojang),
    )


def _limit_hypixel_key(monkeypatch, *, max_requests: int) -> list[float]:
    """Allow only a few requests in five minutes. Returns the clock."""
    now = [0.0]
    monkeypatch.setattr(
        client_module,
        "_HYPIXEL_KEY_RATE_LIMITER",
        client_module._HypixelKeyRateLimiter(max_requests=max_requests, window_seconds=300, clock=lambda: now[0]),
    )
    return now


def _look_up(app, *players: str) -> httpx.Response:
    payload = {"players": [{"player": player} for player in players]}
    return _request_without_lifespan(app, "QUERY", "/api/v1/players", payload)


def test_player_lookup_reports_an_exhausted_hypixel_key_as_temporary_failure(monkeypatch) -> None:
    """It used to come back as HTTP 200 with an "unavailable" player, which every cache then kept."""
    now = _limit_hypixel_key(monkeypatch, max_requests=2)
    app = _player_api(_HypixelPlayers())

    # One lookup costs two requests, so the second player no longer fits into the window.
    assert _look_up(app, "a" * 32).json()["players"][0]["name"] == "Tester"
    exhausted = _look_up(app, "b" * 32)
    assert (exhausted.status_code, exhausted.headers.get("Retry-After")) == (503, "300")

    now[0] = 300.0
    assert _look_up(app, "b" * 32).json()["players"][0]["name"] == "Tester"


def test_player_lookup_passes_on_how_long_hypixel_itself_asks_to_wait(monkeypatch) -> None:
    _limit_hypixel_key(monkeypatch, max_requests=300)
    hypixel = _HypixelPlayers()
    hypixel.rate_limited = {"Retry-After": "17"}

    refused = _look_up(_player_api(hypixel), "a" * 32)

    assert (refused.status_code, refused.headers.get("Retry-After")) == (503, "17")


_LOOKUPS = [
    ("/api/v1/players", {"players": [{"player": "b" * 32}]}),
    ("/api/v1/player-finance", {"playerUuid": "b" * 32, "profileId": "c" * 32}),
]


@pytest.mark.parametrize(("path", "payload"), _LOOKUPS)
def test_lookup_is_not_started_if_the_hypixel_key_does_not_last_for_all_of_it(monkeypatch, path, payload) -> None:
    """Half a lookup spends the key without an answer. Clients that try again would then keep a busy key used up."""
    now = _limit_hypixel_key(monkeypatch, max_requests=3)
    hypixel = _HypixelPlayers()
    app = _player_api(hypixel)
    assert _look_up(app, "a" * 32).status_code == 200
    hypixel.sent.clear()

    refused = _request_without_lifespan(app, "QUERY", path, payload)
    assert (refused.status_code, refused.headers.get("Retry-After"), hypixel.sent) == (503, "300", [])

    now[0] = 300.0
    assert _request_without_lifespan(app, "QUERY", path, payload).status_code == 200
    assert len(hypixel.sent) == 2


def test_retry_after_is_long_enough_for_all_players_of_a_lookup(monkeypatch) -> None:
    now = _limit_hypixel_key(monkeypatch, max_requests=4)
    app = _player_api(_HypixelPlayers())
    assert _look_up(app, "a" * 32).status_code == 200
    now[0] = 100.0
    assert _look_up(app, "b" * 32).status_code == 200

    now[0] = 200.0
    refused = _look_up(app, "c" * 32, "d" * 32)
    assert (refused.status_code, refused.headers.get("Retry-After")) == (503, "200")

    now[0] += 200.0
    assert _look_up(app, "c" * 32, "d" * 32).status_code == 200


@pytest.mark.parametrize(("mojang_status", "expected_status"), [(404, "not_found"), (503, "unavailable")])
def test_name_without_a_player_costs_neither_hypixel_requests_nor_the_other_answers(
    monkeypatch, mojang_status: int, expected_status: str
) -> None:
    _limit_hypixel_key(monkeypatch, max_requests=2)
    hypixel = _HypixelPlayers()

    answer = _look_up(_player_api(hypixel, mojang=httpx.Response(mojang_status)), "Somebody", "a" * 32)

    assert [player["status"] for player in answer.json()["players"]] == [expected_status, "profile_not_found"]
    assert len(hypixel.sent) == 2


@pytest.mark.parametrize(
    ("mojang", "uuid", "name"),
    [
        (httpx.Response(200, json={"id": "c" * 32, "name": "Somebody"}), "c" * 32, "Somebody"),
        (httpx.Response(503), None, None),
    ],
)
def test_unavailable_player_has_a_uuid_or_no_name_either(mojang: httpx.Response, uuid: str, name: str) -> None:
    """MarketGuard looks up the UUID in the blacklist. With nothing but a name it showed "Not on your blacklist"."""

    async def _hypixel(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    [player] = _look_up(_player_api(_hypixel, mojang=mojang), "somebody").json()["players"]

    assert (player["status"], player["uuid"], player["name"]) == ("unavailable", uuid, name)


@pytest.mark.parametrize(
    ("headers", "pause"), [({}, 10.0), ({"Retry-After": "3"}, 10.0), ({"Retry-After": "45"}, 45.0)]
)
def test_lookups_pause_after_hypixel_answered_that_the_limit_is_reached(monkeypatch, headers, pause) -> None:
    """Refused requests count against the key as well. Clients that try again used it up with them,
    so that lookups kept failing for minutes after Hypixel was back."""
    now = _limit_hypixel_key(monkeypatch, max_requests=300)
    hypixel = _HypixelPlayers()
    hypixel.rate_limited = headers
    app = _player_api(hypixel)
    refused = _look_up(app, "a" * 32)
    assert (refused.status_code, refused.headers.get("Retry-After")) == (503, f"{pause:.0f}")
    hypixel.rate_limited = None
    hypixel.sent.clear()

    now[0] = pause - 4.5
    for path, payload in _LOOKUPS:
        waiting = _request_without_lifespan(app, "QUERY", path, payload)
        assert (waiting.status_code, waiting.headers.get("Retry-After"), hypixel.sent) == (503, "5", [])

    now[0] = pause
    for path, payload in _LOOKUPS:
        assert _request_without_lifespan(app, "QUERY", path, payload).status_code == 200


@pytest.mark.parametrize(("headers", "expected"), [({}, "299"), ({"Retry-After": "900"}, "899")])
def test_retry_after_covers_both_the_pause_and_the_limit(monkeypatch, headers, expected) -> None:
    now = _limit_hypixel_key(monkeypatch, max_requests=2)
    hypixel = _HypixelPlayers()
    hypixel.rate_limited = headers
    app = _player_api(hypixel)
    assert _look_up(app, "a" * 32).status_code == 503

    now[0] = 1.0
    assert _look_up(app, "b" * 32).headers.get("Retry-After") == expected


def test_name_without_a_player_is_answered_during_the_pause(monkeypatch) -> None:
    _limit_hypixel_key(monkeypatch, max_requests=300)
    hypixel = _HypixelPlayers()
    hypixel.rate_limited = {}
    app = _player_api(hypixel)
    assert _look_up(app, "a" * 32).status_code == 503

    assert _look_up(app, "Somebody").json()["players"][0]["status"] == "not_found"
