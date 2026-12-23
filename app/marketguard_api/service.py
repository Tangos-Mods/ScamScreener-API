from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Any, Generic, TypeVar

from .client import HypixelAuctionClient, HypixelBazaarClient
from .config import MarketGuardSettings
from .exceptions import (
    HypixelRateLimitError,
    HypixelUpstreamError,
    MarketGuardStorageError,
    bounded_retry_after,
)
from .item_cache import CachedItemResolver
from .item_keys import AuctionItem, resolve_auction_item, resolve_item
from .models import (
    BazaarProductSnapshot,
    BazaarSnapshot,
    LowestBinSnapshot,
    LowestBinV2Entry,
    LowestBinV2Snapshot,
)
from .single_flight import SingleFlight
from .storage import (
    MarketGuardStorage,
    StoredLowestBinSnapshot,
    is_storable_key,
    snapshot_day_from_last_updated,
)

logger = logging.getLogger(__name__)

SnapshotT = TypeVar("SnapshotT", LowestBinV2Snapshot, BazaarSnapshot)

_COMPACT_UUID = re.compile(r"[0-9a-f]{32}")

# Keys of the calls that concurrent requests share.
_READ = "read"
_REFRESH = "refresh"
# How long a failed refresh answers for the requests that come after it.
_FAILURE_PAUSE_SECONDS = 5.0
# How often MariaDB is asked for a newer snapshot while the one in memory is no longer fresh.
_STORAGE_CHECK_INTERVAL_SECONDS = 5.0
# Room for the interval jitter and the refresh itself before scheduled data counts as stale.
_REFRESH_LEEWAY = 1.5


@dataclass(frozen=True, slots=True)
class LowestBinIndexMetadata:
    """Details of the listing that set each price, by item key."""

    auctioneer_uuids: dict[str, str]
    item_names: dict[str, str]
    # stack size of the listing that set the (per-unit) Lowest BIN, e.g. 64 for "64x Shiny Orb for 300k"
    stack_counts: dict[str, int]


@dataclass(frozen=True, slots=True)
class LowestBinIndex:
    lowest_bins: dict[str, float]
    metadata: LowestBinIndexMetadata
    total_bin_auctions: int


class LowestBinIndexBuilder:
    """Accumulates the Lowest BIN index one auction page at a time.

    The index itself is tiny - a few hundred kilobytes of item key to price.
    What used to be expensive was the input: collecting all ~100k auction
    payloads before indexing them pushed the process past 700 MiB and got it
    OOM-killed on a 2 GiB host. Folding page by page keeps only the pages
    currently in flight.
    """

    __slots__ = (
        "lowest_bins",
        "auctioneer_uuids",
        "item_names",
        "stack_counts",
        "total_bin_auctions",
        "skipped_bin_auctions",
        "resolve_item",
    )

    def __init__(self, resolver: Callable[[str, str], AuctionItem | None] = resolve_item) -> None:
        self.resolve_item = resolver
        self.lowest_bins: dict[str, float] = {}
        self.auctioneer_uuids: dict[str, str] = {}
        self.item_names: dict[str, str] = {}
        self.stack_counts: dict[str, int] = {}
        self.total_bin_auctions = 0
        self.skipped_bin_auctions = 0

    def add_page(self, auctions: list[dict[str, Any]]) -> None:
        fold_auctions_into_index(auctions, self)

    def build(self) -> LowestBinIndex:
        if self.skipped_bin_auctions * 100 > self.total_bin_auctions:
            # A handful is normal. More than that usually means Hypixel changed the item format.
            logger.warning(
                "Skipped %s auctions without a usable item; %s BIN listings were indexed.",
                self.skipped_bin_auctions,
                self.total_bin_auctions,
            )
        return LowestBinIndex(
            lowest_bins=dict(sorted(self.lowest_bins.items(), key=lambda item: item[0].lower())),
            metadata=LowestBinIndexMetadata(
                auctioneer_uuids=self.auctioneer_uuids,
                item_names=self.item_names,
                stack_counts=self.stack_counts,
            ),
            total_bin_auctions=self.total_bin_auctions,
        )


