"""Fire-and-forget asyncio tasks that are not garbage-collected mid-run.

The event loop keeps only weak references to tasks, so a bare ``asyncio.create_task(...)`` whose
result is dropped can disappear before it finishes. ``spawn`` holds a strong reference until the
task is done.
"""

import asyncio
from collections.abc import Coroutine
from typing import Any

_background_tasks: set[asyncio.Task[Any]] = set()


def spawn(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Schedule ``coro`` on the running loop and keep it alive until it completes."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task
