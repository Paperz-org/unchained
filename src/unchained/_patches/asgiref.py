"""
asgiref, which decides where sync code runs: the threads of requests, kept for the next ones, and its `Local`.

It makes a thread for each request that has sync code, and ends it with the request. A request of ours brings its
own. Only a name that a `Local` does not have is a change of asgiref itself.
"""

import asyncio
import os
from collections import deque
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from threading import get_ident
from typing import Any, Self

from asgiref.local import _CVar
from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext
from django.db import close_old_connections, reset_queries

#: The threads that wait for a request. More are made when needed, and not kept.
_workers: deque[ThreadPoolExecutor] = deque(maxlen=min(32, (os.cpu_count() or 1) + 4))


def _clean() -> None:
    reset_queries()
    close_old_connections()


class RequestThread(Executor):
    """The thread of a request: one of those that wait, once some code asks for it. Others have it before and after."""

    worker: ThreadPoolExecutor | None = None
    last: Future[Any]
    jobs = 0
    #: the number of the job that left nothing to clean
    cleaned = 0

    def submit(self, function: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        if self.worker is None:
            self.worker = _workers.pop() if _workers else ThreadPoolExecutor(1, "unchained")
            self.worker.submit(_clean)  # the request before may have left a connection, too old by now
        self.jobs += 1
        self.last = self.worker.submit(function, *args, **kwargs)
        return self.last

    def is_clean(self) -> bool:
        """Whether it has no connection to clean, for instance because it has run nothing."""
        return self.cleaned == self.jobs

    async def release(self, worker: ThreadPoolExecutor) -> None:
        """For the next request, once it has done all its work: that of a cancelled one may still be going on."""
        if not self.last.done():
            await asyncio.wrap_future(worker.submit(lambda: None))
        if len(_workers) == _workers.maxlen:
            worker.shutdown(wait=False)
        else:
            _workers.append(worker)

    @property
    def _threads(self) -> Any:
        """As a `ThreadPoolExecutor`: `asyncdb` looks for the one that sync code would use."""
        return getattr(self.worker, "_threads", ())


class Context(ThreadSensitiveContext):
    """
    Where the sync code of a request runs. Its thread is put where asgiref would put the one it makes.

    `ThreadSensitiveContext(executor=...)` is for that too, but then a task that outlives the request gets an error
    in place of a thread, and a request below `async_to_sync` leaves the thread of its caller.
    """

    def __init__(self) -> None:
        super().__init__()
        self.thread = RequestThread()

    async def __aenter__(self) -> Self:
        asgiref: Any = super()
        await asgiref.__aenter__()
        if self.token:  # else this request is part of another
            SyncToAsync.context_to_thread_executor[self] = self.thread
        return self

    async def __aexit__(self, exc: object, value: object, tb: object) -> None:
        SyncToAsync.context_to_thread_executor.pop(self, None)  # asgiref would end the thread
        asgiref: Any = super()
        await asgiref.__aexit__(exc, value, tb)
        if self.thread.worker:
            await self.thread.release(self.thread.worker)


def request_thread() -> RequestThread | None:
    """That of the request, unless its sync code runs elsewhere."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    return context.thread if type(context) is Context and not getattr(AsyncToSync.executors, "current", None) else None


def _value(self: Any, name: str) -> Any:
    """Most names that are looked for are missing: the error has no text made of the object, nor another behind it."""
    storage = self._data.get(None)
    if storage is None or storage.thread_id != get_ident() or name not in storage.data:
        raise AttributeError(f"'Local' object has no attribute {name!r}")
    return storage.data[name]


def apply() -> None:
    local: Any = _CVar
    local.__getattr__ = _value
