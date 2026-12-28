"""
asgiref, which decides where sync code runs: the threads of requests, kept for the next ones, and its `Local`.

What asgiref does (3.14): Django opens a `ThreadSensitiveContext` around each request. The first time the request has
sync code to run, `SyncToAsync.__call__` makes a `ThreadPoolExecutor` of one thread and notes it in
`SyncToAsync.context_to_thread_executor`. `ThreadSensitiveContext.__aexit__` waits for its work, then ends it.

The problem: to start and end a thread costs more than most sync views, and its database connection goes with it, so
`CONN_MAX_AGE` has no effect.

Ours: `RequestThread` is an executor noted at that same place, so asgiref uses it and ends it as its own. It takes a
thread that waits in `_workers`, and gives it back at the end. A thread only goes back once it has looked at itself
and found nothing of the request: no transaction, no work still going on, its connections closed as Django does. Any
other one ends, as asgiref's would.

What it changes: threads serve several requests, as they do with WSGI, and no longer a single one.

- What a request leaves in a `threading.local` is there for a later one. Context variables, and all that Django
  keeps, such as the language, the time zone and the urls, are not concerned: they belong to the request.
- `CONN_MAX_AGE` works, with what comes with it: a connection stays open while its thread waits, and keeps what
  `SET` changed. If the database cuts it meanwhile, the next request fails, unless `CONN_HEALTH_CHECKS` is on.

Only a name that a `Local` does not have is a change of asgiref itself.
"""

import os
from collections import deque
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from functools import partial
from threading import get_ident
from typing import Any

from asgiref.local import _CVar
from asgiref.sync import AsyncToSync, SyncToAsync
from django.db import close_old_connections, connections, reset_queries

from .own import replace

#: The threads that wait for a request. More are made when needed, and not kept.
_workers: deque[ThreadPoolExecutor] = deque(maxlen=min(32, (os.cpu_count() or 1) + 4))

# a process that is forked has none of the threads of its parent, only the objects around them
os.register_at_fork(after_in_child=_workers.clear)


def _begin() -> None:
    """In a thread that waited: what Django does when a request starts. A connection may have become too old."""
    reset_queries()
    close_old_connections()


def _tidy() -> bool:
    """
    In the thread: what Django does with the connections when a request ends, and whether nothing is left.

    A transaction is left as it is: only the code that opened it knows how it ends.
    """
    if any(connection.in_atomic_block for connection in connections.all(initialized_only=True)):
        return False
    close_old_connections()
    return True


class RequestThread(Executor):
    """
    The thread of a request, for asgiref: a real one is only taken when some code asks for it.

    Each job makes the thread not clean, and `_tidy` alone, run in the thread, makes it clean again.
    """

    def __init__(self) -> None:
        self.worker: ThreadPoolExecutor | None = None
        self.last: Future[Any] | None = None
        self.is_clean = self._was_clean = self._is_new = True

    def submit(self, function: Any, /, *args: Any, **kwargs: Any) -> Future[Any]:
        if self.worker is None:
            self.worker = _workers.pop() if _workers else ThreadPoolExecutor(1, "unchained")
        self.last = self.worker.submit(self._run, partial(function, *args, **kwargs))
        return self.last

    def _run(self, job: partial[Any]) -> Any:
        if self._is_new:
            self._is_new = False
            _begin()
        self._was_clean, self.is_clean = self.is_clean, False
        return job()

    def tidy(self) -> None:
        """
        From a job, as its last step: does at once what the end of the request would, which saves a trip.

        Not when another job came before: what it left, a transaction or a temporary table, may be for a next one.
        """
        if self._was_clean:
            self.is_clean = _tidy()

    @property
    def is_done(self) -> bool:
        """Whether it has nothing left of the request, for instance because it was never used."""
        return self.is_clean and (self.last is None or self.last.done())

    def release(self) -> None:
        """Give a thread that `is_done` to the next requests."""
        if self.worker and len(_workers) < (_workers.maxlen or 0):
            _workers.append(self.worker)
            self.worker = None
        else:
            self.shutdown()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """The end of the request, for asgiref. The thread looks at itself once all the rest is done."""
        worker, self.worker = self.worker, None
        if worker:
            worker.submit(_leave, worker)

    @property
    def _threads(self) -> Any:
        """As a `ThreadPoolExecutor`: `asyncdb` looks for the one that sync code would use."""
        return getattr(self.worker, "_threads", ())


def _leave(worker: ThreadPoolExecutor) -> None:
    """In the thread: waits for another request, or ends."""
    is_kept = False
    try:
        is_kept = _tidy() and len(_workers) < (_workers.maxlen or 0)
        if not is_kept:
            connections.close_all()
    finally:
        if is_kept:
            _workers.append(worker)
        else:
            worker.shutdown(wait=False)


def lend_thread() -> RequestThread | None:
    """
    Let the sync code of this request use a thread that is kept, unless its context has one already.

    To be released once it `is_done`. Otherwise asgiref ends it, when it closes the context of the request.
    """
    context = SyncToAsync.thread_sensitive_context.get(None)
    executors = SyncToAsync.context_to_thread_executor
    if context is None or context in executors:
        return None
    executors[context] = thread = RequestThread()
    return thread


def take_back(thread: RequestThread) -> None:
    """At the end of the request. When something is left, it is for asgiref, which waits for it."""
    if thread.is_done:
        SyncToAsync.context_to_thread_executor.pop(SyncToAsync.thread_sensitive_context.get(), None)
        thread.release()


def request_thread() -> RequestThread | None:
    """The thread that `sync_to_async` would use here, when it is one of ours. Found as asgiref does."""
    if getattr(AsyncToSync.executors, "current", None):
        return None
    context = SyncToAsync.thread_sensitive_context.get(None)
    executor = SyncToAsync.context_to_thread_executor.get(context) if context else None
    return executor if isinstance(executor, RequestThread) else None


def _value(self: Any, name: str) -> Any:
    """
    `_CVar.__getattr__`, where asgiref (3.14) keeps the values of a `Local`.

    Most names that are looked for are missing, several times per request. asgiref then catches a `KeyError` and writes
    an error with the text of the object, which no one reads. Here, the error has a fixed text. Nothing else changes:
    the values of another thread are ignored in the same way.
    """
    storage = self._data.get(None)
    if storage is None or storage.thread_id != get_ident() or name not in storage.data:
        raise AttributeError(f"'Local' object has no attribute {name!r}")
    return storage.data[name]


def apply() -> None:
    replace(_CVar, "__getattr__", _value, "asgiref")
