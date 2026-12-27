"""One client must not be able to use up the memory, the database or the Hypixel quota of all others."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.marketguard_api import body_limit, routes
from app.marketguard_api.agent_names import AgentNames
from app.marketguard_api.body_limit import BodyLimitMiddleware
from app.marketguard_api.main import create_marketguard_app
from app.marketguard_hub.main import create_marketguard_hub_app
from test_marketguard_api import (
    _marketguard_settings,
    _MemoryMarketGuardStorage,
    _noop_marketguard_services,
    _ReadinessBazaarService,
    _ReadinessLowestBinService,
    _seed_bazaar_snapshot,
    _seed_lowestbin_snapshot,
    _training_hub_settings,
)
from test_marketguard_hub import _settings as _hub_settings

_LIMIT = body_limit.MAX_REQUEST_BODY_BYTES
_JSON = {"Content-Type": "application/json"}


class _Players:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def get_players(self, queries: list) -> dict[str, object]:
        self.asked += [query.player for query in queries]
        return {"status": "ok", "players": []}

    async def aclose(self) -> None:
        return None


def _api_client(players: _Players | None = None, **settings: object) -> TestClient:
    runtime_settings = _marketguard_settings(hypixel_api_key="key", trusted_proxies={"testclient"}, **settings)
    lowestbin_service, bazaar_service = _noop_marketguard_services(runtime_settings)
    return TestClient(create_marketguard_app(runtime_settings, lowestbin_service, bazaar_service, players or _Players()))


def _chunks(total_bytes: int) -> Iterator[bytes]:
    for _ in range(total_bytes // 1024 + 1):
        yield b" " * 1024


@pytest.mark.parametrize("path", ["/api/v2/lowestbin", "/api/v1/players", "/api/v1/player-finance"])
@pytest.mark.parametrize("chunked", [False, True])
def test_api_refuses_oversized_bodies(path: str, chunked: bool) -> None:
    body = _chunks(_LIMIT) if chunked else b" " * (_LIMIT + 1)
    with _api_client() as client:
        response = client.request("QUERY", path, content=body, headers=_JSON)

    assert response.status_code == 413
    assert response.json() == {"detail": "Request body is too large."}


@pytest.mark.parametrize("chunked", [False, True])
def test_market_page_refuses_oversized_bodies(chunked: bool) -> None:
    body = _chunks(_LIMIT) if chunked else b" " * (_LIMIT + 1)
    with TestClient(create_marketguard_hub_app(_hub_settings()), base_url="http://localhost") as client:
        response = client.post("/market/api/player-names", content=body, headers=_JSON)

    assert response.status_code == 413


def test_the_largest_valid_query_still_passes() -> None:
    products = [f"{index:03}{'X' * 188}" for index in range(99)] + ["HYPERION"]
    with _api_client() as client:
        response = client.request("QUERY", "/api/v2/lowestbin", json={"products": products})

    assert response.status_code == 200
    assert list(response.json()["products"]) == ["HYPERION"]


def test_an_endless_body_is_not_read_to_its_end() -> None:
    received = 0
    sent: list[dict] = []

    async def _receive() -> dict:
        nonlocal received
        received += 1
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    async def _send(message: dict) -> None:
        sent.append(message)

    async def _app(*_: object) -> None:
        raise AssertionError("The app must not see the request.")

    scope = {"type": "http", "path": "/", "headers": []}
    asyncio.run(BodyLimitMiddleware(_app)(scope, _receive, _send))

    assert sent[0]["status"] == 413
    assert received == _LIMIT // 1024 + 1


def test_a_body_that_does_not_arrive_in_time_is_given_up() -> None:
    sent: list[dict] = []

    async def _receive() -> dict:
        await asyncio.sleep(0.01)
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def _send(message: dict) -> None:
        sent.append(message)

    async def _app(*_: object) -> None:
        raise AssertionError("The app must not see the request.")

    scope = {"type": "http", "path": "/", "headers": []}
    app = BodyLimitMiddleware(_app, timeout_seconds=0.05)
    asyncio.run(asyncio.wait_for(app(scope, _receive, _send), 5))

    assert sent[0]["status"] == 408


def test_combined_app_only_limits_the_marketguard_routes(tmp_path: Path) -> None:
    settings = _marketguard_settings()
    app = create_app(_training_hub_settings(tmp_path), settings, *_noop_marketguard_services(settings), _Players())
    limits = [middleware.kwargs for middleware in app.user_middleware if middleware.cls is BodyLimitMiddleware]

    assert [set(limit["paths"]) for limit in limits] == [
        {"/api/v2/lowestbin", "/api/v1/bazaar", "/api/v1/players", "/api/v1/player-finance", "/api/v1/ready"}
    ]


def test_many_readiness_checks_share_one_look_at_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []

    class _Storage(_MemoryMarketGuardStorage):
        def read_lowestbin_state(self):
            reads.append("lowestbin")
            return super().read_lowestbin_state()

        def read_bazaar_state(self):
            reads.append("bazaar")
            return super().read_bazaar_state()

    storage = _Storage(retention_days=45)
    _seed_lowestbin_snapshot(storage, snapshot_last_updated=1_700_000_000_000, item_prices={"HYPERION": 1.0})
    _seed_bazaar_snapshot(storage, snapshot_last_updated=1_700_000_000_000)

    def _no_rows() -> None:
        raise AssertionError("The readiness needs the age of a snapshot, not its rows.")

    monkeypatch.setattr(storage, "read_lowestbin_snapshot", _no_rows)
    monkeypatch.setattr(storage, "read_bazaar_snapshot", _no_rows)
    clock = [1_000.0]
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    app = create_marketguard_app(
        _marketguard_settings(),
        _ReadinessLowestBinService(storage),
        _ReadinessBazaarService(storage),
        _Players(),
    )

    async def _ask(count: int) -> list[httpx.Response]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://api") as client:
            return await asyncio.gather(*(client.get("/api/v1/ready") for _ in range(count)))

    responses = asyncio.run(_ask(20))
    assert {response.status_code for response in responses} == {200}
    assert sorted(reads) == ["bazaar", "lowestbin"]

    clock[0] += 1.9
    asyncio.run(_ask(1))
    assert len(reads) == 2
    clock[0] += 0.2
    asyncio.run(_ask(1))
    assert len(reads) == 4


def _ask_for(client: TestClient, names: list[str], address: str = "203.0.113.1") -> httpx.Response:
    return client.request(
        "QUERY",
        "/api/v1/players",
        json={"players": [{"player": name} for name in names]},
        headers={"X-Forwarded-For": address},
    )


def test_one_client_can_only_look_up_ten_players_per_minute() -> None:
    players = _Players()
    with _api_client(players) as client:
        full_batch = [f"Player{index}" for index in range(10)]
        assert _ask_for(client, full_batch).status_code == 200
        refused = _ask_for(client, ["Another"])
        assert refused.status_code == 429
        assert 1 <= int(refused.headers["Retry-After"]) <= 60
        # Nothing was asked for, so an answer that is already there stays free.
        assert _ask_for(client, full_batch).status_code == 200
        assert _ask_for(client, ["Another"], address="203.0.113.2").status_code == 200

    assert players.asked == [*full_batch, "Another"]


def test_single_player_requests_of_the_mod_are_not_slowed_down() -> None:
    with _api_client() as client:
        assert [_ask_for(client, [f"Player{index}"]).status_code for index in range(4)] == [200, 200, 200, 429]


def test_player_lookups_are_unlimited_when_the_limit_is_switched_off() -> None:
    with _api_client(players_rate_limit_per_minute=0) as client:
        for batch in range(3):
            assert _ask_for(client, [f"Player{batch}{index}" for index in range(10)]).status_code == 200


def _metric_entries(client: TestClient) -> set[tuple[str, str]]:
    entries = client.app.state.live_api_metrics._entry_total
    return {(endpoint, agent) for endpoint, agent in entries}


def test_made_up_clients_do_not_fill_the_request_metrics() -> None:
    with _api_client(lowestbin_rate_limit_per_minute=1) as client:
        client.app.state.persistent_api_metrics.flush = lambda: True
        for agent in ("ScamScreener/2.4.1+26.1", f"ScamScreener/{'9' * 400}+1", "ScamScreener/<b>+1", "curl/8"):
            client.get("/api/v1/bazaar", headers={"User-Agent": agent})
        assert _metric_entries(client) == {
            ("/api/v1/bazaar", "2.4.1 26.1"),
            ("/api/v1/bazaar", "Other"),
            ("/api/v1/bazaar", "curl"),
        }

        for index in range(300):
            client.get("/api/v1/bazaar", headers={"User-Agent": f"ScamScreener/{index}+1"})
            client.get(f"/api/v1/{index}")
        entries = _metric_entries(client)

    assert len(entries) < 210
    assert {endpoint for endpoint, _agent in entries} == {"/api/v1/bazaar", "/api/unknown"}


def test_the_request_metrics_name_the_real_clients() -> None:
    names = {
        "MarketGuard/1.4.0": "MarketGuard/1.4.0",
        "Java-http-client/21.0.7": "Java-http-client/21.0.7",
        "Wget": "Wget",
        "Mozilla/5.0 (X11; Linux x86_64)": "Browser (HTTPS)",
        "Caf\u00e9/1": "Other",
    }
    with _api_client() as client:
        client.app.state.persistent_api_metrics.flush = lambda: True
        for agent in names:
            client.get("/api/v1/bazaar", headers={"User-Agent": agent.encode("latin-1")})
        assert _metric_entries(client) == {("/api/v1/bazaar", name) for name in names.values()}


def test_made_up_names_do_not_push_out_the_mod_versions() -> None:
    agents = AgentNames()
    names = {agents.bounded(f"Client/{index}") for index in range(1000)}
    assert len(names) == 201
    assert agents.bounded("Client/999") == "Other"
    assert agents.bounded("Client/1") == "Client/1"
    assert agents.bounded("ScamScreener/2.7.0+26.2") == "2.7.0 26.2"
