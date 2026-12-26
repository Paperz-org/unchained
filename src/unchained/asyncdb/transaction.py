"""Django's `atomic`, for async code too."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import wraps
from inspect import iscoroutinefunction
from typing import Any, TypeVar, overload

from asgiref.sync import ThreadSensitiveContext
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.transaction import Atomic

from .bridge import task_loop
from .scopes import Scope, current, in_sync_transaction, on_threads, open_scope, run_sync

F = TypeVar("F", bound=Callable[..., Any])


class AsyncAtomic(Atomic):
    async def __aenter__(self) -> None:
        scope = open_scope()
        if scope is None:
            scope = await _opened()
        elif scope.task is not asyncio.current_task():
            raise RuntimeError(
                "This task was started within a transaction and shares it: another one cannot be nested from here, "
                "as the savepoints would mix with those of the other tasks."
            )
        try:
            await run_sync(self.__enter__)
        except BaseException:
            if not scope.depth:
                await _closed(scope)
            raise
        scope.depth += 1

    async def __aexit__(self, *error: object) -> None:
        exit: Any = self.__exit__
        scope = open_scope()
        assert scope
        scope.depth -= 1
        try:
            await run_sync(exit, *error)
        finally:
            if not scope.depth:
                await _closed(scope)

    def __call__(self, func: Any) -> Any:
        if not iscoroutinefunction(func):
            return super().__call__(func)

        @wraps(func)
        async def call(*args: Any, **kwargs: Any) -> Any:
            async with self:
                return await func(*args, **kwargs)

        return call


async def _opened() -> Scope:
    if not on_threads():
        scope = Scope()
    elif in_sync_transaction():
        scope = Scope(on_threads=True)
    else:
        # a thread of its own: another task may use that of the request for another transaction
        thread = ThreadSensitiveContext(executor=ThreadPoolExecutor(max_workers=1))
        scope = Scope(thread, on_threads=True)
        await thread.__aenter__()
    current.set(scope)
    task_loop.set(asyncio.get_running_loop())
    return scope


async def _closed(scope: Scope) -> None:
    try:
        if not scope.on_threads:
            await run_sync(scope.release)
        elif scope.thread:
            await run_sync(connections.close_all)
    finally:
        scope.is_open = False
        current.set(None)
        task_loop.set(None)
        if scope.thread:
            await scope.thread.__aexit__(None, None, None)
            executor: Any = scope.thread._executor
            executor.shutdown(wait=False)


@overload
def atomic(using: F) -> F: ...
@overload
def atomic(using: str | None = None, savepoint: bool = True, durable: bool = False) -> AsyncAtomic: ...
def atomic(using: Any = None, savepoint: bool = True, durable: bool = False) -> Any:
    """
    `transaction.atomic`, which also works as `async with atomic():` and on an `async def`.

    The tasks started inside, by `asyncio.gather` for instance, are part of the transaction.
    """
    if callable(using):
        return AsyncAtomic(DEFAULT_DB_ALIAS, savepoint, durable)(using)
    return AsyncAtomic(using, savepoint, durable)
