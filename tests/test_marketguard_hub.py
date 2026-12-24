from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from urllib.parse import urljoin

import httpx
import pytest
from fastapi.testclient import TestClient

from app.marketguard_hub.config import MarketGuardHubSettings
from app.marketguard_hub.main import create_marketguard_hub_app
from app.marketguard_hub.mojang import MojangProfileResolver, ProfileLookup

PRICE_LIST_SCRIPT = Path(__file__).resolve().parents[1] / "js" / "marketguard-hub.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def test_marketguard_hub_root_renders_lowestbin_page() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert 'data-view="lowestbin"' in response.text
    assert 'data-api-url="/api/v2/lowestbin"' in response.text
    assert 'href="/market/"' in response.text
    assert 'href="/market/bazaar"' in response.text
    assert '/market/assets/css/hub.css' in response.text
    assert '/market/assets/css/marketguard-hub.css' in response.text
    assert '/market/assets/js/marketguard-hub.js' in response.text
    assert 'id="market-last-updated"' in response.text
    assert 'id="market-product-count"' in response.text
    assert 'id="market-data-state"' in response.text
    assert 'id="market-refresh-button"' in response.text
    assert 'id="market-refresh-countdown"' in response.text
    assert 'id="market-search-input"' in response.text
    assert 'id="market-sort-field"' in response.text
    assert 'id="market-alert-slot"' in response.text
    assert 'id="market-empty-state"' in response.text
    assert '<tbody id="market-grid">' in response.text
    assert 'id="market-more-button"' in response.text
    assert "The price list needs JavaScript." in response.text
    assert "bootstrap" not in response.text
    assert response.headers["content-security-policy"] == (
        "default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'; object-src 'none'; "
        "connect-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:"
    )
    assert response.headers["cache-control"] == "no-store, max-age=0"


def test_marketguard_hub_bazaar_renders_bazaar_page() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        response = client.get("/bazaar")

    assert response.status_code == 200
    assert 'data-view="bazaar"' in response.text
    assert 'data-api-url="/api/v1/bazaar"' in response.text
    assert re.findall(r'href="([^"]+)" aria-current="page"', response.text) == ["/market/bazaar"]
    columns = re.findall(r'<td.*?data-cell="(\w+)"', response.text, re.DOTALL)
    assert columns == ["buy", "sell", "spread", "buyVolume", "sellVolume"]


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
    assert ".market-head" in asset_response.text


def test_marketguard_hub_serves_assets_and_internal_health() -> None:
    app = create_marketguard_hub_app(_settings())

    with TestClient(app) as client:
        css_response = client.get("/assets/css/marketguard-hub.css")
        js_response = client.get("/assets/js/marketguard-hub.js")
        health_response = client.get("/internal/health")

    assert css_response.status_code == 200
    assert ".market-head" in css_response.text
    assert "market-refresh-countdown" in css_response.text
    assert ".tools-sort" in css_response.text
    assert ".tools-state" in css_response.text
    assert js_response.status_code == 200
    assert "IntersectionObserver" in js_response.text
    assert "formatCompactNumber" in js_response.text
    assert "market-refresh-countdown" in js_response.text
    assert "applyFiltersAndSort" in js_response.text
    assert "spreadPercentage" in js_response.text
    assert "/api/player-names" in js_response.text
    # Names of items and players are written by strangers.
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", js_response.text)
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
        assert len(assets) == 10
        assert len([asset for asset in assets if "?v=" in asset]) == 3, "two style sheets and the script"
        fonts = re.findall(r'url\("([^"]+)"\)', client.get("/market/assets/css/hub.css").text)
        assert fonts
        for asset in assets + [urljoin("/market/assets/css/hub.css", font) for font in fonts]:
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


