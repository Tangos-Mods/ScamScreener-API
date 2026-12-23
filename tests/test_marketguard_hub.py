from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Sequence

import httpx
import pytest
from fastapi.testclient import TestClient

from app.marketguard_hub.config import MarketGuardHubSettings
from app.marketguard_hub.main import create_marketguard_hub_app
from app.marketguard_hub.mojang import MojangProfileResolver, ProfileLookup


def test_marketguard_hub_root_renders_lowestbin_page() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert 'data-view="lowestbin"' in response.text
    assert 'data-api-url="/api/v2/lowestbin"' in response.text
    assert 'href="/market/"' in response.text
    assert 'href="/market/bazaar"' in response.text
    assert '/market/assets/css/bootstrap.min.css' in response.text
    assert '/market/assets/css/marketguard-hub.css' in response.text
    assert '/market/assets/js/marketguard-hub.js' in response.text
    assert 'id="market-last-updated"' in response.text
    assert 'id="market-product-count"' in response.text
    assert 'id="market-data-state"' in response.text
    assert 'id="market-refresh-button"' in response.text
    assert 'id="market-refresh-countdown"' in response.text
    assert 'id="market-search-input"' in response.text
    assert 'id="market-search-field"' in response.text
    assert 'id="market-sort-field"' in response.text
    assert 'id="market-sort-direction"' in response.text
    assert 'class="market-hero-status"' not in response.text
    assert 'class="market-toolbar"' not in response.text
    assert "Content-Security-Policy" in response.headers
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store, max-age=0"


def test_marketguard_hub_bazaar_renders_bazaar_page() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        response = client.get("/bazaar")

    assert response.status_code == 200
    assert 'data-view="bazaar"' in response.text
    assert 'data-api-url="/api/v1/bazaar"' in response.text
    assert 'aria-current="page"' in response.text


def test_marketguard_hub_prefixed_routes_render_without_caddy_strip_prefix() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        root_response = client.get("/market/")
        bazaar_response = client.get("/market/bazaar")
        asset_response = client.get("/market/assets/css/marketguard-hub.css")

    assert root_response.status_code == 200
    assert 'data-view="lowestbin"' in root_response.text
    assert bazaar_response.status_code == 200
    assert 'data-view="bazaar"' in bazaar_response.text
    assert asset_response.status_code == 200
    assert "--market-radius: 4px;" in asset_response.text


def test_marketguard_hub_serves_assets_and_internal_health() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        css_response = client.get("/assets/css/marketguard-hub.css")
        js_response = client.get("/assets/js/marketguard-hub.js")
        health_response = client.get("/internal/health")

    assert css_response.status_code == 200
    assert "--market-radius: 4px;" in css_response.text
    assert "text-overflow: ellipsis;" in css_response.text
    assert "market-refresh-button" in css_response.text
    assert "market-search-row" in css_response.text
    assert "market-sort-panel" in css_response.text
    assert js_response.status_code == 200
    assert "IntersectionObserver" in js_response.text
    assert "formatCompactNumber" in js_response.text
    assert "market-refresh-countdown" in js_response.text
    assert "applyFiltersAndSort" in js_response.text
    assert "spreadPercentage" in js_response.text
    assert "/api/player-names" in js_response.text
    assert health_response.status_code == 200
    assert health_response.json()["service"] == "marketguard-hub"


