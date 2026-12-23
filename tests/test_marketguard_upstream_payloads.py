"""Hypixel answers nobody planned for must cost one listing or one player, never the whole response."""

from __future__ import annotations

import base64
import gzip
import json
import struct
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.marketguard_api.item_keys import resolve_auction_item
from app.marketguard_api.main import create_marketguard_app
from app.marketguard_api.service import build_lowestbin_index
from test_marketguard_api import (
    _auction,
    _compound_payload,
    _encode_compound_fields,
    _encode_item_bytes,
    _marketguard_bazaar_service,
    _marketguard_player_service,
    _marketguard_service,
    _marketguard_settings,
    _MemoryMarketGuardStorage,
    _named_tag,
    _noop_marketguard_services,
    _relative_snapshot_time,
    _seed_bazaar_snapshot,
    _seed_lowestbin_snapshot,
    _string_payload,
    _tag_byte,
    _tag_compound,
    _tag_list,
)

_LAST_UPDATED = 1_700_000_000_000
_COUNT_ONE = _tag_byte("Count", 1)
_STONE = _encode_compound_fields({"id": "STONE"})


def _raw_item_bytes(count_tag: bytes, extra_attributes: bytes) -> str:
    item = _compound_payload(
        count_tag,
        _tag_compound("tag", _compound_payload(_tag_compound("ExtraAttributes", extra_attributes))),
    )
    root = bytes([10]) + _string_payload("") + _compound_payload(_tag_list("i", 10, item))
    return base64.b64encode(gzip.compress(root)).decode("ascii")


def _pet(pet_info: str) -> dict[str, str]:
    return {"item_bytes": _raw_item_bytes(_COUNT_ONE, _encode_compound_fields({"id": "PET", "petInfo": pet_info}))}


def _nested_compounds(depth: int) -> bytes:
    return _tag_compound("a", b"\x0a\x00\x01a" * depth + b"\x00" * (depth + 1))


def _stone_with(extra_tag: bytes) -> dict[str, str]:
    payload = _compound_payload(_named_tag(8, "id", _string_payload("STONE")), extra_tag)
    return {"item_bytes": _raw_item_bytes(_COUNT_ONE, payload)}


def _app_with_stored_snapshots(auction_handler, bazaar_handler=None):
    """Standalone API whose stored snapshots are past their TTL but may still be served as stale."""
    settings = _marketguard_settings()
    storage = _MemoryMarketGuardStorage(retention_days=settings.history_retention_days)
    generated_at = _relative_snapshot_time(120)
    _seed_lowestbin_snapshot(
        storage,
        snapshot_last_updated=_LAST_UPDATED - 60_000,
        item_prices={"HYPERION": 5.0},
        generated_at=generated_at,
    )
    _seed_bazaar_snapshot(storage, snapshot_last_updated=_LAST_UPDATED - 60_000, generated_at=generated_at)
    return create_marketguard_app(
        settings=settings,
        service=_marketguard_service(settings, auction_handler, storage=storage),
        bazaar_service=_marketguard_bazaar_service(settings, bazaar_handler or auction_handler, storage=storage),
    )


@pytest.mark.parametrize(
    "odd_auction",
    [
        pytest.param(_pet("null"), id="pet-info-null"),
        pytest.param(_pet("[]"), id="pet-info-list"),
        pytest.param(_pet('"ENDERMAN"'), id="pet-info-string"),
        pytest.param(_pet('{"exp":' + "9" * 5000 + "}"), id="pet-info-huge-integer"),
        pytest.param(_pet("[" * 60_000), id="pet-info-deep-json"),
        pytest.param(
            {"item_bytes": _raw_item_bytes(_named_tag(6, "Count", struct.pack(">d", float("inf"))), _STONE)},
            id="count-infinite",
        ),
        pytest.param(
            {"item_bytes": _raw_item_bytes(_named_tag(5, "Count", struct.pack(">f", float("nan"))), _STONE)},
            id="count-nan",
        ),
        pytest.param(_stone_with(_nested_compounds(1_000)), id="deeply-nested-nbt"),
        pytest.param({"starting_bid": 10**400}, id="price-too-large-for-a-float"),
        pytest.param({"item_bytes": _encode_item_bytes(count=1, extra_attributes={"id": "X" * 200})}, id="over-long-key"),
        pytest.param(_pet('{"type":"B\\ud83d","tier":"EPIC"}'), id="key-with-lone-surrogate"),
        pytest.param({"item_name": "Stone \ud83d"}, id="item-name-with-lone-surrogate"),
        pytest.param({"item_name": {"text": "Stone"}, "auctioneer": 7, "starting_bid": "5"}, id="wrong-field-types"),
    ],
)
def test_one_odd_auction_does_not_cost_the_other_items(odd_auction: dict[str, Any]) -> None:
    body = json.dumps(
        {
            "success": True,
            "totalPages": 1,
            "lastUpdated": _LAST_UPDATED,
            "auctions": [_auction("HYPERION", 98_000_000), {**_auction("STONE", 5), **odd_auction}],
        }
    )

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    with TestClient(_app_with_stored_snapshots(_handler), raise_server_exceptions=False) as client:
        response = client.get("/api/v2/lowestbin")

    assert response.status_code == 200, response.text
    assert response.headers["x-data-stale"] == "false"
    products = response.json()["products"]
    assert products["HYPERION"]["price"] == 98_000_000.0
    # MariaDB stores the keys in a VARCHAR(191); one longer key would make it reject every row.
    assert all(len(item_key) <= 191 and item_key.isascii() for item_key in products)


