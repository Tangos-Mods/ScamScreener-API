"""Slow, partial or hanging dependencies must cost a bounded time and nothing else."""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.marketguard_api import cache as cache_module
from app.marketguard_api import client as client_module
from app.marketguard_api import storage as storage_module
from app.marketguard_api.cache import CachedResponse, RedisResponseCache
from app.marketguard_api.client import HypixelBazaarClient
from app.marketguard_api.exceptions import HypixelRateLimitError, HypixelUpstreamError, MarketGuardStorageError
from app.marketguard_api.service import LowestBinIndexBuilder
from app.marketguard_api.storage import MarketGuardStorage
from test_marketguard_api import (
    _auction,
    _marketguard_service,
    _marketguard_settings,
    _noop_marketguard_services,
    _training_hub_settings,
)

_LAST_UPDATED = 1_700_000_000_000


@pytest.fixture(autouse=True)
def _no_retry_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_PAGE_RETRY_PAUSE_SECONDS", 0.0, raising=False)


class _TricklingBody(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.01)
            yield b" "


def test_an_answer_that_only_trickles_in_is_given_up() -> None:
    """The HTTP timeout restarts with every byte, so it never fires here."""
    settings = replace(_marketguard_settings(), request_timeout_seconds=0.05)

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_TricklingBody())

    async def _exercise() -> None:
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), base_url=settings.hypixel_api_base_url
        )
        client = HypixelBazaarClient(settings, client=http_client, close_client=True)
        try:
            with pytest.raises(HypixelUpstreamError, match="Timed out"):
                async with asyncio.timeout(3):
                    await client.fetch_snapshot()
        finally:
            await client.aclose()

    asyncio.run(_exercise())


def _refresh_with_page_failures(failures: dict[int, list[httpx.Response]]) -> tuple[Any, list[int]]:
    """Refresh a house of five pages; ``failures`` holds the answers a page gives before it works."""
    requested: list[int] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requested.append(page)
        if failures.get(page):
            return failures[page].pop(0)
        return httpx.Response(
            200,
            json={
                "success": True,
                "totalPages": 5,
                "totalAuctions": 5,
                "lastUpdated": _LAST_UPDATED,
                "auctions": [_auction(f"ITEM_{page}", 100 + page)],
            },
        )

    async def _exercise() -> Any:
        service = _marketguard_service(_marketguard_settings(), _handler)
        try:
            return await service.refresh()
        except HypixelUpstreamError as exc:
            return exc
        finally:
            await service.aclose()

    return asyncio.run(_exercise()), requested


def test_one_failed_page_does_not_cost_the_whole_snapshot() -> None:
    snapshot, requested = _refresh_with_page_failures({3: [httpx.Response(502)]})

    assert {key: entry.price for key, entry in snapshot.items.items()} == {
        f"ITEM_{page}": 100.0 + page for page in range(5)
    }
    assert sorted(requested) == [0, 1, 2, 3, 3, 4]


def test_a_real_outage_still_fails_fast() -> None:
    failed, requested = _refresh_with_page_failures({page: [httpx.Response(502)] * 9 for page in range(1, 5)})
    assert isinstance(failed, HypixelUpstreamError)
    assert len(requested) <= 1 + 4 + client_module._MAX_PAGE_RETRIES

    # The first page tells whether Hypixel works at all, so nobody waits for a second attempt there.
    failed, requested = _refresh_with_page_failures({0: [httpx.Response(502)] * 9})
    assert isinstance(failed, HypixelUpstreamError)
    assert requested == [0]


def test_a_rate_limited_page_is_not_asked_for_again() -> None:
    failed, requested = _refresh_with_page_failures({2: [httpx.Response(429, headers={"Retry-After": "30"})] * 9})

    assert isinstance(failed, HypixelRateLimitError)
    assert failed.retry_after_seconds == 30
    assert requested.count(2) == 1


class _RenewedHouse:
    """Twenty pages. Page 1 reports a newer snapshot as soon as all eight workers are waiting for a page."""

    def __init__(self, answer_after: float) -> None:
        self.answer_after = answer_after
        self.requested: list[int] = []
        self.cancelled: list[int] = []
        self.renewed = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        self.requested.append(page)
        if page == 2:
            return httpx.Response(502)  # pauses before it asks again
        if len(self.requested) == 9:
            self.renewed.set()
        try:
            if page > 0:
                await self.renewed.wait()
            if page > 1:
                await asyncio.sleep(self.answer_after)
        except asyncio.CancelledError:
            self.cancelled.append(page)
            raise
        if page == 3:
            return httpx.Response(502)
        return httpx.Response(
            200,
            json={"success": True, "totalPages": 20, "lastUpdated": _LAST_UPDATED + (page == 1), "auctions": []},
        )


