from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Forms of the hub have a few hundred bytes. The longest text is a scrub rule with 256 characters.
DEFAULT_BODY_LIMIT_BYTES = 256 * 1024
# Room for the other fields and the boundaries around an uploaded file.
FORM_OVERHEAD_BYTES = 64 * 1024
_IDLE_TIMEOUT_SECONDS = 30.0
# Slower than this on average is given up as well, or a byte now and then would keep a connection busy forever.
_MIN_BYTES_PER_SECOND = 10_000


class RequestBodyLimitMiddleware:
    """Refuse bodies that are too large or arrive too slowly, before a route reads them into memory or a file.

    FastAPI reads a form completely before the route can check who sent it. This has to be the outermost
    middleware. `limit_for` returns the limit of a path, or None when the route counts the bytes itself.
    For `answered_by_app` paths the app answers by itself when a request announces too many bytes.
    """

    def __init__(
        self,
        app: ASGIApp,
        limit_for: Callable[[str], int | None],
        answered_by_app: Collection[str] = (),
        idle_timeout_seconds: float = _IDLE_TIMEOUT_SECONDS,
    ) -> None:
        self.app = app
        self.limit_for = limit_for
        self.answered_by_app = answered_by_app
        self.idle_timeout_seconds = idle_timeout_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self.limit_for(str(scope["path"]))
        if limit is not None and announced_body_size(scope) > limit and scope["path"] not in self.answered_by_app:
            await _send_refusal(send, 413, "Request body too large.")
            return

        received = 0
        waited = 0.0
        body_complete = False
        refusal: tuple[int, str] | None = None
        response_started = False

        async def _limited_receive() -> Message:
            nonlocal received, waited, body_complete, refusal
            if refusal is not None:
                return {"type": "http.disconnect"}
            if body_complete:
                return await receive()
            patience = self.idle_timeout_seconds + received / _MIN_BYTES_PER_SECOND - waited
            asked_at = time.monotonic()
            try:
                message = await asyncio.wait_for(receive(), min(patience, self.idle_timeout_seconds))
            except TimeoutError:
                refusal = (408, "The request body did not arrive in time.")
                return {"type": "http.disconnect"}
            waited += time.monotonic() - asked_at
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                body_complete = not message.get("more_body", False)
                if limit is not None and received > limit:
                    refusal = (413, "Request body too large.")
                    return {"type": "http.disconnect"}
            return message

        async def _send_or_refuse(message: Message) -> None:
            nonlocal response_started
            if refusal is None or response_started:
                response_started = True
                await send(message)
            elif message["type"] == "http.response.start":
                await _send_refusal(send, *refusal)

        await self.app(scope, _limited_receive, _send_or_refuse)


def announced_body_size(scope: Scope) -> int:
    for name, value in scope["headers"]:
        if name == b"content-length" and value.isdigit():
            return int(value)
    return 0


async def _send_refusal(send: Send, status_code: int, detail: str) -> None:
    body = detail.encode("ascii")
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store, max-age=0"),
        (b"x-content-type-options", b"nosniff"),
    ]
    if status_code == 408:
        # Not for 413: a client that is still sending would see a broken connection instead of the answer.
        headers.append((b"connection", b"close"))
    await send({"type": "http.response.start", "status": status_code, "headers": headers})
    await send({"type": "http.response.body", "body": body})
