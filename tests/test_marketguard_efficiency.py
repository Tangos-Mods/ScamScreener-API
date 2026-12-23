"""The shortcuts that keep a refresh and a response cheap must not change what clients get."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.marketguard_api import item_cache, routes
from app.marketguard_api.client import HypixelBazaarClient
from app.marketguard_api.item_cache import CachedItemResolver
from app.marketguard_api.item_keys import AuctionItem, resolve_item
from app.marketguard_api.main import create_marketguard_app
from app.marketguard_api.storage import MarketGuardStorage
from app.training_hub.infra import db
from test_marketguard_api import (
    _auction,
    _encode_item_bytes,
    _marketguard_service,
    _marketguard_settings,
    _noop_marketguard_services,
)

_LAST_UPDATED = 1_700_000_000_000


@pytest.fixture
def decoded(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the items whose payload was really decoded."""
    names: list[str] = []

    def _resolve_item(item_bytes: str, item_name: str) -> AuctionItem | None:
        names.append(item_name)
        return resolve_item(item_bytes, item_name)

    monkeypatch.setattr(item_cache, "resolve_item", _resolve_item)
    return names


def test_listed_items_are_decoded_once(decoded: list[str]) -> None:
    resolver = CachedItemResolver()
    stone = _encode_item_bytes(count=64, extra_attributes={"id": "STONE"})
    orb = _encode_item_bytes(count=1, extra_attributes={"id": "ORB"})

    for _ in range(3):
        assert resolver.resolve(stone, "Stone") == AuctionItem(keys=("STONE",), count=64)
        assert resolver.resolve("not an item", "Broken") is None
        resolver.finish_refresh()
    assert decoded == ["Stone", "Broken"]

    # Gone from the auction house: forgotten after the next complete refresh, so the cache cannot grow for ever.
    resolver.resolve(orb, "Orb")
    resolver.finish_refresh()
    resolver.resolve(stone, "Stone")
    assert decoded == ["Stone", "Broken", "Orb", "Stone"]


def test_item_name_is_part_of_the_cached_item(decoded: list[str]) -> None:
    resolver = CachedItemResolver()
    pet = _encode_item_bytes(
        count=1, extra_attributes={"id": "PET", "petInfo": json.dumps({"type": "WOLF", "tier": "EPIC"})}
    )

    assert resolver.resolve(pet, "[Lvl 99] Wolf") == AuctionItem(keys=("WOLF;3",), count=1)
    assert resolver.resolve(pet, "[Lvl 100] Wolf") == AuctionItem(keys=("WOLF;3", "WOLF;3+100"), count=1)


def test_cached_items_still_get_the_price_of_the_current_listing() -> None:
    listings = [_auction("STONE", 640, count=64), _auction("ORB", 9)]

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "totalPages": 1, "lastUpdated": _LAST_UPDATED, "auctions": listings},
        )

    async def _exercise() -> list[dict[str, tuple[float, int]]]:
        service = _marketguard_service(_marketguard_settings(), _handler)
        seen = []
        for starting_bid in (640, 1_280):
            listings[0]["starting_bid"] = starting_bid
            snapshot = await service.refresh()
            seen.append({key: (entry.price, entry.stack_count) for key, entry in snapshot.items.items()})
        await service.aclose()
        return seen

    assert asyncio.run(_exercise()) == [
        {"ORB": (9.0, 1), "STONE": (10.0, 64)},
        {"ORB": (9.0, 1), "STONE": (20.0, 64)},
    ]


