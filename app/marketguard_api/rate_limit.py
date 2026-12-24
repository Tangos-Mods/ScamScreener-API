from __future__ import annotations

import ipaddress
import threading
import time
from collections.abc import Collection

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool


class InMemoryRateLimiter:
    """Counts the requests per key in fixed time windows, for this process only."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Window length in seconds -> start of the current window, requests per key.
        self._windows: dict[int, tuple[int, dict[str, int]]] = {}

    def allow(self, key: str, max_requests: int, window_seconds: int, *, cost: int = 1) -> tuple[bool, int]:
        now = int(time.time())
        window_seconds = max(1, int(window_seconds))
        window_start = now - (now % window_seconds)

        with self._lock:
            current_start, counts = self._windows.get(window_seconds, (None, {}))
            if current_start != window_start:
                counts = {}
                self._windows[window_seconds] = (window_start, counts)
            count = counts.get(key, 0)
            if count + cost > int(max_requests):
                return False, window_start + window_seconds - now
            counts[key] = count + cost
            return True, 0


async def enforce_rate_limit(
    request: Request,
    *,
    route_key: str,
    max_requests: int,
    trusted_proxies: Collection[str],
) -> None:
    """Answer 429 if this client has used up its requests for the current minute."""
    limiter = getattr(request.app.state, "rate_limiter", None)
    if max_requests <= 0 or limiter is None:
        return

    arguments = (f"marketguard.{route_key}:ip:{client_identity(request, trusted_proxies)}", max_requests, 60)
    if isinstance(limiter, InMemoryRateLimiter):
        allowed, retry_after = limiter.allow(*arguments)
    else:
        # The combined app uses the limiter of the Training Hub, which asks its database.
        allowed, retry_after = await run_in_threadpool(limiter.allow, *arguments)
    if not allowed:
        raise too_many_requests(retry_after)


def too_many_requests(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Too many requests.",
        headers={"Retry-After": str(retry_after)},
    )


def client_identity(request: Request, trusted_proxies: Collection[str]) -> str:
    """The client a request counts for: its IPv4 address or its IPv6 /56 network."""
    peer = request.client.host.strip().lower() if request.client is not None and request.client.host else ""
    if _is_trusted_proxy(peer, trusted_proxies):
        forwarded_client = _parse_address(request.headers.get("x-forwarded-for", "").split(",")[0])
        if forwarded_client is not None:
            return _network_of(forwarded_client)
    peer_address = _parse_address(peer)
    return _network_of(peer_address) if peer_address is not None else peer or "unknown"


def _parse_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _network_of(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    # One IPv6 line usually gets a whole /56 and can use any address in it.
    return str(address) if address.version == 4 else str(ipaddress.ip_network((address, 56), strict=False))


def _is_trusted_proxy(peer: str, trusted_proxies: Collection[str]) -> bool:
    if not peer:
        return False
    if "*" in trusted_proxies or peer in trusted_proxies:
        return True
    peer_address = _parse_address(peer)
    if peer_address is None:
        return False
    for candidate in trusted_proxies:
        if "/" not in candidate:
            continue
        try:
            if peer_address in ipaddress.ip_network(candidate.strip(), strict=False):
                return True
        except ValueError:
            continue
    return False
