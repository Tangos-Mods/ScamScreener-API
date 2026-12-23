from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from typing import Any, Generic, TypeVar

from .client import HypixelAuctionClient, HypixelBazaarClient
from .config import MarketGuardSettings
from .exceptions import HypixelUpstreamError, MarketGuardStorageError
from .item_keys import resolve_auction_item
from .models import BazaarSnapshot, LowestBinSnapshot, LowestBinV2Entry, LowestBinV2Snapshot
from .storage import (
    MarketGuardStorage,
    StoredLowestBinSnapshot,
    is_storable_key,
    snapshot_day_from_last_updated,
)

logger = logging.getLogger(__name__)

SnapshotT = TypeVar("SnapshotT", StoredLowestBinSnapshot, BazaarSnapshot)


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
    )

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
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
            resolved_item = resolve_auction_item(auction)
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

    __slots__ = ("_builder",)

    def __init__(self) -> None:
        self._builder = LowestBinIndexBuilder()

    def reset(self) -> None:
        self._builder.reset()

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
        self._lock = asyncio.Lock()
        # Flipped on by the background refresher. While it owns the upstream
        # fetch, a request must never trigger one itself: a Hypixel refresh
        # costs tens of seconds, and paying it inside a request is what turned
        # a slow refresh into an outage for every other caller.
        self._inline_refresh_enabled = True

    # What the datasets do differently. _read and _write block and run in a worker thread.

    def _read(self) -> SnapshotT | None:
        raise NotImplementedError

    def _write(self, snapshot: SnapshotT) -> None:
        raise NotImplementedError

    async def _fetch(self) -> SnapshotT:
        raise NotImplementedError

    @staticmethod
    def _as_stale(snapshot: SnapshotT) -> SnapshotT:
        raise NotImplementedError

    @property
    def inline_refresh_enabled(self) -> bool:
        return self._inline_refresh_enabled

    def disable_inline_refresh(self) -> None:
        self._inline_refresh_enabled = False

    def enable_inline_refresh(self) -> None:
        self._inline_refresh_enabled = True

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _refresh(self) -> SnapshotT:
        """Fetch a fresh snapshot from Hypixel and persist it.

        Entry point for the background refresher. Serialized against inline
        refreshes by the same lock so only one upstream fetch is ever in flight.
        """
        async with self._lock:
            return await self._fetch_and_persist()

    async def _load(self) -> SnapshotT:
        """Serve the current snapshot, refreshing inline only when unavoidable.

        The read path deliberately takes no lock: a stored snapshot is served
        straight from MariaDB even while a refresh is running, so a slow Hypixel
        fetch can never queue up client requests behind it.
        """
        now = self._clock()
        stored = await asyncio.to_thread(self._read)
        if stored is not None:
            if _is_snapshot_fresh(stored, now, self._settings.cache_ttl_seconds):
                return stored
            if not self._inline_refresh_enabled and _can_serve_snapshot_stale(
                stored,
                now,
                self._settings.stale_if_error_seconds,
            ):
                # The refresher is behind (Hypixel slow or down). Serving the
                # last good snapshot beats making the caller wait for upstream.
                return self._as_stale(stored)

        async with self._lock:
            # Another caller may have refreshed while we waited for the lock.
            recheck_now = self._clock()
            recheck = await asyncio.to_thread(self._read)
            if recheck is not None and _is_snapshot_fresh(recheck, recheck_now, self._settings.cache_ttl_seconds):
                return recheck

            fallback = recheck if recheck is not None else stored
            try:
                return await self._fetch_and_persist()
            except HypixelUpstreamError:
                if fallback is None or not _can_serve_snapshot_stale(
                    fallback,
                    recheck_now,
                    self._settings.stale_if_error_seconds,
                ):
                    raise
                logger.warning(
                    "Serving stale MarketGuard %s data from MariaDB after Hypixel refresh failure.",
                    self._dataset,
                )
                return self._as_stale(fallback)

    async def _fetch_and_persist(self) -> SnapshotT:
        snapshot = await self._fetch()
        try:
            await asyncio.to_thread(self._write, snapshot)
        except MarketGuardStorageError:
            logger.exception(
                "Failed to persist MarketGuard %s snapshot %s.",
                self._dataset,
                snapshot.snapshot_last_updated,
            )
            raise
        return snapshot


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

    async def refresh(self) -> LowestBinSnapshot:
        return (await self._refresh()).snapshot

    async def get_lowest_bins(self) -> LowestBinSnapshot:
        return (await self._load()).snapshot

    async def get_lowest_bins_v2(self) -> LowestBinV2Snapshot:
        stored = await self._load()
        snapshot = stored.snapshot
        averages = await asyncio.to_thread(
            self._storage.get_averages,
            list(snapshot.items.keys()),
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
            is_stale=snapshot.is_stale,
        )

    def _read(self) -> StoredLowestBinSnapshot | None:
        return self._storage.read_lowestbin_snapshot()

    def _write(self, snapshot: StoredLowestBinSnapshot) -> None:
        self._storage.write_lowestbin_snapshot(
            snapshot.snapshot,
            auctioneer_uuids=snapshot.auctioneer_uuids,
            item_names=snapshot.item_names,
            stack_counts=snapshot.stack_counts,
        )

    @staticmethod
    def _as_stale(snapshot: StoredLowestBinSnapshot) -> StoredLowestBinSnapshot:
        return replace(snapshot, snapshot=replace(snapshot.snapshot, is_stale=True))

    async def _fetch(self) -> StoredLowestBinSnapshot:
        # Stream the auction house instead of collecting it: the payloads only
        # matter while they are being decoded, and holding all of them at once
        # is what made the host OOM-kill this process.
        consumer = _IndexingPageConsumer()
        summary = await self._client.stream_snapshot(consumer)
        index = consumer.build()
        if not index.lowest_bins:
            # Storing this would replace every known price with nothing and still report "ok".
            raise HypixelUpstreamError("Hypixel API returned an auction snapshot without usable BIN listings.")

        return StoredLowestBinSnapshot(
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

    async def refresh(self) -> BazaarSnapshot:
        return await self._refresh()

    async def get_bazaar(self) -> BazaarSnapshot:
        return await self._load()

    def _read(self) -> BazaarSnapshot | None:
        return self._storage.read_bazaar_snapshot()

    def _write(self, snapshot: BazaarSnapshot) -> None:
        self._storage.write_bazaar_snapshot(snapshot)

    @staticmethod
    def _as_stale(snapshot: BazaarSnapshot) -> BazaarSnapshot:
        return replace(snapshot, is_stale=True)

    async def _fetch(self) -> BazaarSnapshot:
        bazaar_snapshot = await self._client.fetch_snapshot()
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

        return BazaarSnapshot(
            generated_at=_clock_datetime(self._clock()),
            snapshot_last_updated=bazaar_snapshot.last_updated,
            products=dict(sorted(products.items(), key=lambda item: item[0].lower())),
            is_stale=False,
        )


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
    if len(parsed) != 32 or not all(character in "0123456789abcdef" for character in parsed):
        return None
    return parsed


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


def _is_snapshot_fresh(
    snapshot: StoredLowestBinSnapshot | BazaarSnapshot,
    now_epoch_seconds: float,
    ttl_seconds: int,
) -> bool:
    return (now_epoch_seconds - snapshot.generated_at.timestamp()) < ttl_seconds


def _can_serve_snapshot_stale(
    snapshot: StoredLowestBinSnapshot | BazaarSnapshot,
    now_epoch_seconds: float,
    stale_if_error_seconds: int,
) -> bool:
    return (now_epoch_seconds - snapshot.generated_at.timestamp()) < stale_if_error_seconds