def test_market_data_is_encoded_once_per_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded: list[int] = []
    original = routes._ProductsEncoder._encode

    def _encode(self, source):
        encoded.append(len(source))
        return original(self, source)

    monkeypatch.setattr(routes._ProductsEncoder, "_encode", _encode)
    price = 100

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "totalPages": 1,
                "lastUpdated": _LAST_UPDATED + price,
                "auctions": [_auction("STONE", price, item_name="Stone \u2726"), _auction("ORB", 9)],
            },
        )

    settings = _marketguard_settings()
    now = [1_800_000_000.0]
    service = _marketguard_service(settings, _handler, clock=lambda: now[0])
    _unused, bazaar_service = _noop_marketguard_services(settings)
    app = create_marketguard_app(settings=settings, service=service, bazaar_service=bazaar_service)

    with TestClient(app) as client:
        responses = [client.get("/api/v2/lowestbin") for _ in range(3)]
        query = client.request("QUERY", "/api/v2/lowestbin", json={"products": ["STONE", "NOT_THERE"]})
        assert encoded == [2]

        price = 200
        now[0] += settings.cache_ttl_seconds
        updated = client.get("/api/v2/lowestbin")
        assert encoded == [2, 2]

    stone = {
        "price": 100.0,
        "auctioneerUuid": "1" * 32,
        "item_name": "Stone \u2726",
        "count": 1,
        "avg7d": 100,
        "avg30d": 100,
    }
    for response in responses:
        assert response.headers["content-type"] == "application/json"
        assert response.headers["x-data-stale"] == "false"
        body = response.json()
        assert list(body) == ["status", "lastUpdated", "products"]
        assert body["status"] == "ok"
        assert body["lastUpdated"] == _LAST_UPDATED + 100
        assert body["products"]["STONE"] == stone
        assert set(body["products"]) == {"STONE", "ORB"}
    assert query.json() == {"status": "ok", "lastUpdated": _LAST_UPDATED + 100, "products": {"STONE": stone}}
    assert updated.json()["products"]["STONE"]["price"] == 200.0


class _ChunkedBody(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._body), 7):
            yield self._body[start : start + 7]


def test_upstream_responses_do_not_keep_their_body() -> None:
    """They live until the garbage collector runs. With 46 auction pages of 2 MB each, that was most of the memory."""
    body = json.dumps({"success": True, "lastUpdated": _LAST_UPDATED, "products": {}}).encode()
    responses: list[httpx.Response] = []

    async def _handler(_request: httpx.Request) -> httpx.Response:
        responses.append(httpx.Response(200, stream=_ChunkedBody(body)))
        return responses[-1]

    async def _exercise() -> int:
        settings = _marketguard_settings()
        http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), base_url=settings.hypixel_api_base_url
        )
        client = HypixelBazaarClient(settings, client=http_client, close_client=True)
        snapshot = await client.fetch_snapshot()
        await client.aclose()
        return snapshot.last_updated

    assert asyncio.run(_exercise()) == _LAST_UPDATED
    assert responses[0].is_closed
    with pytest.raises(httpx.ResponseNotRead):
        _ = responses[0].content


def test_averages_are_added_up_by_the_database(tmp_path: Path) -> None:
    class _SqliteStorage(MarketGuardStorage):
        def _init_database(self) -> None:
            with self._connect() as connection:
                connection.execute(
                    "CREATE TABLE marketguard_lowestbin_daily_aggregates "
                    "(item_key TEXT, snapshot_day TEXT, price_sum REAL, sample_count INTEGER)"
                )
                for row in (
                    ("STONE", "2026-01-31", 30.0, 3),
                    ("STONE", "2026-01-25", 50.0, 1),  # seventh day, the oldest one of the week
                    ("STONE", "2026-01-24", 200.0, 1),
                    ("STONE", "2026-01-02", 220.0, 1),  # thirtieth day
                    ("STONE", "2026-01-01", 9e9, 1),
                    ("STONE", "2026-02-01", 9e9, 1),  # after the anchor day
                    ("ORB", "2026-01-03", 7.0, 2),
                ):
                    connection.execute(
                        "INSERT INTO marketguard_lowestbin_daily_aggregates VALUES (?, ?, ?, ?)", row
                    )
                connection.commit()

        def _connect(self):
            connection = db.connect(str(tmp_path / "averages.sqlite"))
            connection.row_factory = db.Row
            return connection

    storage = _SqliteStorage("mariadb://unused@127.0.0.1/unused", 45)

    averages = storage.get_averages(["STONE", "ORB", "NEW", "STONE", " "], anchor_day=date(2026, 1, 31))

    assert {key: (window.avg_7d, window.avg_30d) for key, window in averages.items()} == {
        "STONE": (20.0, 500.0 / 6),
        "ORB": (None, 3.5),
        "NEW": (None, None),
    }