@pytest.mark.parametrize(
    ("path", "heading", "intro", "first_order"),
    [
        (
            "/market/",
            "Lowest BIN",
            "The cheapest Buy It Now offers on Hypixel SkyBlock, compared with their 7-day average. "
            "One overpriced offer can distort it, so check past sales before you buy.",
            '<option value="deal:desc">Best deal</option>',
        ),
        (
            "/market/bazaar",
            "Bazaar",
            "What Bazaar items cost right now, and how far buy and sell prices are apart.",
            '<option value="spreadPercentage:desc">Widest spread</option>',
        ),
    ],
)
def test_marketguard_hub_pages_say_what_they_show_and_start_with_the_most_useful_order(
    path: str, heading: str, intro: str, first_order: str
) -> None:
    with TestClient(create_marketguard_hub_app(_settings())) as client:
        page = client.get(path).text

    assert f"<h1>{heading}</h1>" in page
    assert f"<p>{intro}</p>" in page
    assert re.search(r"<option.*</option>", page).group() == first_order
    assert '<a href="/legal-notice">' in page
    assert '<a href="/privacy">' in page
    assert "Made with ❤️ using Claude Code." in page


@pytest.mark.parametrize(("seconds", "words"), [(60, "every minute."), (90, "every 90 seconds.")])
def test_marketguard_hub_names_the_real_refresh_interval(seconds: int, words: str) -> None:
    with TestClient(create_marketguard_hub_app(MarketGuardHubSettings(refresh_interval_seconds=seconds))) as client:
        page = client.get("/").text

    assert f"Prices come from Hypixel SkyBlock and refresh {words}" in page
    assert f'data-refresh-interval-ms="{seconds * 1000}"' in page


@needs_node
@pytest.mark.parametrize("path", ["/", "/bazaar"])
def test_price_list_can_sort_by_every_column_head_in_both_directions(path: str) -> None:
    with TestClient(create_marketguard_hub_app(_settings())) as client:
        page = client.get(path).text

    heads = re.findall(r'data-sort="(\w+)"', page)
    orders = re.findall(r'<option value="(\w+):(\w+)">', page)
    assert len(heads) >= 5
    assert sorted(orders) == sorted((head, direction) for head in heads for direction in ("asc", "desc"))

    product = _bazaar_product() if path == "/bazaar" else _offer(avg7d=1, avg30d=1)
    item = _in_node(f"buildItems({json.dumps({'ITEM': product})})[0]")
    assert all(item[head] is not None for head in heads)


@needs_node
def test_price_list_shortens_numbers_without_rounding_into_the_wrong_unit() -> None:
    numbers = {
        1_421_300_000: "1.42B",
        2_500_000_000_000: "2,500B",
        999_995_000: "1B",
        999_994_000: "999.99M",
        149_500_000: "149.5M",
        139_000_000: "139M",
        999_950: "1M",
        999_949: "999.9k",
        64_200: "64.2k",
        10_000: "10k",
        9_999.6: "10k",
        9_999.4: "9,999",
        4_400: "4,400",
        999.6: "1,000",
        512.4: "512",
        40.25: "40.3",
        1.5: "1.5",
        0.015625: "0.02",
        0: "0",
        -0.001: "0",
        -10: "-10",
        -1_250_000: "-1.25M",
    }

    assert _in_node(f"{json.dumps(list(numbers))}.map(formatCompactNumber)") == list(numbers.values())
    assert _in_node("[null, undefined, NaN, Infinity].map(formatCompactNumber)") == ["-"] * 4
    assert _in_node("[-0, -0.004, 0.004].map(formatCompactNumber)") == ["0"] * 3


@needs_node
def test_price_list_shows_the_price_of_the_whole_stack() -> None:
    """The API price is per item, `count` is the stack size of the listing behind it."""
    products = {"KAT_FLOWER": _offer(price=2_400_000, count=8), "HYPERION": _offer(price=1_421_000_000, count=1)}

    stack, single = _in_node(f"buildItems({json.dumps(products)}).map(lowestBinTexts)")

    assert (stack["price"], stack["stack"]) == ("2.4M", "each, 8 for\u00a019.2M")
    assert (single["price"], single["stack"]) == ("1.42B", "")


