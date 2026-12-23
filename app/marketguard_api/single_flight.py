from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from functools import partial
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class SingleFlight(Generic[T]):
    """Lets concurrent callers share one running call per key.

    The call runs in its own task, so a caller that disconnects does not cancel
    it for everybody else. Results are not kept: once a call has finished, the
    next caller starts a new one.
    """

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[T]] = {}

    def __len__(self) -> int:
        return len(self._tasks)

    def is_running(self, key: str) -> bool:
        return key in self._tasks

    async def run(self, key: str, call: Callable[[], Coroutine[Any, Any, T]]) -> T:
        task = self._tasks.get(key)
        if task is None:
            task = asyncio.create_task(call(), name=f"marketguard-{key}")
            self._tasks[key] = task
            task.add_done_callback(partial(self._finish, key))
        return await asyncio.shield(task)

    async def aclose(self) -> None:
        """Cancel whatever is still running and wait until it has ended."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _finish(self, key: str, task: asyncio.Task[T]) -> None:
        self._tasks.pop(key, None)
        if not task.cancelled():
            # Every caller may be gone by now; without this, asyncio reports the error as never retrieved.
            task.exception()
