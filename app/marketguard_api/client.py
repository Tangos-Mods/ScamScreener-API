from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from .config import MarketGuardSettings
from .exceptions import (
    HypixelAuthenticationError,
    HypixelRateLimitError,
    HypixelSnapshotDriftError,
    HypixelUpstreamError,
    MarketGuardError,
    MojangUpstreamError,
    bounded_retry_after,
)
from .models import AuctionPage, AuctionSnapshot, AuctionSnapshotSummary, BazaarProductSnapshot
from .storage import is_storable_key

logger = logging.getLogger(__name__)

_MAX_BIGINT = 2**63 - 1  # upper bound of the MariaDB columns these numbers end up in
# Share of the announced auctions that may be missing before a snapshot counts as incomplete.
_MAX_MISSING_AUCTIONS_RATIO = 0.01
# The HTTP timeout starts anew with every received byte. This one limits a whole answer.
_TOTAL_TIMEOUT_FACTOR = 3
# Attempts that one snapshot may spend on pages that failed once.
_MAX_PAGE_RETRIES = 3
_PAGE_RETRY_PAUSE_SECONDS = 1.0
# Pause of all player lookups after Hypixel answered HTTP 429, unless it asks for a longer one.
_RATE_LIMIT_PAUSE_SECONDS = 10.0
# What the Lowest BIN index reads from an auction.
_AUCTION_FIELDS = ("auctioneer", "bin", "item_bytes", "item_name", "starting_bid")