@needs_node
@pytest.mark.parametrize(
    ("price", "average", "words", "bar"),
    [
        (21_900_000, 26_100_000, "16% below", ["below", 80]),
        (7_400_000, 7_100_000, "4% above", ["above", 20]),
        (512, 512, "same as usual", ["same", 0]),
        (99_700, 100_000, "same as usual", ["same", 0]),
        (100_300, 100_000, "same as usual", ["same", 0]),
        (60, 100, "40% below", ["below", 100]),
        (1, 5_000_000, "99% below", ["below", 100]),
        (5_400, 1_200, "350% above", ["above", 100]),
        (100_000_000, 1_000, "999%+ above", ["above", 100]),
        (99_999, 1_000_000_000, "99% below", ["below", 100]),
        # The API rounds averages to whole coins: 2 can mean 1.5, and 4 can mean 4.4.
        (1.5, 2, "same as usual", ["same", 0]),
        (4.4, 4, "same as usual", ["same", 0]),
        (1.4, 2, "30% below", ["below", 100]),
        (88_000_000, None, "No average yet", ["unknown", 0]),
        (0.3, 0, "No average yet", ["unknown", 0]),
    ],
)
def test_price_list_compares_the_price_with_the_usual_one(
    price: float, average: int | None, words: str, bar: list[object]
) -> None:
    products = {"ITEM": _offer(price=price, avg7d=average)}

    assert _in_node(f"buildItems({json.dumps(products)}).map(i => describeDeal(i.deal))") == [
        {"text": words, "tone": bar[0], "width": bar[1]}
    ]


@needs_node
def test_price_list_sorts_both_ways_and_keeps_items_without_a_value_at_the_end() -> None:
    products = {
        "DEARER": _offer(price=150, avg7d=100),
        "NEW_B": _offer(price=10, avg7d=None),
        "CHEAPER": _offer(price=60, avg7d=100),
        "SAME": _offer(price=100, avg7d=100),
        "NEW_A": _offer(price=900, avg7d=0),
        "SAME_TOO": _offer(price=7, avg7d=7),
    }

    def _order(field: str, direction: str) -> list[str]:
        return _in_node(f"sortItems(buildItems({json.dumps(products)}), '{field}', '{direction}').map(i => i.key)")

    assert _order("deal", "desc") == ["CHEAPER", "SAME", "SAME_TOO", "DEARER", "NEW_A", "NEW_B"]
    assert _order("deal", "asc") == ["DEARER", "SAME", "SAME_TOO", "CHEAPER", "NEW_A", "NEW_B"]
    assert _order("price", "desc") == ["NEW_A", "DEARER", "SAME", "CHEAPER", "NEW_B", "SAME_TOO"]
    assert _order("price", "asc") == ["SAME_TOO", "NEW_B", "CHEAPER", "SAME", "DEARER", "NEW_A"]
    assert _order("avg7d", "asc") == ["SAME_TOO", "CHEAPER", "DEARER", "SAME", "NEW_A", "NEW_B"]
    assert _order("title", "asc") == sorted(products)
    assert _order("title", "desc") == sorted(products, reverse=True)


@needs_node
def test_price_list_searches_names_and_ids_at_once() -> None:
    products = {
        "BAT_WAND": _offer(item_name="Spirit Sceptre"),
        "SPIRIT_BOW": _offer(item_name="Spirit Bow"),
        "TRICKY_ITEM": _offer(item_name="<b>Tricky</b> (.*)"),
        "ULTIMATE_WISE;5": _offer(item_name="Enchanted Book"),
        "NECRON_HELMET": _offer(item_name="Heroic Necron's Helmet"),
    }

    def _find(query: str) -> list[str]:
        return _in_node(f"findItems(buildItems({json.dumps(products)}), {json.dumps(query)}).map(i => i.key)")

    assert _find("spirit") == ["BAT_WAND", "SPIRIT_BOW"]
    assert _find("  bat_w ") == ["BAT_WAND"]
    assert _find("(.*)") == ["TRICKY_ITEM"]
    assert _find("zzz") == []
    assert len(_find("")) == 5
    # All books have the same name, only the id says which one it is.
    assert _find("ultimate wise 5") == ["ULTIMATE_WISE;5"]
    assert _find("necron helmet heroic") == ["NECRON_HELMET"]
    assert _find("necron\u2019s") == ["NECRON_HELMET"]


