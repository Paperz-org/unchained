"""
Which connections the code uses: those of its task, or, where Django does it, those of its thread.

What Django does (5.2 to 6.1): `django.db.connections` has one connection per thread. An async method of the ORM, such
as `aget`, calls the sync one with `sync_to_async`, in the thread of the request.

The problem: a trip to a thread for each query, and an async driver is of no use.

Ours, once `install` has replaced these two names: the async methods call `run_sync`. It runs the sync method on the
event loop, in a greenlet that steps aside while the async driver waits, see `bridge.py`. `connections` then gives the
connection of the task: a `Scope`, for one query or for a transaction. When a database has no async driver, or when sync
code further up has its own connection, `run_sync` is `sync_to_async`, and `connections` those of the thread: nothing
changes.

What it changes, with async drivers only:

- Two queries of a request may use two connections, unless they are in a transaction: what `SET` changes does not last.
- The code of the project that the ORM calls, `save()` or the receivers of signals, runs on the event loop. The queries
  let it go; anything else that blocks there stops the other requests.
"""

import asyncio
import sys
import threading
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar, copy_context
from functools import cache, partial
from types import SimpleNamespace
from typing import Any, ParamSpec, TypeVar, cast
from weakref import WeakValueDictionary

from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext, sync_to_async
from django.apps import apps
from django.db import connections
from django.db.utils import load_backend

from .bridge import is_bridged, spawn, task_loop, wait

P = ParamSpec("P")
T = TypeVar("T")

_django: Any = connections
_thread_context: Any = SyncToAsync.thread_sensitive_context


class Scope:
    """The connections of a query, or of a transaction and the tasks started within it."""

    def __init__(self, thread: ThreadSensitiveContext | None = None, on_threads: bool = False) -> None:
        self.thread = thread
        self.outer_thread = SyncToAsync.thread_sensitive_context.get(None)
        self.on_threads = on_threads
        self.is_open = True
        self.depth = 0
        self.loop_thread = threading.get_ident()
        self.task = asyncio.current_task()
        self.lock = asyncio.Lock()
        idle = _idle_stores()
        self.store = SimpleNamespace() if on_threads or not idle else idle.pop()

    def release(self) -> None:
        """Give the connections back, from bridged code."""
        self.is_open = False
        is_cut = isinstance(sys.exception(), asyncio.CancelledError)
        used: list[Any] = list(vars(self.store).values())
        for connection in used:
            connection.is_broken |= is_cut
            if not connection.is_streaming:
                connection.close()
        if all(connection.is_reusable for connection in used):
            _idle_stores().append(self.store)


_local = threading.local()
current: ContextVar[Scope | None] = ContextVar("scope", default=None)
_held: ContextVar[Scope | None] = ContextVar("held", default=None)


def _idle_stores() -> deque[SimpleNamespace]:
    """Making the objects around a connection has a cost: a few are kept, without a connection."""
    try:
        return cast("deque[SimpleNamespace]", _local.stores)
    except AttributeError:
        _local.stores = deque(maxlen=64)
        return _idle_stores()


def open_scope() -> Scope | None:
    scope = current.get()
    return scope if scope and scope.is_open else None


