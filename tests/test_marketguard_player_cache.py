"""Known players must cost few requests, and an old result is better than none."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app.marketguard_api import cache, player_service
from app.marketguard_api.cache import CachedResponse, LocalResponseCache, ResponseCacheChain
from app.marketguard_api.client import HypixelPlayerClient, MojangNameClient
from app.marketguard_api.main import create_marketguard_app
from app.marketguard_api.player_service import PlayerService
from test_marketguard_api import _marketguard_settings, _noop_marketguard_services
from test_marketguard_outages import _HypixelPlayers, _limit_hypixel_key, _look_up

_UUID = "a" * 32
_PLAYER = "/v2/player"
_PROFILES = "/v2/skyblock/profiles"


class _Setup:
    def __init__(self, monkeypatch, *, max_requests: int = 300) -> None:
        self.key_clock = _limit_hypixel_key(monkeypatch, max_requests=max_requests)
        self.now = player_service._epoch_millis()
        monkeypatch.setattr(player_service, "_epoch_millis", lambda: self.now)
        self.hypixel = _HypixelPlayers()
        self.hypixel.answers[_PLAYER] = {"player": {"displayname": "Tester", "firstLogin": 1_500_000_000_000}}
        self.mojang_status = 200
        self.mojang_requests = 0
        settings = _marketguard_settings(hypixel_api_key="test-hypixel-key", players_rate_limit_per_minute=0)
        lowestbin_service, bazaar_service = _noop_marketguard_services(settings)
        self.app = create_marketguard_app(
            settings=settings,
            service=lowestbin_service,
            bazaar_service=bazaar_service,
            player_service=PlayerService(
                settings,
                hypixel_client=HypixelPlayerClient(settings, client=self._client(self.hypixel, "https://hypixel.test/v2")),
                mojang_client=MojangNameClient(settings, client=self._client(self._mojang, "https://api.mojang.com")),
                cache=ResponseCacheChain(LocalResponseCache(ttl_seconds=60, max_entries=100)),
            ),
        )
        # Only the cache of the service is tested here, not the one for whole answers.
        self.app.state.marketguard_response_cache = None

    @staticmethod
    def _client(handler, base_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=base_url)

    async def _mojang(self, _request: httpx.Request) -> httpx.Response:
        self.mojang_requests += 1
        return httpx.Response(self.mojang_status, json={"id": _UUID, "name": "Tester"})

    def pass_minutes(self, minutes: int) -> None:
        self.now += minutes * 60_000

    def ask(self, *players: str) -> httpx.Response:
        self.hypixel.sent.clear()
        return _look_up(self.app, *players)


def test_a_known_player_costs_no_request_and_later_only_one(monkeypatch) -> None:
    setup = _Setup(monkeypatch)
    first = setup.ask("Tester")
    assert sorted(setup.hypixel.sent) == [_PLAYER, _PROFILES]

    setup.pass_minutes(9)
    assert setup.ask("tester").json() == first.json()
    assert setup.ask(_UUID).json() == first.json()
    assert setup.hypixel.sent == []

    setup.pass_minutes(1)
    renewed = setup.ask("Tester").json()
    assert setup.hypixel.sent == [_PROFILES]
    assert renewed["status"] == "ok"
    assert renewed["players"][0]["firstJoin"] == 1_500_000_000_000
    assert renewed["players"][0]["fetchedAt"] == setup.now
    assert setup.mojang_requests == 1


def test_the_old_result_stands_in_when_the_key_is_used_up(monkeypatch) -> None:
    setup = _Setup(monkeypatch, max_requests=4)
    first = setup.ask("Tester").json()
    assert setup.ask("c" * 32).status_code == 200
    setup.pass_minutes(30)

    old = setup.ask("Tester")
    assert (old.status_code, old.headers["X-Data-Stale"], old.json()["status"]) == (200, "true", "stale")
    assert old.json()["players"] == first["players"]
    # A player without an old result still gets the honest answer.
    assert setup.ask("Tester", "b" * 32).status_code == 503
    assert setup.hypixel.sent == []


@pytest.mark.parametrize("failure", ["throttled", "broken"])
def test_the_old_result_stands_in_when_hypixel_fails(monkeypatch, failure: str) -> None:
    setup = _Setup(monkeypatch)
    first = setup.ask("Tester").json()
    setup.pass_minutes(30)
    if failure == "throttled":
        setup.hypixel.rate_limited = {}
    else:
        setup.hypixel.answers[_PROFILES] = {"profiles": "broken"}

    old = setup.ask("Tester").json()
    assert (old["status"], old["players"]) == ("stale", first["players"])


def test_a_failed_name_lookup_is_not_kept(monkeypatch) -> None:
    setup = _Setup(monkeypatch)
    setup.app.state.marketguard_response_cache = ResponseCacheChain(LocalResponseCache(ttl_seconds=60, max_entries=9))
    setup.mojang_status = 429
    assert setup.ask("Tester").json()["players"][0]["status"] == "unavailable"

    setup.mojang_status = 200
    assert setup.ask("Tester").json()["players"][0]["uuid"] == _UUID




def test_an_entry_can_outlive_the_usual_time_of_the_cache(monkeypatch) -> None:
    now = [0.0]
    monkeypatch.setattr(cache, "time", SimpleNamespace(monotonic=lambda: now[0]))
    local = LocalResponseCache(ttl_seconds=60, max_entries=9)
    entry = CachedResponse(payload={}, is_stale=False)

    async def _exercise() -> list[bool]:
        await local.set("short", entry)
        await local.set("long", entry, 600)
        now[0] = 61.0
        return [await local.get("short") is None, await local.get("long") is None]

    assert asyncio.run(_exercise()) == [True, False]
