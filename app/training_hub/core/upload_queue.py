from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from fastapi import HTTPException

_RETRY_AFTER_SECONDS = 10


class UploadQueue:
    """Process a few uploads at a time in threads of their own.

    Parsing needs up to thirty times the size of a file in memory, and every page needs a thread of the shared
    pool. Without a limit, many uploads at once would take both.
    """

    def __init__(self, workers: int = 2, max_waiting: int = 20) -> None:
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="upload")
        self._max_pending = workers + max_waiting
        self._pending = 0
        self._lock = threading.Lock()

    async def run(self, function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            if self._pending >= self._max_pending:
                raise HTTPException(
                    status_code=503,
                    detail="Too many uploads at the moment. Please try again later.",
                    headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
                )
            self._pending += 1
        try:
            future = self._executor.submit(functools.partial(function, *args, **kwargs))
        except BaseException:
            self._finish()
            raise
        # Not in a finally block: an upload keeps running when its client hangs up.
        future.add_done_callback(self._finish)
        return await asyncio.wrap_future(future)

    def _finish(self, _future: Future[Any] | None = None) -> None:
        with self._lock:
            self._pending -= 1
