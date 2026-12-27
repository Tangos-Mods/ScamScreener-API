"""The requests that Cloudflare answers never reach the hub, so the page asks Cloudflare for them."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from typing import Any

import httpx
import pytest

from app.training_hub.config.settings import TrainingHubSettings
from app.training_hub.http.cloudflare_metrics import CloudflareMetrics
from test_training_hub_pages import _signed_in, _text, settings  # noqa: F401 - a fixture


def _group(count: int, size: int, status: str, path: str = "", agent: str = "") -> dict[str, Any]:
    return {
        "count": count,
        "sum": {"edgeResponseBytes": size},
        "dimensions": {"cacheStatus": status, "clientRequestPath": path, "userAgent": agent},
    }


_BAZAAR = "/api/v1/bazaar"
_ZONE = {
    "totals": [_group(900, 9 * 1024**3, "hit"), _group(100, 1024**3, "expired")],
    "rows": [
        _group(700, 7 * 1024**3, "hit", _BAZAAR, "MarketGuard/1.5.1"),
        _group(100, 1024**3, "expired", _BAZAAR, "MarketGuard/1.5.1"),
        _group(200, 2 * 1024**3, "hit", "/<b>", ""),
    ],
}


@pytest.fixture()
def cloudflare_settings(settings: TrainingHubSettings) -> TrainingHubSettings:
    return replace(
        settings,
        cloudflare_api_token="test-token",
        cloudflare_zone_id="test-zone",
        public_base_url="https://hub.example.test",
    )


def _answer(monkeypatch, response: httpx.Response) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    async def _ask(self, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(response.status_code, content=response.content)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _ask)
    return requests


def _ok() -> httpx.Response:
    return httpx.Response(200, json={"data": {"viewer": {"zones": [_ZONE]}}, "errors": None})


def test_the_numbers_are_added_up_per_address_and_agent(monkeypatch, cloudflare_settings) -> None:
    requests = _answer(monkeypatch, _ok())
    metrics = CloudflareMetrics(cloudflare_settings)

    async def _twice() -> list[dict[str, Any] | None]:
        return [await metrics.snapshot(), await metrics.snapshot()]

    first, second = asyncio.run(_twice())

    assert first == second
    assert first["total"] == {
        "requests": 1000, "cached": 900, "bytes": 10 * 1024**3, "cached_bytes": 9 * 1024**3
    }
    assert [(row["path"], row["agent"], row["requests"], row["cached"]) for row in first["rows"]] == [
        (_BAZAAR, "MarketGuard/1.5.1", 800, 700),
        ("/<b>", "Unknown", 200, 200),
    ]
    assert len(requests) == 1
    assert requests[0].headers["Authorization"] == "Bearer test-token"
    variables = json.loads(requests[0].content)["variables"]
    assert (variables["zone"], variables["filter"]["clientRequestHTTPHost"]) == ("test-zone", "hub.example.test")


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403),
        httpx.Response(200, content=b"<html>"),
        httpx.Response(200, json={"data": None, "errors": [{"message": "not authorized"}]}),
        httpx.Response(200, json={"data": {"viewer": {"zones": []}}}),
    ],
)
def test_a_useless_answer_does_not_break_the_page(monkeypatch, cloudflare_settings, response) -> None:
    _answer(monkeypatch, response)
    assert asyncio.run(CloudflareMetrics(cloudflare_settings).snapshot()) is None


def test_the_page_shows_what_cloudflare_answered(monkeypatch, cloudflare_settings) -> None:
    client = _signed_in(cloudflare_settings, username="boss", is_admin=True)
    _answer(monkeypatch, _ok())
    page = client.get("/admin/analytics/metrics").text

    assert re.search(r'id="cloudflare-cached">900<', page)
    assert re.search(r'id="cloudflare-hit-rate" data-unit="%">90.00%<', page)
    assert re.search(r'id="cloudflare-traffic">10 GB<', page)
    assert "MarketGuard/1.5.1" in _text(page)
    assert "&lt;b&gt;" in page
    assert "test-token" not in page


def test_the_page_leaves_cloudflare_out_without_a_token(settings: TrainingHubSettings) -> None:
    page = _signed_in(settings, username="boss", is_admin=True).get("/admin/analytics/metrics").text
    assert "cloudflare-title" not in page