@needs_node
def test_price_list_knows_which_items_need_their_id_to_be_told_apart() -> None:
    products = {
        "SHARPNESS;6": _offer(item_name="Enchanted Book"),
        "GROWTH;6": _offer(item_name="Enchanted Book"),
        "HYPERION": _offer(item_name="Hyperion"),
    }

    assert _in_node(f"buildItems({json.dumps(products)}).map(i => i.isNameShared)") == [True, True, False]


@needs_node
def test_price_list_uses_the_spread_of_the_api() -> None:
    fragment = _in_node(f"bazaarTexts(buildItems({json.dumps({'SUPERIOR_FRAGMENT': _bazaar_product()})})[0])")

    assert fragment == {
        "title": "Superior Dragon Fragment",
        "key": "SUPERIOR_FRAGMENT",
        "buy": "64.2k",
        "sell": "59.8k",
        "spread": "4,400",
        "spreadPercentage": "7.4%",
        "buyVolume": "903k",
        "sellVolume": "761k",
    }
    assert _in_node("[-0, -0.04, 4997.519].map(p => bazaarTexts({ spreadPercentage: p }).spreadPercentage)") == [
        "0%",
        "0%",
        "4,998%",
    ]


@needs_node
def test_price_list_does_not_take_an_empty_side_of_the_bazaar_for_a_price_of_zero() -> None:
    products = {
        "NO_BUY_PRICE": _bazaar_product(buy=0.0, sell=5_000.0, spread=-5_000.0, spreadPercentage=-100.0),
        "NO_SELL_PRICE": _bazaar_product(buy=40.0, sell=0.0, spread=40.0, spreadPercentage=0.0),
        "TRADED": _bazaar_product(),
    }
    items = f"buildItems({json.dumps(products)})"

    texts = _in_node(f"{items}.map(bazaarTexts).map(t => [t.buy, t.sell, t.spread, t.spreadPercentage])")
    assert texts == [["-", "5,000", "-", "no"], ["40", "-", "-", "no"], ["64.2k", "59.8k", "4,400", "7.4%"]]
    for direction in ("asc", "desc"):
        order = _in_node(f"sortItems({items}, 'spreadPercentage', '{direction}').map(i => i.key)")
        assert order == ["TRADED", "NO_BUY_PRICE", "NO_SELL_PRICE"]


@needs_node
def test_price_list_says_the_day_of_the_prices() -> None:
    assert _in_node("formatUpdated(Date.UTC(2026, 11, 22, 23, 54, 40))") == "Updated 22 Dec 2026, 23:54 UTC"
    assert _in_node("formatUpdated(null)") == ""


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


def _in_node(expression: str) -> object:
    """Runs a part of the price list that needs no browser."""
    code = f"const market = require({json.dumps(str(PRICE_LIST_SCRIPT))}); with (market) console.log(JSON.stringify({expression}));"
    result = subprocess.run(["node", "-e", code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _offer(**fields: object) -> dict[str, object]:
    return {"price": 1.0, "auctioneerUuid": "b" * 32, "count": 1, "avg7d": None, "avg30d": None, **fields}


def _bazaar_product(**fields: object) -> dict[str, object]:
    return {
        "item_name": "Superior Dragon Fragment",
        "buy": 64_200.0,
        "sell": 59_800.0,
        "spread": 4_400.0,
        "spreadPercentage": 7.357859531772575,
        "buyVolume": 903_000,
        "sellVolume": 761_000,
        **fields,
    }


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
