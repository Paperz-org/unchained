"""Sync code that waits for async code, in a greenlet: SQLAlchemy's, with what Django needs around it."""

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from typing import Any

from django.core.exceptions import SynchronousOnlyOperation
from sqlalchemy.util.concurrency import await_ as wait
from sqlalchemy.util.concurrency import greenlet_spawn as spawn
from sqlalchemy.util.concurrency import in_greenlet as is_bridged

__all__ = ["bridged", "is_bridged", "spawn", "task_loop", "wait"]

#: The loop of the task that a thread works for, within its transaction.
task_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("task_loop", default=None)


def _is_async() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def bridged(function: Callable[..., Any]) -> Callable[..., Any]:
    """Let the threads of `sync_to_async` use the connection of their task: the loop does the work for them."""

    @wraps(function)
    def call(*args: Any, **kwargs: Any) -> Any:
        if is_bridged():
            return function(*args, **kwargs)
        loop = task_loop.get()
        if loop is None or _is_async():
            raise SynchronousOnlyOperation("You cannot call this from an async context - use run_sync.")
        return asyncio.run_coroutine_threadsafe(spawn(function, *args, **kwargs), loop).result()

    return call