class Stores:
    """What `django.db.connections` keeps its connections in."""

    def __init__(self, local: Any) -> None:
        vars(self).update(local=local, threads={})

    def _store(self) -> Any:
        scope = open_scope()
        return self.local if scope is None or scope.on_threads else scope.store

    def __getattr__(self, name: str) -> Any:
        scope = open_scope()
        if scope and scope.on_threads and threading.get_ident() == scope.loop_thread:
            # for `transaction.on_commit`, which only takes note
            used = self.threads.get(_sync_thread(), {}).get(name)
            if used is not None:
                return used
        return getattr(self._store(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        store = self._store()
        setattr(store, name, value)
        if store is self.local:
            self.threads.setdefault(threading.get_ident(), WeakValueDictionary())[name] = value
        else:
            value.inc_thread_sharing()

    def __delattr__(self, name: str) -> None:
        delattr(self._store(), name)

    def in_transaction(self) -> bool:
        """Whether the thread that `sync_to_async` would use is in one."""
        busy = [
            thread
            for thread, used in [*self.threads.items()]
            if used and any(connection.in_atomic_block for connection in used.values())
        ]
        return bool(busy) and _sync_thread() in busy


def _sync_thread() -> int | None:
    """The one `sync_to_async` would use."""
    executor: Any = getattr(AsyncToSync.executors, "current", None)
    if executor:
        return cast(int, executor._work_thread.ident)
    context = SyncToAsync.thread_sensitive_context.get(None)
    executor = SyncToAsync.context_to_thread_executor.get(context) if context else SyncToAsync.single_thread_executor
    return next((thread.ident for thread in getattr(executor, "_threads", ())), None)


@cache
def _has_driver(engine: str) -> bool:
    return engine == "django.db.backends.dummy" or getattr(load_backend(engine).DatabaseWrapper, "has_driver", False)


def _has_drivers() -> bool:
    # a cursor of one's own is made for sync connections
    return all(
        _has_driver(options["ENGINE"]) and "cursor_factory" not in options["OPTIONS"]
        for options in connections.settings.values()
    )


def on_threads() -> bool:
    """
    Whether to do what Django does: each call in the thread of the request.

    When a database has no async driver, and when sync code further up has its own connection, whose
    transaction must hold: `async_to_sync`, Django's `TestCase`, a dependency which opened one.
    """
    scope = open_scope()
    if scope:
        return scope.on_threads
    if not _has_drivers() or asyncio.get_running_loop() in AsyncToSync.loop_thread_executors:
        return True
    return in_sync_transaction()


def in_sync_transaction() -> bool:
    stores: Any = _django._connections
    return cast(bool, stores.in_transaction())


async def run_sync(function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """
    Run sync code that uses the database, without a thread.

    It runs on the event loop, which only its queries let go: for anything else that blocks, `sync_to_async`.
    """
    if on_threads():
        over = current.get()
        if over and over.thread and not over.is_open:
            # this task outlived the transaction it was started in, and the thread that went with it
            current.set(None)
            _thread_context.set(over.outer_thread)
        return await sync_to_async(function)(*args, **kwargs)

    scope = open_scope()
    if scope:
        if _held.get() is scope:  # an async receiver of a signal, that this very call waits for
            return await spawn(partial(function, *args, **kwargs))
        async with scope.lock:
            if scope.is_open:
                held = _held.set(scope)
                try:
                    return await spawn(partial(function, *args, **kwargs))
                finally:
                    _held.reset(held)

    scope = Scope()

    def run() -> T:
        try:
            return function(*args, **kwargs)
        finally:
            scope.release()

    tokens = current.set(scope), _held.set(scope), task_loop.set(asyncio.get_running_loop())
    try:
        return await spawn(run)
    finally:
        task_loop.reset(tokens[2])
        _held.reset(tokens[1])
        current.reset(tokens[0])


def _sync_to_async(function: Any = None, **options: Any) -> Any:
    """
    What Django's ORM calls in place of `asgiref.sync.sync_to_async`.

    Django never gives it options there. All it calls uses the database, so `thread_sensitive` is always meant.
    """

    async def call(*args: Any, **kwargs: Any) -> Any:
        return await run_sync(function, *args, **kwargs)

    return call


def install() -> None:
    """Replace what this module is about, once Django has its apps. A second call does nothing."""
    from django.contrib.sessions.backends import db as sessions
    from django.db.models import base, query
    from django.db.models.fields import related_descriptors
    from django.utils import asyncio as guard

    if isinstance(_django._connections, Stores):
        return
    _django._connections = Stores(_django._connections)

    modules: list[Any] = [base, query, related_descriptors, sessions]
    if apps.is_installed("django.contrib.contenttypes"):
        from django.contrib.contenttypes import fields

        modules.append(fields)
    for module in modules:
        module.sync_to_async = _sync_to_async

    running_loop = asyncio.get_running_loop

    def get_running_loop() -> asyncio.AbstractEventLoop:
        """
        `asyncio.get_running_loop`, for `async_unsafe` of Django alone, which refuses sync queries where there is a
        loop.

        In code that is bridged there is one, and the queries let it go: they are not refused.
        """
        if is_bridged():
            raise RuntimeError("no running event loop")
        return running_loop()

    guarded: Any = guard
    guarded.get_running_loop = get_running_loop

    call = AsyncToSync.__call__

    def async_to_sync(self: Any, *args: Any, **kwargs: Any) -> Any:
        """
        `AsyncToSync.__call__`, which refuses to run in the thread of an event loop: it would wait for itself.

        Bridged code can wait there, for instance to send a signal that has an async receiver. With `force_new_loop`,
        the loop is made in another thread, as asgiref does. It is given no transaction: a connection belongs to one
        loop.
        """
        if not is_bridged():
            return call(self, *args, **kwargs)
        if not self.force_new_loop:
            return wait(self.awaitable(*args, **kwargs))

        def alone() -> Any:
            current.set(None)
            _held.set(None)
            task_loop.set(None)
            return call(self, *args, **kwargs)

        return wait(running_loop().run_in_executor(None, copy_context().run, alone))

    AsyncToSync.__call__ = async_to_sync  # type: ignore[method-assign]
