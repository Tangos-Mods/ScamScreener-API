from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx

from app.marketguard_api.single_flight import SingleFlight

logger = logging.getLogger(__name__)

_PROFILE_LOOKUP_BASE_URL = "https://api.minecraftservices.com"
_REQUEST_TIMEOUT_SECONDS = 5.0
# The request timeout starts anew with every received byte. This one limits a whole answer.
_LOOKUP_TIMEOUT_SECONDS = 15.0
_LOOKUP_CONCURRENCY = 4
# More lookups than this in the queue would not be answered in time anyway.
_MAX_PENDING_LOOKUPS = 500
_NAME_TTL_SECONDS = 6 * 60 * 60
_UNKNOWN_PLAYER_TTL_SECONDS = 30 * 60
_RETRY_SECONDS = 30
_MAX_PAUSE_SECONDS = 15 * 60
_MAX_CACHE_ENTRIES = 10_000


@dataclass(frozen=True, slots=True)
class ProfileLookup:
    """Names that were found, and players nothing can be said about right now.

    Players in neither of the two have no Minecraft profile.
    """

    names: dict[str, str]
    unavailable: list[str]


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    player_name: str | None
    expires_at: float
    is_failure: bool = False


class _LookupFailed(Exception):
    """Mojang could not be asked. This says nothing about the player."""


class MojangProfileResolver:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_cache_entries: int = _MAX_CACHE_ENTRIES,
    ) -> None:
        self._client = client
        self._close_client = client is None
        self._clock = clock
        self._max_cache_entries = max_cache_entries
        self._cache: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._lookups: SingleFlight[_CacheEntry] = SingleFlight()
        self._slots = asyncio.Semaphore(_LOOKUP_CONCURRENCY)
        self._paused_until = float("-inf")

    async def aclose(self) -> None:
        await self._lookups.aclose()
        if self._client is not None and self._close_client:
            await self._client.aclose()
            self._client = None

    async def resolve_many(self, uuids: Iterable[str]) -> ProfileLookup:
        player_uuids = list(dict.fromkeys(filter(None, map(_normalize_uuid, uuids))))
        entries = await asyncio.gather(*map(self._resolve, player_uuids))
        result = ProfileLookup(names={}, unavailable=[])
        for player_uuid, entry in zip(player_uuids, entries):
            if entry.player_name:
                result.names[player_uuid] = entry.player_name
            elif entry.is_failure:
                result.unavailable.append(player_uuid)
        return result

    async def _resolve(self, player_uuid: str) -> _CacheEntry:
        entry = self._cache.get(player_uuid)
        if entry is not None and entry.expires_at > self._clock():
            self._cache.move_to_end(player_uuid)
            return entry
        if not self._lookups.is_running(player_uuid) and len(self._lookups) >= _MAX_PENDING_LOOKUPS:
            return self._failure()
        return await self._lookups.run(player_uuid, lambda: self._look_up_and_remember(player_uuid))

    async def _look_up_and_remember(self, player_uuid: str) -> _CacheEntry:
        async with self._slots:
            if self._clock() < self._paused_until:
                return self._failure()
            try:
                player_name = await self._look_up(player_uuid)
            except _LookupFailed as exc:
                logger.warning("Could not resolve a player name: %s", exc)
                entry = self._failure()
            else:
                ttl = _NAME_TTL_SECONDS if player_name else _UNKNOWN_PLAYER_TTL_SECONDS
                entry = _CacheEntry(player_name=player_name, expires_at=self._clock() + ttl)
        self._cache[player_uuid] = entry
        self._cache.move_to_end(player_uuid)
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)
        return entry

    def _failure(self) -> _CacheEntry:
        return _CacheEntry(player_name=None, expires_at=self._clock() + _RETRY_SECONDS, is_failure=True)

    async def _look_up(self, player_uuid: str) -> str | None:
        """The current name, or None if Mojang knows no such player."""
        try:
            async with asyncio.timeout(_LOOKUP_TIMEOUT_SECONDS):
                response = await self._get_client().get(f"/minecraft/profile/lookup/{player_uuid}")
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise _LookupFailed("Minecraft Services did not answer in time.") from exc
        except httpx.HTTPError as exc:
            raise _LookupFailed(f"Minecraft Services could not be reached ({type(exc).__name__}).") from exc

        if response.status_code in {204, 404}:
            return None
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            pause = int(retry_after) if retry_after.isascii() and retry_after.isdigit() else _RETRY_SECONDS
            self._paused_until = self._clock() + min(pause, _MAX_PAUSE_SECONDS)
            raise _LookupFailed("Minecraft Services asked for fewer requests.")
        if response.status_code != 200:
            raise _LookupFailed(f"Minecraft Services answered with HTTP {response.status_code}.")

        try:
            payload = response.json()
        except (RecursionError, ValueError) as exc:
            raise _LookupFailed("Minecraft Services sent invalid JSON.") from exc
        player_name = payload.get("name") if isinstance(payload, dict) else None
        if not isinstance(player_name, str) or not player_name.strip():
            raise _LookupFailed("Minecraft Services sent an answer without a name.")
        return player_name.strip()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=_PROFILE_LOOKUP_BASE_URL,
                follow_redirects=False,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "ScamScreener-MarketGuardHub/1.0",
                },
                timeout=httpx.Timeout(_REQUEST_TIMEOUT_SECONDS),
                limits=httpx.Limits(
                    max_connections=_LOOKUP_CONCURRENCY,
                    max_keepalive_connections=_LOOKUP_CONCURRENCY,
                ),
            )
        return self._client


def _normalize_uuid(value: object) -> str | None:
    parsed = str(value or "").strip().lower().replace("-", "")
    if len(parsed) != 32 or not all(character in "0123456789abcdef" for character in parsed):
        return None
    return parsed