def test_marketguard_hub_player_name_lookup_endpoint_batches_uuid_resolution() -> None:
    resolver = _FakeResolver({"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": "Notch"})
    app = create_marketguard_hub_app(_settings(), profile_resolver=resolver)

    with TestClient(app) as client:
        response = client.post(
            "/api/player-names",
            json={
                "uuids": [
                    "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "invalid",
                    "cccccccccccccccccccccccccccccccc",
                ]
            },
        )

    assert response.status_code == 200
    assert response.json() == {
        "playerNames": {
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": "Notch",
        },
        "unavailable": [],
    }
    assert resolver.calls == [["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "cccccccccccccccccccccccccccccccc"]]


def test_marketguard_hub_trailing_slash_stays_below_the_public_prefix() -> None:
    """Caddy strips /market, so /market/bazaar/ arrives as /bazaar/. The redirect has to add it again."""
    app = create_marketguard_hub_app(_settings())

    with TestClient(app, follow_redirects=False) as client:
        locations = [client.get(path).headers["location"] for path in ("/bazaar/", "/market/bazaar/", "/market")]

    assert locations == ["/market/bazaar", "/market/bazaar", "/market/"]


@pytest.mark.parametrize("path", ["/", "/market/", "/bazaar", "/market/bazaar", "/internal/health"])
def test_marketguard_hub_answers_head_requests(path: str) -> None:
    with TestClient(create_marketguard_hub_app(_settings())) as client:
        response = client.head(path)

    assert response.status_code == 200
    assert response.content == b""


def test_marketguard_hub_assets_are_revalidated_instead_of_sent_again() -> None:
    with TestClient(create_marketguard_hub_app(_settings())) as client:
        assets = re.findall(r'(?:href|src)="(/market/assets/[^"]+)"', client.get("/").text)
        assert len(assets) == 3
        for asset in assets:
            response = client.get(asset)
            assert response.headers["cache-control"] == "public, no-cache"
            assert "pragma" not in response.headers
            again = client.get(asset, headers={"If-None-Match": response.headers["etag"]})
            assert again.status_code == 304


def test_marketguard_hub_limits_name_lookups_per_client() -> None:
    settings = MarketGuardHubSettings(trusted_proxies=frozenset({"testclient"}), player_names_rate_limit_per_minute=2)
    app = create_marketguard_hub_app(settings, profile_resolver=_FakeResolver({}))

    def _lookup(client: TestClient, client_ip: str) -> httpx.Response:
        return client.post("/api/player-names", json={"uuids": []}, headers={"X-Forwarded-For": client_ip})

    with TestClient(app) as client:
        assert [_lookup(client, "203.0.113.1").status_code for _ in range(3)] == [200, 200, 429]
        assert int(_lookup(client, "203.0.113.1").headers["retry-after"]) >= 1
        assert _lookup(client, "203.0.113.2").status_code == 200


_UPSTREAM_FAILURES: dict[str, Callable[[httpx.Request], httpx.Response]] = {
    "rate limited": lambda _request: httpx.Response(429),
    "server error": lambda _request: httpx.Response(503),
    "not json": lambda _request: httpx.Response(200, content=b"<html>"),
    "not an object": lambda _request: httpx.Response(200, json=["Notch"]),
    "no name": lambda _request: httpx.Response(200, json={"id": "x"}),
}


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


@pytest.mark.parametrize("failure", [*_UPSTREAM_FAILURES, "timeout"])
def test_resolver_asks_again_soon_after_a_temporary_failure(failure: str, caplog: pytest.LogCaptureFixture) -> None:
    """Such a player used to count as unknown for half an hour, for every visitor."""
    now = [0.0]
    broken = [True]
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if broken[0]:
            return _UPSTREAM_FAILURES.get(failure, _raise_timeout)(request)
        return httpx.Response(200, json={"name": "Notch"})

    async def _exercise() -> None:
        resolver = _resolver(_handler, clock=lambda: now[0])
        assert await resolver.resolve_many([_uuid(1)]) == ProfileLookup(names={}, unavailable=[_uuid(1)])
        assert await resolver.resolve_many([_uuid(1)]) == ProfileLookup(names={}, unavailable=[_uuid(1)])
        assert len(calls) == 1

        broken[0] = False
        now[0] = 31.0
        assert await resolver.resolve_many([_uuid(1)]) == ProfileLookup(names={_uuid(1): "Notch"}, unavailable=[])

    with caplog.at_level(logging.DEBUG, logger="app"):
        asyncio.run(_exercise())
    assert _uuid(1) not in caplog.text


@pytest.mark.parametrize("status_code", [204, 404])
def test_resolver_remembers_unknown_players(status_code: int) -> None:
    calls: list[int] = []

    async def _exercise() -> None:
        resolver = _resolver(lambda _request: calls.append(1) or httpx.Response(status_code))
        for _ in range(3):
            assert await resolver.resolve_many([_uuid(1)]) == ProfileLookup(names={}, unavailable=[])

    asyncio.run(_exercise())
    assert len(calls) == 1


def test_resolver_waits_as_long_as_mojang_asks_for() -> None:
    now = [0.0]
    calls: list[int] = []

    def _handler(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "120"})

    async def _exercise() -> None:
        resolver = _resolver(_handler, clock=lambda: now[0])
        for batch in range(10):
            uuids = [_uuid(batch * 24 + index) for index in range(24)]
            assert (await resolver.resolve_many(uuids)).unavailable == uuids
        # At most the lookups that were under way when the first answer arrived.
        assert len(calls) <= 4

        calls.clear()
        now[0] = 121.0
        await resolver.resolve_many([_uuid(999)])
        assert len(calls) == 1

    asyncio.run(_exercise())


def test_resolver_shares_lookups_between_visitors() -> None:
    calls: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"name": "Notch"})

    async def _exercise() -> None:
        resolver = _resolver(_handler)
        uuids = [_uuid(index) for index in range(24)]
        for lookup in await asyncio.gather(*(resolver.resolve_many(uuids) for _ in range(20))):
            assert lookup == ProfileLookup(names={player_uuid: "Notch" for player_uuid in uuids}, unavailable=[])

    asyncio.run(_exercise())
    assert len(calls) == 24


def test_resolver_keeps_a_bounded_number_of_names() -> None:
    async def _exercise() -> None:
        resolver = _resolver(lambda _request: httpx.Response(200, json={"name": "Notch"}), max_cache_entries=50)
        for batch in range(5):
            await resolver.resolve_many([_uuid(batch * 24 + index) for index in range(24)])
        assert len(resolver._cache) == 50

    asyncio.run(_exercise())


def _uuid(number: int) -> str:
    return f"{number:032x}"


def _resolver(handler: Callable, **options: object) -> MojangProfileResolver:
    client = httpx.AsyncClient(base_url="https://mojang.invalid", transport=httpx.MockTransport(handler))
    return MojangProfileResolver(client=client, **options)


def _settings() -> MarketGuardHubSettings:
    return MarketGuardHubSettings(
        host="0.0.0.0",
        port=8082,
        public_base_url="https://scamscreener.example.com",
        allowed_hosts=("testserver", "scamscreener.example.com"),
        enforce_https=True,
        base_path="/market",
        refresh_interval_seconds=60,
    )


class _FakeResolver:
    def __init__(self, mapping: dict[str, str]) -> None:
        self._mapping = mapping
        self.calls: list[list[str]] = []

    async def resolve_many(self, uuids: Sequence[str]) -> ProfileLookup:
        normalized = [
            str(value).strip().lower()
            for value in uuids
            if len(str(value).strip().replace("-", "")) == 32
            and all(character in "0123456789abcdef" for character in str(value).strip().lower().replace("-", ""))
        ]
        self.calls.append(normalized)
        return ProfileLookup(
            names={player_uuid: self._mapping[player_uuid] for player_uuid in normalized if player_uuid in self._mapping},
            unavailable=[],
        )

    async def aclose(self) -> None:
        return None
