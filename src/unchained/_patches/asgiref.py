"""
The threads of requests, kept for the next ones.

asgiref makes one for each request that has sync code, and ends it with the request.
"""

import os
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Self
from weakref import WeakKeyDictionary

from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext
from django.db import close_old_connections, reset_queries


class Worker(ThreadPoolExecutor):
    """The thread of a request, then of others: one at a time, like those of a WSGI server."""

    last: Future[Any] | None = None
    jobs = 0
    #: the number of the job that left nothing to clean
    cleaned = 0

    def __init__(self) -> None:
        super().__init__(max_workers=1, thread_name_prefix="unchained")

    def submit(self, function: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        if self.last is None:  # the request before may have left a connection, too old by now
            super().submit(_clean)
        self.jobs += 1
        self.last = super().submit(function, *args, **kwargs)
        return self.last


def _clean() -> None:
    reset_queries()
    close_old_connections()


#: Those waiting for a request. More are made when needed, and not kept.
_workers: deque[Worker] = deque(maxlen=min(32, (os.cpu_count() or 1) + 4))


class Context(ThreadSensitiveContext):
    """That of a request: it has a thread once some code asks for one."""

    def is_clean(self) -> bool:
        """Whether its thread has no connection to clean, for instance because it has run nothing."""
        worker = executors.get(self)
        return worker is None or (isinstance(worker, Worker) and (worker.last is None or worker.cleaned == worker.jobs))

    async def __aenter__(self) -> Self:
        self.enter()
        return self

    async def __aexit__(self, exc: object, value: object, tb: object) -> None:
        await self.leave()

    def enter(self) -> None:
        if SyncToAsync.thread_sensitive_context.get(None) is None:  # else this request is part of another
            self.token = SyncToAsync.thread_sensitive_context.set(self)

    async def leave(self) -> None:
        if not self.token:
            return
        worker = executors.get(self)
        if worker is None:
            SyncToAsync.thread_sensitive_context.reset(self.token)
        elif not isinstance(worker, Worker) or not (worker.last is None or worker.last.done()):
            # one still at work, for a request that was cancelled, is left to asgiref
            asgiref: Any = super()
            await asgiref.__aexit__(None, None, None)
            return
        else:
            # what outlives the request gets a thread of its own
            del executors[self]
            SyncToAsync.thread_sensitive_context.reset(self.token)
            worker.last = None
            worker.jobs = worker.cleaned = 0
            if len(_workers) == _workers.maxlen:
                worker.shutdown(wait=False)
            else:
                _workers.append(worker)
        self.token = None


class _Executors(WeakKeyDictionary[Any, Any]):
    """Where asgiref looks for the thread of a context."""

    def __contains__(self, key: object) -> bool:
        if super().__contains__(key):
            return True
        if type(key) is not Context or not key.token:
            return False
        self[key] = _workers.pop() if _workers else Worker()
        return True


executors = _Executors()


def request_context() -> Context | None:
    """The context of the request, unless its sync code runs elsewhere."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    return context if type(context) is Context and not getattr(AsyncToSync.executors, "current", None) else None


def apply() -> None:
    asgiref: Any = SyncToAsync
    executors.update(asgiref.context_to_thread_executor)
    asgiref.context_to_thread_executor = executors
