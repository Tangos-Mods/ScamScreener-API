from __future__ import annotations

import json

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError

_MAX_RETRY_AFTER_SECONDS = 900


class MarketGuardError(Exception):
    pass


class HypixelUpstreamError(MarketGuardError):
    pass


class HypixelAuthenticationError(HypixelUpstreamError):
    """The configured Hypixel API key is missing, rejected, or otherwise unusable."""


class MarketGuardStorageError(MarketGuardError):
    pass


class HypixelSnapshotDriftError(HypixelUpstreamError):
    pass


class HypixelRateLimitError(HypixelUpstreamError):
    def __init__(self, message: str, retry_after_seconds: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class MojangUpstreamError(MarketGuardError):
    pass


def bounded_retry_after(retry_after_seconds: int | None) -> float:
    """Seconds to wait before the next attempt, limited so that one odd header cannot stop the refresh for days."""
    return float(min(max(retry_after_seconds or 0, 0), _MAX_RETRY_AFTER_SECONDS))


async def invalid_request_response(_request: Request, error: RequestValidationError) -> Response:
    """Says what is wrong without repeating the input: NaN, half of a surrogate pair or deep nesting break the answer."""
    details = [{"type": item["type"], "loc": item["loc"], "msg": item["msg"]} for item in error.errors()]
    return Response(json.dumps({"detail": details}), status_code=422, media_type="application/json")