def _quick_status(*, buy_price: str = "1", buy_volume: str = "1") -> str:
    return (
        f'{{"success":true,"lastUpdated":{_LAST_UPDATED},"products":{{"A":{{"quick_status":{{'
        f'"buyPrice":{buy_price},"sellPrice":1,"buyVolume":{buy_volume},"sellVolume":1,'
        '"buyMovingWeek":1,"sellMovingWeek":1}}}}'
    )


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param("/api/v2/lowestbin", "null", id="lowestbin-null"),
        pytest.param("/api/v2/lowestbin", "[]", id="lowestbin-list"),
        pytest.param("/api/v2/lowestbin", "[" * 200_000, id="lowestbin-deep-json"),
        pytest.param(
            "/api/v2/lowestbin",
            '{"success":true,"totalPages":1,"auctions":[],"lastUpdated":1e400}',
            id="lowestbin-infinite-timestamp",
        ),
        pytest.param(
            "/api/v2/lowestbin",
            f'{{"success":true,"totalPages":1,"lastUpdated":{_LAST_UPDATED},"auctions":[]}}',
            id="lowestbin-no-auctions",
        ),
        pytest.param("/api/v2/lowestbin", f'{{"success":true,"lastUpdated":{_LAST_UPDATED}}}', id="lowestbin-no-key"),
        pytest.param(
            "/api/v2/lowestbin",
            json.dumps(
                {
                    "success": True,
                    "totalPages": 1,
                    "lastUpdated": _LAST_UPDATED,
                    "auctions": [{**_auction("HYPERION", 9), "item_bytes": {"type": 0, "data": "x"}}],
                }
            ),
            id="lowestbin-changed-item-format",
        ),
        pytest.param("/api/v1/bazaar", "null", id="bazaar-null"),
        pytest.param("/api/v1/bazaar", "[]", id="bazaar-list"),
        pytest.param(
            "/api/v1/bazaar",
            f'{{"success":true,"lastUpdated":{_LAST_UPDATED},"products":{{}}}}',
            id="bazaar-no-products",
        ),
        pytest.param("/api/v1/bazaar", _quick_status(buy_price="1" + "0" * 400), id="bazaar-price-too-large"),
        pytest.param("/api/v1/bazaar", _quick_status(buy_volume="1e400"), id="bazaar-infinite-volume"),
        pytest.param("/api/v1/bazaar", _quick_status(buy_volume=str(2**63)), id="bazaar-volume-too-large-for-mariadb"),
    ],
)
def test_unusable_upstream_answer_keeps_the_stored_snapshot(path: str, body: str) -> None:
    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    with TestClient(_app_with_stored_snapshots(_handler), raise_server_exceptions=False) as client:
        response = client.get(path)

    assert response.status_code == 200, response.text
    assert response.headers["x-data-stale"] == "true"
    assert response.json()["products"], "the last good snapshot was replaced by an empty one"


@pytest.mark.parametrize(("delivered", "is_stale"), [(4, "true"), (5, "false")])
def test_incomplete_auction_house_is_not_published(delivered: int, is_stale: str) -> None:
    """A page that comes back short passes as valid but hides the cheapest listing of some items."""

    async def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "success": True,
                "totalPages": 1,
                "totalAuctions": 5,
                "lastUpdated": _LAST_UPDATED,
                "auctions": [_auction("HYPERION", 98_000_000)] * delivered,
            },
        )

    with TestClient(_app_with_stored_snapshots(_handler)) as client:
        response = client.get("/api/v2/lowestbin")

    assert response.status_code == 200
    assert response.headers["x-data-stale"] == is_stale


@pytest.mark.parametrize("tier", ["SPECIAL", "VERY_SPECIAL"])
def test_phoenix_pets_are_listed_under_the_key_the_mod_asks_for(tier: str) -> None:
    """Phoenix only exists in two tiers without a rarity index; the mod then looks up the bare pet type."""
    pet_info = {"petInfo": json.dumps({"type": "PHOENIX", "tier": tier})}

    low_level = resolve_auction_item(
        _auction("PET", 80_000_000, item_name="[Lvl 34] Phoenix", extra_attributes=pet_info)
    )
    max_level = resolve_auction_item(
        _auction("PET", 249_000_000, item_name="[Lvl 100] Phoenix", extra_attributes=pet_info)
    )

    assert low_level is not None and low_level.keys == ("PHOENIX",)
    assert max_level is not None and max_level.keys == ("PHOENIX", "PHOENIX+100")


