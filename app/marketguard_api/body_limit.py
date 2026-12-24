from __future__ import annotations

import asyncio
from collections.abc import Collection

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# The largest valid request, 100 product keys, needs about 20 KB.
MAX_REQUEST_BODY_BYTES = 64 * 1024
_BODY_TIMEOUT_SECONDS = 30.0


class BodyLimitMiddleware:
    """Refuses a request body that is too large or arrives too slowly, before anything parses it."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int = MAX_REQUEST_BODY_BYTES,
        timeout_seconds: float = _BODY_TIMEOUT_SECONDS,
        paths: Collection[str] | None = None,
    ) -> None:
        self._app = app
        self._max_bytes = max_bytes
        self._timeout_seconds = timeout_seconds
        self._paths = None if paths is None else frozenset(paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (self._paths is not None and scope["path"] not in self._paths):
            await self._app(scope, receive, send)
            return

        status_code, detail = 413, "Request body is too large."
        if not self._announces_too_much(scope):
            messages: list[Message] = []
            size = 0
            try:
                async with asyncio.timeout(self._timeout_seconds):
                    while size <= self._max_bytes:
                        message = await receive()
                        messages.append(message)
                        size += len(message.get("body", b""))
                        if message["type"] != "http.request" or not message.get("more_body", False):
                            break
            except TimeoutError:
                status_code, detail = 408, "Request body did not arrive in time."
            else:
                if size <= self._max_bytes:
                    await self._app(scope, _replay(messages, receive), send)
                    return
        response = JSONResponse({"detail": detail}, status_code=status_code, headers={"Connection": "close"})
        await response(scope, receive, send)

    def _announces_too_much(self, scope: Scope) -> bool:
        lengths = [value for name, value in scope["headers"] if name == b"content-length"]
        return any(value.isdigit() and int(value[:20]) > self._max_bytes for value in lengths)


def _replay(messages: list[Message], receive: Receive) -> Receive:
    remaining = iter(messages)

    async def _receive() -> Message:
        message = next(remaining, None)
        return message if message is not None else await receive()

    return _receive