class _HypixelKeyRateLimiter:
    """Enforce Hypixel's API-key quota with a rolling, process-wide window."""

    def __init__(
        self,
        *,
        max_requests: int = 300,
        window_seconds: int = 300,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_requests = max(1, int(max_requests))
        self._window_seconds = max(1, int(window_seconds))
        self._clock = clock
        self._lock = asyncio.Lock()
        self._requests: deque[float] = deque()
        self._paused_until = -math.inf

    def pause(self, seconds: float) -> None:
        self._paused_until = self._clock() + seconds

    async def acquire(self, count: int = 1) -> None:
        now = self._clock()
        async with self._lock:
            cutoff = now - self._window_seconds
            while self._requests and self._requests[0] <= cutoff:
                self._requests.popleft()

            wait = self._paused_until - now
            missing = len(self._requests) + count - self._max_requests
            if missing > 0:
                wait = max(wait, self._requests[missing - 1] + self._window_seconds - now)
            if wait > 0:
                raise HypixelRateLimitError(
                    "Configured Hypixel API key request limit reached.",
                    retry_after_seconds=math.ceil(wait),
                )

            # Count attempts, including requests that later time out, because they may still
            # have reached Hypixel and consumed the key's quota.
            self._requests.extend([now] * count)


_HYPIXEL_KEY_RATE_LIMITER = _HypixelKeyRateLimiter()


class AuctionPageConsumer(Protocol):
    """Folds auction pages as they arrive so no caller holds the whole house.

    ``reset`` is called before every snapshot attempt, because a drift retry
    has to discard whatever the previous attempt already folded in.
    """

    def reset(self) -> None: ...

    async def add_page(self, auctions: list[dict[str, Any]]) -> None: ...


class _CollectingConsumer:
    """Consumer that keeps every auction, for callers that really want them all."""

    def __init__(self) -> None:
        self.auctions: list[dict[str, Any]] = []

    def reset(self) -> None:
        self.auctions = []

    async def add_page(self, auctions: list[dict[str, Any]]) -> None:
        self.auctions.extend(auctions)


@dataclass(frozen=True, slots=True)
class _Answer:
    status_code: int
    retry_after_seconds: int | None
    body: bytes

    @property
    def is_error(self) -> bool:
        return self.status_code >= 400

    def json_object(self) -> dict[str, Any] | None:
        """The JSON object in the body, or None if there is anything else in it."""
        try:
            payload = json.loads(self.body)
        except (RecursionError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None


class _JsonApiClient:
    """One pooled HTTP client for an upstream JSON API."""

    _upstream_error: type[MarketGuardError] = HypixelUpstreamError

    def __init__(
        self,
        settings: MarketGuardSettings,
        client: httpx.AsyncClient | None = None,
        close_client: bool | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._close_client = (client is None) if close_client is None else close_client

    @property
    def _base_url(self) -> str:
        return self._settings.hypixel_api_base_url

    @property
    def _max_connections(self) -> int:
        return 4

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                follow_redirects=False,
                headers={
                    "Accept": "application/json",
                    "User-Agent": self._settings.http_user_agent,
                },
                timeout=httpx.Timeout(self._settings.request_timeout_seconds),
                limits=httpx.Limits(
                    max_connections=self._max_connections,
                    max_keepalive_connections=self._max_connections,
                ),
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._close_client:
            await self._client.aclose()
            self._client = None

    async def _get(
        self,
        path: str,
        *,
        resource: str,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> _Answer:
        try:
            async with (
                asyncio.timeout(self._settings.request_timeout_seconds * _TOTAL_TIMEOUT_FACTOR),
                self._get_client().stream("GET", path, params=params, headers=headers) as response,
            ):
                # Collected here because an httpx response is part of a reference cycle: its
                # own copy of the body would stay in memory until the garbage collector runs.
                body = b"".join([chunk async for chunk in response.aiter_bytes()])
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise self._upstream_error(f"Timed out while fetching {resource}.") from exc
        except httpx.HTTPError as exc:
            raise self._upstream_error(f"Failed to fetch {resource}.") from exc
        return _Answer(
            status_code=response.status_code,
            retry_after_seconds=_parse_retry_after(response.headers.get("Retry-After")),
            body=body,
        )


def _parse_retry_after(value: str | None) -> int | None:
    # isascii(): int() refuses some characters that isdigit() accepts, such as a superscript two.
    normalized = str(value or "").strip()
    return int(normalized) if normalized.isascii() and normalized.isdigit() else None


class HypixelAuctionClient(_JsonApiClient):
    @property
    def _max_connections(self) -> int:
        return max(4, self._settings.max_parallel_pages + 2)

    async def stream_snapshot(self, consumer: AuctionPageConsumer) -> AuctionSnapshotSummary:
        """Fetch one consistent snapshot, handing each page to ``consumer``.

        Pages are still fetched concurrently; they are just consumed as they
        land instead of being collected first. Holding all ~100k auctions at
        once cost roughly 700 MiB and got the process OOM-killed on a 2 GiB
        host, so nothing here may keep a page alive past ``add_page``.
        """
        last_error: Exception | None = None
        for attempt in range(1, self._settings.snapshot_retries + 1):
            # A retry must not inherit the pages the failed attempt folded in.
            consumer.reset()
            try:
                return await self._stream_consistent_snapshot(consumer)
            except HypixelSnapshotDriftError as exc:
                last_error = exc
                if attempt >= self._settings.snapshot_retries:
                    break
                logger.warning(
                    "Hypixel auction snapshot changed during pagination on attempt %s/%s; retrying.",
                    attempt,
                    self._settings.snapshot_retries,
                )
        raise HypixelUpstreamError("Unable to obtain a consistent Hypixel auction snapshot.") from last_error

    async def fetch_snapshot(self) -> AuctionSnapshot:
        """Fetch a snapshot and keep every auction. Prefer ``stream_snapshot``."""
        consumer = _CollectingConsumer()
        summary = await self.stream_snapshot(consumer)
        return AuctionSnapshot(
            total_pages=summary.total_pages,
            last_updated=summary.last_updated,
            auctions=consumer.auctions,
        )

    async def _stream_consistent_snapshot(self, consumer: AuctionPageConsumer) -> AuctionSnapshotSummary:
        first_page = await self._fetch_page(0)
        total_pages = first_page.total_pages
        last_updated = first_page.last_updated
        announced_auctions = first_page.announced_auctions or 0
        total_auctions = len(first_page.auctions)
        await consumer.add_page(first_page.auctions)
        # Drop the first page before fetching the rest; the counts above are
        # all that is still needed from it.
        del first_page

        if total_pages > 1:
            # A fixed pool of workers, each holding at most one page: a worker
            # only fetches its next page once it has handed the current one
            # over. Scheduling every page up front instead would bound the
            # concurrent *requests* but not the pages already fetched - those
            # pile up while the consumer is busy decoding, which is exactly the
            # accumulation this streaming path exists to avoid.
            page_numbers = iter(range(1, total_pages))
            # Consumption is serialised: the consumer folds into one shared
            # index, and two folds at once would corrupt it.
            consume_lock = asyncio.Lock()
            retries_left = _MAX_PAGE_RETRIES
            aborted = False

            async def _fetch_with_retry(page_number: int) -> AuctionPage:
                # One hiccup among ~50 pages should not cost the whole snapshot. The
                # small shared budget keeps a real outage from taking any longer.
                nonlocal retries_left
                try:
                    return await self._fetch_page(page_number)
                except (HypixelRateLimitError, HypixelSnapshotDriftError):
                    raise
                except HypixelUpstreamError as exc:
                    if aborted or retries_left <= 0:
                        raise
                    retries_left -= 1
                    logger.warning("Asking again for Hypixel auction page %s: %s", page_number, exc)
                    await asyncio.sleep(_PAGE_RETRY_PAUSE_SECONDS)
                    if aborted:
                        raise
                return await self._fetch_page(page_number)

            async def _worker() -> None:
                nonlocal total_auctions
                # Advancing a plain iterator is safe here: asyncio runs these
                # workers on one thread and never preempts between the next()
                # and the await that follows it.
                for page_number in page_numbers:
                    if aborted:
                        return
                    page = await _fetch_with_retry(page_number)
                    if page.last_updated != last_updated:
                        raise HypixelSnapshotDriftError(
                            f"Hypixel snapshot drift detected between page 0 and page {page_number}."
                        )
                    async with consume_lock:
                        total_auctions += len(page.auctions)
                        await consumer.add_page(page.auctions)
                    # Drop it before fetching the next one.
                    del page

            worker_count = min(self._settings.max_parallel_pages, total_pages - 1)
            workers = [asyncio.ensure_future(_worker()) for _ in range(worker_count)]
            try:
                await asyncio.gather(*workers)
            finally:
                # On drift (or any failure) nobody wants the remaining pages. The
                # requests that are already running still get to finish: httpx can
                # lose the pool slot of a cancelled one for good. Only a cancel from
                # outside, like a shutdown, reaches them, passed on by gather().
                aborted = True
                await asyncio.gather(*workers, return_exceptions=True)

        if total_auctions < announced_auctions * (1 - _MAX_MISSING_AUCTIONS_RATIO):
            # An incomplete house looks valid but misses the cheapest listing of some items.
            raise HypixelSnapshotDriftError(
                f"Hypixel announced {announced_auctions} auctions but delivered {total_auctions}."
            )

        return AuctionSnapshotSummary(
            total_pages=total_pages,
            last_updated=last_updated,
            total_auctions=total_auctions,
        )

    async def _fetch_page(self, page_number: int) -> AuctionPage:
        answer = await self._get("/skyblock/auctions", params={"page": page_number}, resource="Hypixel auctions")
        if answer.status_code == 429:
            raise HypixelRateLimitError(
                "Hypixel API rate limited the request.", retry_after_seconds=answer.retry_after_seconds
            )
        if answer.status_code == 404 and page_number > 0:
            raise HypixelSnapshotDriftError(f"Hypixel auction page {page_number} no longer exists.")
        if answer.is_error:
            raise HypixelUpstreamError(
                f"Hypixel API returned HTTP {answer.status_code} for auctions page {page_number}."
            )
        payload = answer.json_object()
        if payload is None:
            raise HypixelUpstreamError("Hypixel API returned invalid JSON.")
        return self._parse_page_payload(payload, page_number)

    def _parse_page_payload(self, payload: dict[str, Any], page_number: int) -> AuctionPage:
        if payload.get("success") is not True:
            cause = str(payload.get("cause", "unknown upstream error")).strip() or "unknown upstream error"
            raise HypixelUpstreamError(f"Hypixel API reported an unsuccessful response: {cause}.")

        auctions_raw = payload.get("auctions")
        if not isinstance(auctions_raw, list):
            raise HypixelUpstreamError("Hypixel API returned an invalid auctions payload.")

        try:
            total_pages = max(1, int(payload.get("totalPages", 1)))
        except (OverflowError, TypeError, ValueError) as exc:
            raise HypixelUpstreamError("Hypixel API returned invalid pagination metadata.") from exc

        # Up to max_parallel_pages pages wait for the consumer at a time. Most of
        # their size is lore and bid history that nobody reads, so let go of it here.
        auctions = [
            {field: auction[field] for field in _AUCTION_FIELDS if field in auction}
            for auction in auctions_raw
            if isinstance(auction, dict)
        ]

        return AuctionPage(
            page_number=page_number,
            total_pages=total_pages,
            last_updated=_parse_last_updated(payload),
            auctions=auctions,
            announced_auctions=_parse_non_negative_int(payload.get("totalAuctions")),
        )


class HypixelBazaarClient(_JsonApiClient):
    async def fetch_snapshot(self) -> BazaarProductSnapshot:
        answer = await self._get("/skyblock/bazaar", resource="Hypixel bazaar data")
        if answer.status_code == 429:
            raise HypixelRateLimitError(
                "Hypixel API rate limited the request.", retry_after_seconds=answer.retry_after_seconds
            )
        if answer.is_error:
            raise HypixelUpstreamError(f"Hypixel API returned HTTP {answer.status_code} for bazaar data.")
        payload = answer.json_object()
        if payload is None:
            raise HypixelUpstreamError("Hypixel API returned invalid JSON.")
        return self._parse_payload(payload)

    def _parse_payload(self, payload: dict[str, Any]) -> BazaarProductSnapshot:
        if payload.get("success") is not True:
            cause = str(payload.get("cause", "unknown upstream error")).strip() or "unknown upstream error"
            raise HypixelUpstreamError(f"Hypixel API reported an unsuccessful response: {cause}.")

        products_raw = payload.get("products")
        if not isinstance(products_raw, dict):
            raise HypixelUpstreamError("Hypixel API returned an invalid bazaar payload.")

        products: dict[str, dict[str, Any]] = {}
        for product_id, product_payload in products_raw.items():
            if not is_storable_key(product_id):
                continue
            if not isinstance(product_payload, dict):
                continue
            quick_status = product_payload.get("quick_status")
            if not isinstance(quick_status, dict):
                continue

            buy_price = _parse_finite_number(quick_status.get("buyPrice"))
            sell_price = _parse_finite_number(quick_status.get("sellPrice"))
            buy_volume = _parse_non_negative_int(quick_status.get("buyVolume"))
            sell_volume = _parse_non_negative_int(quick_status.get("sellVolume"))
            buy_moving_week = _parse_non_negative_int(quick_status.get("buyMovingWeek"))
            sell_moving_week = _parse_non_negative_int(quick_status.get("sellMovingWeek"))
            if None in {buy_price, sell_price, buy_volume, sell_volume, buy_moving_week, sell_moving_week}:
                continue

            products[product_id] = {
                "buyPrice": buy_price,
                "sellPrice": sell_price,
                "buyVolume": buy_volume,
                "sellVolume": sell_volume,
                "buyMovingWeek": buy_moving_week,
                "sellMovingWeek": sell_moving_week,
            }

        return BazaarProductSnapshot(last_updated=_parse_last_updated(payload), products=products)


class HypixelPlayerClient(_JsonApiClient):
    @property
    def _max_connections(self) -> int:
        return 8

    async def fetch_player(self, player_uuid: str) -> dict[str, Any] | None:
        payload = await self._fetch_authenticated("/player", params={"uuid": player_uuid})
        player = payload.get("player")
        if player is None:
            return None
        if not isinstance(player, dict):
            raise HypixelUpstreamError("Hypixel API returned an invalid player payload.")
        return player

    async def fetch_profiles(self, player_uuid: str) -> list[dict[str, Any]]:
        payload = await self._fetch_authenticated("/skyblock/profiles", params={"uuid": player_uuid})
        profiles = payload.get("profiles")
        if profiles is None:
            return []
        if not isinstance(profiles, list):
            raise HypixelUpstreamError("Hypixel API returned an invalid SkyBlock profiles payload.")
        return [profile for profile in profiles if isinstance(profile, dict)]

    async def fetch_profile(self, profile_id: str) -> dict[str, Any] | None:
        payload = await self._fetch_authenticated("/skyblock/profile", params={"profile": profile_id})
        profile = payload.get("profile")
        if profile is None:
            return None
        if not isinstance(profile, dict):
            raise HypixelUpstreamError("Hypixel API returned an invalid SkyBlock profile payload.")
        return profile

    async def fetch_museum(self, profile_id: str) -> dict[str, Any]:
        return await self._fetch_authenticated("/skyblock/museum", params={"profile": profile_id})

    async def fetch_skyblock_skills(self) -> dict[str, dict[str, Any]]:
        payload = self._parse_success_payload(
            await self._get("/resources/skyblock/skills", resource="SkyBlock skill definitions"),
            resource="SkyBlock skill definitions",
        )
        skills = payload.get("skills")
        if not isinstance(skills, dict):
            raise HypixelUpstreamError("Hypixel API returned invalid SkyBlock skill definitions.")
        return {str(key): value for key, value in skills.items() if isinstance(key, str) and isinstance(value, dict)}

    async def reserve_requests(self, count: int) -> None:
        """Count all requests of a lookup against the key before the first one is sent.

        A lookup that only gets some of them spends the key without an answer. Clients
        that try again would then keep a busy key used up.
        """
        await _HYPIXEL_KEY_RATE_LIMITER.acquire(count)

    async def _fetch_authenticated(self, path: str, *, params: dict[str, str]) -> dict[str, Any]:
        """Send a request that reserve_requests() has already counted."""
        api_key = self._settings.hypixel_api_key.strip()
        if not api_key:
            raise HypixelUpstreamError("Hypixel player API is not configured.")

        answer = await self._get(path, params=params, headers={"API-Key": api_key}, resource="Hypixel player data")
        if answer.status_code == 429:
            # Happens although the limit is kept here, for example after a restart. Clients that try
            # again would use up the limit with refused requests and then wait even longer.
            pause = max(_RATE_LIMIT_PAUSE_SECONDS, bounded_retry_after(answer.retry_after_seconds))
            _HYPIXEL_KEY_RATE_LIMITER.pause(pause)
        return self._parse_success_payload(answer, resource="player data")

    @staticmethod
    def _parse_success_payload(answer: _Answer, *, resource: str) -> dict[str, Any]:
        if answer.status_code == 429:
            raise HypixelRateLimitError(
                "Hypixel API rate limited player data.", retry_after_seconds=answer.retry_after_seconds
            )
        if answer.status_code in {401, 403}:
            raise HypixelAuthenticationError("Hypixel API rejected the configured API key.")
        if answer.is_error:
            raise HypixelUpstreamError(f"Hypixel API returned HTTP {answer.status_code} for {resource}.")
        payload = answer.json_object()
        if payload is None:
            raise HypixelUpstreamError(f"Hypixel API returned an invalid {resource} payload.")
        if payload.get("success") is not True:
            cause = str(payload.get("cause", "")).strip().lower()
            if "api key" in cause or "apikey" in cause:
                raise HypixelAuthenticationError("Hypixel API rejected the configured API key.")
            raise HypixelUpstreamError(f"Hypixel API reported an unsuccessful {resource} response.")
        return payload


class MojangNameClient(_JsonApiClient):
    _upstream_error = MojangUpstreamError

    @property
    def _base_url(self) -> str:
        return "https://api.mojang.com"

    async def resolve_name(self, player_name: str) -> tuple[str, str] | None:
        answer = await self._get(f"/users/profiles/minecraft/{player_name}", resource="the Minecraft player name")
        if answer.status_code in {204, 404}:
            return None
        if answer.status_code == 429:
            raise MojangUpstreamError("Minecraft name resolution is temporarily rate limited.")
        if answer.is_error:
            raise MojangUpstreamError("Minecraft name resolution is temporarily unavailable.")
        payload = answer.json_object()
        if payload is None:
            raise MojangUpstreamError("Minecraft name resolution returned an invalid payload.")

        player_uuid = _normalize_uuid(payload.get("id"))
        resolved_name = str(payload.get("name") or "").strip()
        if player_uuid is None or not resolved_name:
            raise MojangUpstreamError("Minecraft name resolution returned incomplete data.")
        return player_uuid, resolved_name


def _parse_last_updated(payload: dict[str, Any]) -> int:
    last_updated = _parse_non_negative_int(payload.get("lastUpdated"))
    if not last_updated:
        raise HypixelUpstreamError("Hypixel API returned an invalid snapshot timestamp.")
    return last_updated


def _parse_finite_number(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_non_negative_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (OverflowError, TypeError, ValueError):
        return None
    if not 0 <= parsed <= _MAX_BIGINT:
        return None
    return parsed


def _normalize_uuid(value: object) -> str | None:
    normalized = str(value or "").strip().lower().replace("-", "")
    if len(normalized) != 32 or not all(character in "0123456789abcdef" for character in normalized):
        return None
    return normalized