def test_pets_with_an_unknown_tier_stay_out_of_the_index() -> None:
    index = build_lowestbin_index(
        [_auction("PET", 1, extra_attributes={"petInfo": json.dumps({"type": "BEE", "tier": "ULTRA"})})]
    )

    assert index.lowest_bins == {}


_DEEP_NBT = base64.b64encode(
    gzip.compress(bytes([10]) + b"\x00\x00" + b"\x0a\x00\x01a" * 1_000 + b"\x00" * 1_001)
).decode("ascii")


@pytest.mark.parametrize(
    ("player_override", "member_override"),
    [
        pytest.param({"firstLogin": float("inf")}, {}, id="infinite-first-login"),
        pytest.param({"displayname": "A\ud83d"}, {}, id="name-with-lone-surrogate"),
        pytest.param({}, {"currencies": {"coin_purse": 10**400}}, id="purse-too-large"),
        pytest.param({}, {"inventory": {"inv_armor": {"data": _DEEP_NBT}}}, id="deeply-nested-armor"),
        pytest.param({}, {"player_data": {"experience": {"SKILL_FARMING": 10**400}}}, id="experience-too-large"),
    ],
)
def test_one_odd_player_does_not_cost_the_other_players(
    tmp_path: Path,
    player_override: dict[str, Any],
    member_override: dict[str, Any],
) -> None:
    odd_uuid, healthy_uuid = "a" * 32, "b" * 32

    async def _handler(request: httpx.Request) -> httpx.Response:
        player_uuid = request.url.params.get("uuid", "")
        player = {"displayname": f"Player{player_uuid[:1]}", "firstLogin": 1_587_483_921_000}
        member: dict[str, Any] = {"currencies": {"coin_purse": 5.5}}
        if player_uuid == odd_uuid:
            player.update(player_override)
            member.update(member_override)
        payload = {
            "/v2/resources/skyblock/skills": {"skills": {"FARMING": {"maxLevel": 1, "levels": []}}},
            "/v2/player": {"player": player},
            "/v2/skyblock/profiles": {
                "profiles": [{"profile_id": "d" * 32, "selected": True, "members": {player_uuid: member}}]
            },
        }[request.url.path]
        return httpx.Response(200, content=json.dumps({"success": True, **payload}))

    settings = _marketguard_settings(hypixel_api_key="test-hypixel-key")
    lowestbin_service, bazaar_service = _noop_marketguard_services(settings)
    app = create_marketguard_app(
        settings=settings,
        service=lowestbin_service,
        bazaar_service=bazaar_service,
        player_service=_marketguard_player_service(settings, _handler, _handler),
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(
            "QUERY",
            "/api/v1/players",
            json={"players": [{"player": odd_uuid}, {"player": healthy_uuid}]},
        )

    assert response.status_code == 200, response.text
    odd, healthy = response.json()["players"]
    assert odd["uuid"] == odd_uuid
    assert healthy["name"] == "Playerb"
    assert healthy["profile"]["wealth"]["purse"] == 5.5


def test_one_unforeseen_player_error_is_reported_as_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    odd_uuid, healthy_uuid = "a" * 32, "b" * 32

    class _Client:
        async def fetch_skyblock_skills(self) -> dict[str, dict[str, Any]]:
            return {}

        async def reserve_requests(self, _count: int) -> None:
            return None

        async def fetch_player(self, player_uuid: str) -> dict[str, Any]:
            if player_uuid == odd_uuid:
                raise KeyError("unforeseen")
            return {"displayname": "Healthy"}

        async def fetch_profiles(self, _player_uuid: str) -> list[dict[str, Any]]:
            return []

        async def aclose(self) -> None:
            return None

    settings = _marketguard_settings(hypixel_api_key="test-hypixel-key")
    lowestbin_service, bazaar_service = _noop_marketguard_services(settings)
    from app.marketguard_api.player_service import PlayerService

    app = create_marketguard_app(
        settings=settings,
        service=lowestbin_service,
        bazaar_service=bazaar_service,
        player_service=PlayerService(settings, hypixel_client=_Client()),
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.request(
            "QUERY",
            "/api/v1/players",
            json={"players": [{"player": odd_uuid}, {"player": healthy_uuid}]},
        )

    assert response.status_code == 200, response.text
    odd, healthy = response.json()["players"]
    assert odd["status"] == "unavailable"
    assert healthy["name"] == "Healthy"
    # The failure has to be diagnosable, but without the player's identity in the log.
    assert "KeyError" in caplog.text
    assert odd_uuid not in caplog.text