def test_an_aborted_walk_lets_its_running_requests_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request that is cancelled at a bad moment keeps its slot in the connection pool for ever."""
    monkeypatch.setattr(client_module, "_PAGE_RETRY_PAUSE_SECONDS", 0.05)

    async def _exercise() -> _RenewedHouse:
        house = _RenewedHouse(answer_after=0.02)
        service = _marketguard_service(replace(_marketguard_settings(), snapshot_retries=1), house)
        with pytest.raises(HypixelUpstreamError, match="consistent"):
            await service.refresh()
        await service.aclose()
        return house

    house = asyncio.run(_exercise())
    assert house.cancelled == []
    assert sorted(house.requested) == list(range(9))


def test_a_page_that_is_still_being_indexed_when_a_walk_is_aborted_stays_out_of_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pages are indexed in a thread, which goes on even if nobody waits for it any more."""
    requested: list[int] = []
    indexing, retried = threading.Event(), threading.Event()

    async def _house(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requested.append(page)
        walk = requested.count(0)
        if walk == 2:
            retried.set()
        elif page == 2:
            # Reports a newer snapshot while page 1 is being indexed.
            await asyncio.to_thread(indexing.wait, 5)
        return httpx.Response(
            200,
            json={
                "success": True,
                "totalPages": 3,
                "lastUpdated": _LAST_UPDATED + (walk == 1 and page == 2),
                "auctions": [_auction(f"WALK_{walk}_PAGE_{page}", 100)],
            },
        )

    index_page = LowestBinIndexBuilder.add_page

    def _index_page_slowly(builder: LowestBinIndexBuilder, auctions: list[dict[str, Any]]) -> None:
        if auctions[0]["item_name"] == "WALK_1_PAGE_1":
            indexing.set()
            retried.wait(0.3)
        index_page(builder, auctions)

    monkeypatch.setattr(LowestBinIndexBuilder, "add_page", _index_page_slowly)

    async def _exercise() -> Any:
        service = _marketguard_service(_marketguard_settings(), _house)
        try:
            return await service.refresh()
        finally:
            await service.aclose()

    assert sorted(asyncio.run(_exercise()).items) == ["WALK_2_PAGE_0", "WALK_2_PAGE_1", "WALK_2_PAGE_2"]


@pytest.mark.parametrize("after_the_abort", [False, True])
def test_shutdown_does_not_wait_for_the_running_requests(
    after_the_abort: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_PAGE_RETRY_PAUSE_SECONDS", 0.01)

    async def _exercise() -> _RenewedHouse:
        house = _RenewedHouse(answer_after=60)
        service = _marketguard_service(_marketguard_settings(), house)
        refresh = asyncio.create_task(service.refresh())
        if after_the_abort:
            await house.renewed.wait()
            await asyncio.sleep(0.05)
        else:
            while len(house.requested) < 5:
                await asyncio.sleep(0)
        async with asyncio.timeout(2):
            await service.aclose()
        with pytest.raises(asyncio.CancelledError):
            await refresh
        return house

    assert asyncio.run(_exercise()).cancelled


def test_a_snapshot_from_the_future_does_not_delete_the_price_history() -> None:
    today = date(2026, 3, 31)

    assert storage_module._oldest_kept_day(date(2026, 3, 31), retention_days=45, today=today) == "2026-02-15"
    # A wrong timestamp from Hypixel must not move the window; a late snapshot may.
    assert storage_module._oldest_kept_day(date(2036, 3, 31), retention_days=45, today=today) == "2026-02-15"
    assert storage_module._oldest_kept_day(date(2026, 3, 30), retention_days=45, today=today) == "2026-02-14"


class _HangingRedis:
    def __init__(self) -> None:
        self.calls = 0
        self.hangs = True

    async def get(self, _key: str) -> str | None:
        self.calls += 1
        if self.hangs:
            await asyncio.sleep(60)
        return '{"payload":{"status":"ok"},"is_stale":false}'

    async def set(self, _key: str, _value: str, *, ex: int) -> None:
        await self.get(_key)


def test_a_hanging_redis_is_left_alone_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading and writing used to wait five seconds each, longer than the mod waits for its answer."""
    monkeypatch.setattr(cache_module, "_REDIS_TIMEOUT_SECONDS", 0.05, raising=False)
    now = [1_000.0]
    backend = _HangingRedis()

    async def _exercise() -> None:
        cache = RedisResponseCache(
            redis_url="redis://127.0.0.1:1/0", key_prefix="test", ttl_seconds=60, clock=lambda: now[0]
        )
        cache._client = backend  # type: ignore[assignment]
        entry = CachedResponse(payload={"status": "ok"}, is_stale=False)
        async with asyncio.timeout(2):
            assert await cache.get("key") is None
            for _ in range(5):
                assert await cache.get("key") is None
                await cache.set("key", entry)
            assert backend.calls == 1

            backend.hangs = False
            now[0] += 11
            assert await cache.get("key") == entry

    asyncio.run(_exercise())


@pytest.fixture
def silent_server() -> Iterator[int]:
    """Accepts connections and never says anything, like a frozen MariaDB host."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        yield server.getsockname()[1]


def test_a_silent_database_does_not_block_for_ever(silent_server: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        storage_module,
        "_CONNECTION_TIMEOUTS",
        {"connect_timeout": 1, "read_timeout": 0.1, "write_timeout": 0.1},
        raising=False,
    )
    monkeypatch.setattr(MarketGuardStorage, "_init_database", lambda _self: None)
    storage = MarketGuardStorage(f"mariadb://user:secret@127.0.0.1:{silent_server}/hub", 45)

    async def _exercise() -> None:
        async with asyncio.timeout(5):
            await asyncio.to_thread(storage.read_bazaar_snapshot)

    started_at = time.monotonic()
    with pytest.raises(MarketGuardStorageError):
        asyncio.run(_exercise())
    assert time.monotonic() - started_at < 4


def test_query_accepts_every_key_the_api_hands_out() -> None:
    """The longest key in a recorded auction house has 87 characters; the database allows 191."""
    item_key = "ATTRIBUTE_SHARD_" + "X" * 171 + ";100"
    assert len(item_key) == 191

    async def _handler(_request: httpx.Request) -> httpx.Response:
        auctions = [_auction(item_key, 500)]
        return httpx.Response(
            200,
            json={"success": True, "totalPages": 1, "lastUpdated": _LAST_UPDATED, "auctions": auctions},
        )

    from app.marketguard_api.main import create_marketguard_app

    settings = _marketguard_settings()
    _unused, bazaar_service = _noop_marketguard_services(settings)
    app = create_marketguard_app(
        settings=settings, service=_marketguard_service(settings, _handler), bazaar_service=bazaar_service
    )
    with TestClient(app) as client:
        assert list(client.get("/api/v2/lowestbin").json()["products"]) == [item_key]
        response = client.request("QUERY", "/api/v2/lowestbin", json={"products": [item_key]})
        too_long = client.request("QUERY", "/api/v2/lowestbin", json={"products": [item_key + "X"]})

    assert response.status_code == 200, response.text
    assert list(response.json()["products"]) == [item_key]
    assert too_long.status_code == 422


# Python 3.12 and 3.13 on Windows cannot read 3000 nested lists.
@pytest.mark.parametrize("value", [b"NaN", b"[Infinity]", b'[{"a": "\\ud800"}]', b"[" * 2000 + b"]" * 2000])
def test_a_request_that_no_answer_can_repeat_is_refused_like_any_other(value: bytes) -> None:
    from app.marketguard_api.main import create_marketguard_app
    from app.marketguard_hub.config import MarketGuardHubSettings
    from app.marketguard_hub.main import create_marketguard_hub_app

    settings = _marketguard_settings()
    service, bazaar_service = _noop_marketguard_services(settings)
    api = create_marketguard_app(settings=settings, service=service, bazaar_service=bazaar_service)
    hub = create_marketguard_hub_app(MarketGuardHubSettings())

    for app, method, path in (
        (api, "QUERY", "/api/v2/lowestbin"),
        (api, "QUERY", "/api/v1/players"),
        (api, "QUERY", "/api/v1/player-finance"),
        (hub, "POST", "/api/player-names"),
    ):
        response = TestClient(app, raise_server_exceptions=False).request(
            method,
            path,
            content=b'{"products": %b, "players": %b, "uuids": %b, "\\ud800": 1}' % (value, value, value),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, path
        assert set(response.json()["detail"][0]) == {"type", "loc", "msg"}, path


class _ClosableService:
    def __init__(self) -> None:
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1


def test_combined_app_closes_its_marketguard_services(tmp_path: Path) -> None:
    services = [_ClosableService() for _ in range(3)]
    app = create_app(
        training_hub_settings=_training_hub_settings(tmp_path),
        marketguard_settings=_marketguard_settings(),
        marketguard_service=services[0],  # type: ignore[arg-type]
        marketguard_bazaar_service=services[1],  # type: ignore[arg-type]
        marketguard_player_service=services[2],  # type: ignore[arg-type]
    )

    with TestClient(app):
        assert [service.closed for service in services] == [0, 0, 0]
    assert [service.closed for service in services] == [1, 1, 1]


@pytest.mark.parametrize("package", ["marketguard_api", "marketguard_hub"])
def test_importing_one_name_does_not_build_an_app(package: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Building one opens the database, so it must only happen for whoever asks for ``app``."""
    import importlib

    module = importlib.import_module(f"app.{package}")
    main = importlib.import_module(f"app.{package}.main")
    built: list[str] = []
    monkeypatch.setattr(main, f"create_{package}_app".replace("_api_app", "_app"), lambda *_: built.append(package))

    assert callable(module.create_app)
    assert built == []