def fold_auctions_into_index(auctions: list[dict[str, Any]], accumulator: LowestBinIndexBuilder) -> None:
    """Decode one page of auctions and fold it into ``accumulator``.

    This is pure CPU work: a full Hypixel auction house is ~100k auctions, and
    each one costs a base64 decode, a gzip inflate and an NBT parse. Measured at
    5-10 seconds for a full house, so it must never run on the event loop -
    doing so stalls every other request, including the health and readiness
    probes. Callers run it through ``asyncio.to_thread``.
    """
    lowest_bins = accumulator.lowest_bins
    auctioneer_uuids = accumulator.auctioneer_uuids
    item_names = accumulator.item_names
    stack_counts = accumulator.stack_counts
    page_bin_auctions = 0
    reported_unexpected_error = False

    for auction in auctions:
        if auction.get("bin") is not True:
            continue

        try:
            resolved_item = resolve_auction_item(auction, accumulator.resolve_item)
        except Exception:
            # Last resort: a listing nobody foresaw must not cost the prices of all the others.
            if not reported_unexpected_error:
                logger.exception("Skipping an auction that could not be resolved.")
                reported_unexpected_error = True
            resolved_item = None
        auctioneer_uuid = _parse_auctioneer_uuid(auction.get("auctioneer"))
        if resolved_item is None or auctioneer_uuid is None:
            accumulator.skipped_bin_auctions += 1
            continue

        page_bin_auctions += 1
        for item_key in resolved_item.keys:
            if not is_storable_key(item_key):
                continue
            current_lowest = lowest_bins.get(item_key)
            if current_lowest is None or resolved_item.unit_price < current_lowest:
                lowest_bins[item_key] = resolved_item.unit_price
                auctioneer_uuids[item_key] = auctioneer_uuid
                item_names[item_key] = _parse_item_name(auction.get("item_name"), item_key)
                stack_counts[item_key] = resolved_item.count

    accumulator.total_bin_auctions += page_bin_auctions


def build_lowestbin_index(auctions: list[dict[str, Any]]) -> LowestBinIndex:
    """Index a complete auction list in one call.

    Kept for callers that already hold every auction; the refresh path streams
    instead, via :class:`LowestBinIndexBuilder`.
    """
    builder = LowestBinIndexBuilder()
    builder.add_page(auctions)
    return builder.build()


class _IndexingPageConsumer:
    """Feeds streamed auction pages into a :class:`LowestBinIndexBuilder`."""

    __slots__ = ("_builder", "_resolver")

    def __init__(self, resolver: CachedItemResolver) -> None:
        self._resolver = resolver
        self.reset()

    def reset(self) -> None:
        # A new builder instead of an emptied one: a page of the failed attempt
        # may still be decoding in its thread and must not end up in the new index.
        self._builder = LowestBinIndexBuilder(self._resolver.resolve)

    async def add_page(self, auctions: list[dict[str, Any]]) -> None:
        # Decoding ~100k NBT item payloads is seconds of CPU; keep it off the
        # event loop so health, readiness and every other route stay responsive.
        await asyncio.to_thread(self._builder.add_page, auctions)

    def build(self) -> LowestBinIndex:
        return self._builder.build()


