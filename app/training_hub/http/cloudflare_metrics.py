from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config.settings import TrainingHubSettings

logger = logging.getLogger(__name__)

_GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
_KEEP_SECONDS = 60
_ROW_LIMIT = 40
# Cloudflare answered these without waiting for the server.
_CACHE_STATUSES = {"hit", "stale", "updating", "revalidated"}
_QUERY = """
query ($zone: string!, $filter: ZoneHttpRequestsAdaptiveGroupsFilter_InputObject!) {
  viewer {
    zones(filter: {zoneTag: $zone}) {
      totals: httpRequestsAdaptiveGroups(limit: 50, filter: $filter) {
        count
        sum { edgeResponseBytes }
        dimensions { cacheStatus }
      }
      rows: httpRequestsAdaptiveGroups(limit: 300, filter: $filter, orderBy: [count_DESC]) {
        count
        sum { edgeResponseBytes }
        dimensions { clientRequestPath userAgent cacheStatus }
      }
    }
  }
}
"""


class CloudflareMetrics:
    """What reached Cloudflare in the last 24 hours, also the requests that never came to this server."""

    def __init__(self, settings: TrainingHubSettings) -> None:
        self._token = settings.cloudflare_api_token
        self._zone_id = settings.cloudflare_zone_id
        self._host = urlsplit(settings.public_base_url).hostname or ""
        self._latest: dict[str, Any] | None = None
        self._ask_again_at = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self._token and self._zone_id and self._host)

    async def snapshot(self) -> dict[str, Any] | None:
        """The numbers, at most a minute old, or None if Cloudflare does not answer."""
        if time.monotonic() >= self._ask_again_at:
            self._ask_again_at = time.monotonic() + _KEEP_SECONDS
            try:
                self._latest = _summary(await self._ask())
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                logger.warning("Could not read the Cloudflare numbers: %s", type(exc).__name__)
                self._latest = None
        return self._latest

    async def _ask(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        request_filter = {
            "datetime_geq": (now - timedelta(hours=24)).isoformat(),
            "datetime_lt": now.isoformat(),
            "clientRequestHTTPHost": self._host,
            "requestSource": "eyeball",
        }
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                _GRAPHQL_URL,
                headers={"Authorization": f"Bearer {self._token}"},
                json={"query": _QUERY, "variables": {"zone": self._zone_id, "filter": request_filter}},
            )
        response.raise_for_status()
        return response.json()["data"]["viewer"]["zones"][0]


def _summary(zone: dict[str, Any]) -> dict[str, Any]:
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for group in zone["rows"]:
        path, agent = group["dimensions"]["clientRequestPath"], group["dimensions"]["userAgent"] or "Unknown"
        _add(rows.setdefault((path, agent), {"path": path, "agent": agent, **_empty()}), group)
    total = _empty()
    for group in zone["totals"]:
        _add(total, group)
    return {"total": total, "rows": sorted(rows.values(), key=lambda row: -row["requests"])[:_ROW_LIMIT]}


def _empty() -> dict[str, int]:
    return {"requests": 0, "cached": 0, "bytes": 0, "cached_bytes": 0}


def _add(row: dict[str, Any], group: dict[str, Any]) -> None:
    requests, size = int(group["count"]), int(group["sum"]["edgeResponseBytes"])
    row["requests"] += requests
    row["bytes"] += size
    if group["dimensions"]["cacheStatus"] in _CACHE_STATUSES:
        row["cached"] += requests
        row["cached_bytes"] += size