class _SnapshotService(Generic[SnapshotT]):
    """Serving and refresh policy shared by the two market datasets."""

    # Dataset name as it appears in log messages.
    _dataset: str

    def __init__(
        self,
        settings: MarketGuardSettings,
        client: HypixelAuctionClient | HypixelBazaarClient,
        clock: Callable[[], float] | None,
        storage: MarketGuardStorage | None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._clock = clock or _utc_epoch_seconds
        self._storage = storage or MarketGuardStorage(settings.database_url, settings.history_retention_days)
        self._flights: SingleFlight[Any] = SingleFlight()
        # Served from memory: MariaDB is only needed right after a start and for the history.
        self._current: SnapshotT | None = None
        self._storage_checked_at = -math.inf
        # Set while the last refresh attempt is a failed one.
        self._failure: HypixelUpstreamError | MarketGuardStorageError | None = None
        self._failed_at = 0.0
        # Flipped on by the background refresher. While it owns the upstream
        # fetch, a request must never trigger one itself: a Hypixel refresh
        # costs tens of seconds, and paying it inside a request is what turned
        # a slow refresh into an outage for every other caller.
        self._inline_refresh_enabled = True

    # What the datasets do differently.

    def _read(self) -> SnapshotT | None:
        """Load the stored snapshot. Blocks, so it runs in a worker thread."""
        raise NotImplementedError

    async def _fetch_and_store(self) -> SnapshotT:
        """Get a new snapshot from Hypixel and persist it."""
        raise NotImplementedError

    @property
    def inline_refresh_enabled(self) -> bool:
        return self._inline_refresh_enabled

    def disable_inline_refresh(self) -> None:
        self._inline_refresh_enabled = False

    def enable_inline_refresh(self) -> None:
        self._inline_refresh_enabled = True

    async def aclose(self) -> None:
        await self._flights.aclose()
        await self._client.aclose()

    async def refresh(self) -> SnapshotT:
        """Fetch a new snapshot from Hypixel, joining a refresh that is already running.

        Entry point for the background refresher and, without one, for requests.
        """
        return await self._flights.run(_REFRESH, self._run_refresh)

    async def _load(self) -> SnapshotT:
        """Serve the current snapshot, waiting for Hypixel only when nothing else is left."""
        current = await self._current_snapshot()
        now = self._clock()
        if current is not None and self._is_fresh(current, now):
            return current

        servable = self._is_servable_while_stale(current, now)
        recent_failure = self._recent_failure(now)
        if servable and (
            not self._inline_refresh_enabled or self._flights.is_running(_REFRESH) or recent_failure is not None
        ):
            # Somebody is on it, or Hypixel just failed. The last good snapshot
            # beats making the caller wait for upstream.
            return replace(current, is_stale=True)
        if recent_failure is not None:
            raise recent_failure

        try:
            return await self.refresh()
        except (HypixelUpstreamError, MarketGuardStorageError):
            if not servable:
                raise
            logger.warning("Serving stale MarketGuard %s data after a failed refresh.", self._dataset)
            return replace(current, is_stale=True)

    async def refuses_requests(self) -> bool:
        """Whether requests get an error, because MariaDB cannot be read or a refresh failed and the data is too old."""
        try:
            current = await self._current_snapshot()
        except MarketGuardStorageError:
            return True
        if self._failure is None:
            # Old data alone is no error: the next request waits for Hypixel and gets new data.
            return False
        now = self._clock()
        return current is None or not (self._is_fresh(current, now) or self._is_servable_while_stale(current, now))

    async def _current_snapshot(self) -> SnapshotT | None:
        """The snapshot in memory, or a newer one from MariaDB once that one is no longer fresh."""
        if self._current is not None and self._is_fresh(self._current, self._clock()):
            return self._current
        if abs(self._clock() - self._storage_checked_at) >= _STORAGE_CHECK_INTERVAL_SECONDS:
            await self._flights.run(_READ, self._read_stored)
        return self._current

    async def _read_stored(self) -> None:
        # MariaDB is ahead of the memory right after a start, or when another process refreshes the same database.
        try:
            stored = await asyncio.to_thread(self._read)
        except MarketGuardStorageError:
            if self._current is None:
                raise
            logger.warning("Could not check MariaDB for a newer MarketGuard %s snapshot.", self._dataset)
            stored = None
        self._storage_checked_at = self._clock()
        if stored is not None and (self._current is None or stored.generated_at > self._current.generated_at):
            self._current = stored

    async def _run_refresh(self) -> SnapshotT:
        try:
            snapshot = await self._fetch_and_store()
        except HypixelUpstreamError as exc:
            self._remember_failure(exc)
            raise
        except MarketGuardStorageError as exc:
            logger.exception("Failed to persist a MarketGuard %s snapshot.", self._dataset)
            self._remember_failure(exc)
            raise
        except Exception as exc:
            # A defect in here must not turn into HTTP 500 while the last good snapshot can be served.
            logger.exception("Unexpected error during a MarketGuard %s refresh.", self._dataset)
            failure = HypixelUpstreamError(f"The MarketGuard {self._dataset} refresh failed unexpectedly.")
            self._remember_failure(failure)
            raise failure from exc
        self._current = snapshot
        self._failure = None
        return snapshot

    def _is_fresh(self, snapshot: SnapshotT, now: float) -> bool:
        limit = float(self._settings.cache_ttl_seconds)
        if not self._inline_refresh_enabled and self._failure is None:
            # The refresher only starts once the interval is over and then has to
            # wait for Hypixel. Up to that point nothing is wrong with the data.
            limit = max(limit, self._settings.effective_background_refresh_interval_seconds) * _REFRESH_LEEWAY
        # abs(): after the clock was set back, a snapshot from the future must not count as fresh until it caught up.
        return abs(_age_seconds(snapshot, now)) < limit

    def _is_servable_while_stale(self, snapshot: SnapshotT | None, now: float) -> bool:
        return snapshot is not None and _age_seconds(snapshot, now) < self._settings.stale_if_error_seconds

    def _remember_failure(self, failure: HypixelUpstreamError | MarketGuardStorageError) -> None:
        self._failure = failure
        self._failed_at = self._clock()

    def _recent_failure(self, now: float) -> HypixelUpstreamError | MarketGuardStorageError | None:
        """The last failure while it is too early for another attempt.

        Without this pause every waiting request would start the next attempt and
        wait for the same timeout again.
        """
        failure = self._failure
        if failure is None:
            return None
        requested_pause = failure.retry_after_seconds if isinstance(failure, HypixelRateLimitError) else None
        pause = max(_FAILURE_PAUSE_SECONDS, bounded_retry_after(requested_pause))
        remaining = self._failed_at + pause - now
        if not 0 < remaining <= pause:
            return None
        if requested_pause is not None:
            return HypixelRateLimitError(str(failure), retry_after_seconds=math.ceil(remaining))
        # The same object is raised again and again; each time would add to its traceback.
        return failure.with_traceback(None)


class LowestBinService(_SnapshotService[StoredLowestBinSnapshot]):
    _dataset = "Lowest BIN"

    def __init__(
        self,
        settings: MarketGuardSettings,
        client: HypixelAuctionClient | None = None,
        clock: Callable[[], float] | None = None,
        storage: MarketGuardStorage | None = None,
    ) -> None:
        super().__init__(settings, client or HypixelAuctionClient(settings), clock, storage)
        self._item_resolver = CachedItemResolver()

    async def get_lowest_bins_v2(self) -> LowestBinV2Snapshot:
        return await self._load()

    async def _fetch_and_store(self) -> LowestBinV2Snapshot:
        # Stream the auction house instead of collecting it: the payloads only
        # matter while they are being decoded, and holding all of them at once
        # is what made the host OOM-kill this process.
        consumer = _IndexingPageConsumer(self._item_resolver)
        summary = await self._client.stream_snapshot(consumer)
        index = consumer.build()
        if not index.lowest_bins:
            # Storing this would replace every known price with nothing and still report "ok".
            raise HypixelUpstreamError("Hypixel API returned an auction snapshot without usable BIN listings.")
        self._item_resolver.finish_refresh()

        stored = StoredLowestBinSnapshot(
            snapshot=LowestBinSnapshot(
                generated_at=_clock_datetime(self._clock()),
                snapshot_last_updated=summary.last_updated,
                total_pages=summary.total_pages,
                total_auctions=summary.total_auctions,
                total_bin_auctions=index.total_bin_auctions,
                items=index.lowest_bins,
                is_stale=False,
            ),
            auctioneer_uuids=index.metadata.auctioneer_uuids,
            item_names=index.metadata.item_names,
            stack_counts=index.metadata.stack_counts,
        )
        return await asyncio.to_thread(self._store, stored)

    def _store(self, stored: StoredLowestBinSnapshot) -> LowestBinV2Snapshot:
        self._storage.write_lowestbin_snapshot(
            stored.snapshot,
            auctioneer_uuids=stored.auctioneer_uuids,
            item_names=stored.item_names,
            stack_counts=stored.stack_counts,
        )
        return self._with_averages(stored)

    def _read(self) -> LowestBinV2Snapshot | None:
        stored = self._storage.read_lowestbin_snapshot()
        return None if stored is None else self._with_averages(stored)

    def _with_averages(self, stored: StoredLowestBinSnapshot) -> LowestBinV2Snapshot:
        snapshot = stored.snapshot
        averages = self._storage.get_averages(
            list(snapshot.items),
            anchor_day=snapshot_day_from_last_updated(snapshot.snapshot_last_updated),
        )
        items: dict[str, LowestBinV2Entry] = {}

        for item_key, price in snapshot.items.items():
            auctioneer_uuid = stored.auctioneer_uuids.get(item_key)
            if not auctioneer_uuid:
                logger.warning("Missing auctioneer UUID for Lowest BIN key %s at price %s.", item_key, price)
                continue
            average_window = averages.get(item_key)
            items[item_key] = LowestBinV2Entry(
                price=price,
                auctioneer_uuid=auctioneer_uuid,
                item_name=stored.item_names.get(item_key) or item_key,
                stack_count=stored.stack_counts.get(item_key, 1),
                avg_7d=None if average_window is None else average_window.avg_7d,
                avg_30d=None if average_window is None else average_window.avg_30d,
            )

        return LowestBinV2Snapshot(
            generated_at=snapshot.generated_at,
            snapshot_last_updated=snapshot.snapshot_last_updated,
            total_pages=snapshot.total_pages,
            total_auctions=snapshot.total_auctions,
            total_bin_auctions=snapshot.total_bin_auctions,
            items=items,
        )


class BazaarService(_SnapshotService[BazaarSnapshot]):
    _dataset = "bazaar"

    def __init__(
        self,
        settings: MarketGuardSettings,
        client: HypixelBazaarClient | None = None,
        clock: Callable[[], float] | None = None,
        storage: MarketGuardStorage | None = None,
    ) -> None:
        super().__init__(settings, client or HypixelBazaarClient(settings), clock, storage)

    async def get_bazaar(self) -> BazaarSnapshot:
        return await self._load()

    def _read(self) -> BazaarSnapshot | None:
        return self._storage.read_bazaar_snapshot()

    async def _fetch_and_store(self) -> BazaarSnapshot:
        return await asyncio.to_thread(self._store, await self._client.fetch_snapshot())

    def _store(self, bazaar_snapshot: BazaarProductSnapshot) -> BazaarSnapshot:
        if not bazaar_snapshot.products:
            raise HypixelUpstreamError("Hypixel API returned a bazaar snapshot without usable products.")
        products: dict[str, dict[str, float | int | str]] = {}

        for product_id, quick_status in bazaar_snapshot.products.items():
            buy_price = float(quick_status["buyPrice"])
            sell_price = float(quick_status["sellPrice"])
            buy_volume = int(quick_status["buyVolume"])
            sell_volume = int(quick_status["sellVolume"])
            buy_moving_week = int(quick_status["buyMovingWeek"])
            sell_moving_week = int(quick_status["sellMovingWeek"])
            spread = _decimal_difference(buy_price, sell_price)
            spread_percentage = _spread_percentage(spread, sell_price)

            products[product_id] = {
                "item_name": _bazaar_item_name(product_id),
                "buy": buy_price,
                "sell": sell_price,
                "spread": spread,
                "spreadPercentage": spread_percentage,
                "buyVolume": buy_volume,
                "sellVolume": sell_volume,
                "buyMovingWeek": buy_moving_week,
                "sellMovingWeek": sell_moving_week,
            }

        snapshot = BazaarSnapshot(
            generated_at=_clock_datetime(self._clock()),
            snapshot_last_updated=bazaar_snapshot.last_updated,
            products=dict(sorted(products.items(), key=lambda item: item[0].lower())),
            is_stale=False,
        )
        self._storage.write_bazaar_snapshot(snapshot)
        return snapshot


def _decimal_difference(left: float, right: float) -> float:
    try:
        difference = Decimal(str(left)) - Decimal(str(right))
    except (InvalidOperation, ValueError) as exc:
        raise HypixelUpstreamError("Hypixel API returned an invalid bazaar price.") from exc
    return float(difference)


def _spread_percentage(spread: float, sell_price: float) -> float:
    if sell_price <= 0:
        return 0.0

    try:
        percentage = (Decimal(str(spread)) / Decimal(str(sell_price))) * Decimal("100")
    except (InvalidOperation, ValueError) as exc:
        raise HypixelUpstreamError("Hypixel API returned an invalid bazaar price.") from exc
    return float(percentage)


def _parse_auctioneer_uuid(value: object) -> str | None:
    parsed = str(value or "").strip().lower()
    return parsed if _COMPACT_UUID.fullmatch(parsed) else None


def _parse_item_name(value: object, fallback: str) -> str:
    # JSON may carry lone surrogates, which neither MariaDB nor the response encoder accepts.
    parsed = str(value or "").encode("utf-8", "replace").decode("utf-8").strip()
    return parsed or fallback


def _bazaar_item_name(product_id: object) -> str:
    normalized_product_id = str(product_id or "").strip()
    if not normalized_product_id:
        return ""
    words = [part for part in normalized_product_id.split("_") if part]
    if not words:
        return normalized_product_id
    return " ".join(words).title()


def _utc_epoch_seconds() -> float:
    return datetime.now(timezone.utc).timestamp()


def _clock_datetime(clock_value: float) -> datetime:
    return datetime.fromtimestamp(float(clock_value), tz=timezone.utc)


def _age_seconds(snapshot: LowestBinV2Snapshot | BazaarSnapshot, now: float) -> float:
    return now - snapshot.generated_at.timestamp()
