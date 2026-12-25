"""
Django's ASGI handler, going to a thread only for what can block.

Django 5.2 to 6.1 go there for each step of each middleware, and to clean the database
connections of requests that opened none. https://code.djangoproject.com/ticket/37177
"""

import builtins
import os
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from functools import partial
from threading import RLock
from types import FunctionType, SimpleNamespace
from typing import Any

from asgiref.sync import AsyncToSync, SyncToAsync, markcoroutinefunction, sync_to_async
from django.conf import settings
from django.contrib.messages.storage import default_storage
from django.core import signals
from django.core.cache import close_caches
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler
from django.db import close_old_connections, connections, reset_queries
from django.http.response import HttpResponseBase
from django.utils.deprecation import MiddlewareMixin
from django.utils.functional import SimpleLazyObject, empty
from django.utils.module_loading import import_string

base: Any = django_base  # its stubs lack what is used here

# middleware


class Direct:
    """In front of a middleware of Django: its steps are run without a thread, unless they `block`."""

    get_response: Any

    def blocks(self, request: Any) -> bool:
        """Whether `process_response` can wait for something."""
        return False

    async def __acall__(self, request: Any) -> Any:
        # not declared on this class, which would hide those of the middleware
        ask, answer = getattr(self, "process_request", None), getattr(self, "process_response", None)
        response = (ask(request) if ask else None) or await self.get_response(request)
        if not answer:
            return response
        return await sync_to_async(answer)(request, response) if self.blocks(request) else answer(request, response)


class DirectSession(Direct):
    def blocks(self, request: Any) -> bool:
        session = getattr(request, "session", None)
        return bool(settings.SESSION_SAVE_EVERY_REQUEST or getattr(session, "modified", True))


class DirectMessages(Direct):
    """Makes the messages of a request when they are first used."""

    def process_request(self, request: Any) -> None:
        if hasattr(request, "session") and settings.MESSAGE_STORAGE.startswith("django.contrib.messages.storage."):
            request._messages = SimpleLazyObject(partial(default_storage, request))
        else:
            middleware: Any = super()
            middleware.process_request(request)

    def process_response(self, request: Any, response: Any) -> Any:
        if self._unused(request):
            return response
        middleware: Any = super()
        return middleware.process_response(request, response)

    def _unused(self, request: Any) -> bool:
        messages = getattr(request, "_messages", None)
        return type(messages) is SimpleLazyObject and vars(messages)["_wrapped"] is empty

    def blocks(self, request: Any) -> bool:
        messages = getattr(request, "_messages", None)
        return not self._unused(request) and bool(
            getattr(messages, "used", True) or getattr(messages, "added_new", True)
        )


class DirectCsrf(Direct):
    async def process_view(self, request: Any, view: Any, args: Any, kwargs: Any) -> Any:
        middleware: Any = super()
        check = middleware.process_view
        if getattr(view, "csrf_exempt", False) or request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            return check(request, view, args, kwargs)
        return await sync_to_async(check)(request, view, args, kwargs)  # reads the form


class DirectWhiteNoise:
    sync_capable = False
    async_capable = True
    files: dict[str, Any]
    serve: Any

    def __init__(self, get_response: Any) -> None:
        middleware: Any = super()
        middleware.__init__(get_response)
        self.get_response = get_response
        this: Any = self
        markcoroutinefunction(this)

    async def __call__(self, request: Any) -> Any:
        if file := self.files.get(request.path_info):
            return await sync_to_async(self.serve)(file, request)
        return await self.get_response(request)


DIRECT: dict[str, type] = {
    "django.middleware.security.SecurityMiddleware": Direct,
    "django.contrib.sessions.middleware.SessionMiddleware": DirectSession,
    "django.middleware.common.CommonMiddleware": Direct,
    "django.middleware.csrf.CsrfViewMiddleware": DirectCsrf,
    "django.contrib.auth.middleware.AuthenticationMiddleware": Direct,
    "django.contrib.messages.middleware.MessageMiddleware": DirectMessages,
    "django.middleware.clickjacking.XFrameOptionsMiddleware": Direct,
    "whitenoise.middleware.WhiteNoiseMiddleware": DirectWhiteNoise,
}


def _is_direct(path: str) -> bool:
    if path.endswith(".CsrfViewMiddleware") and settings.CSRF_USE_SESSIONS:
        return False
    if path.endswith(".WhiteNoiseMiddleware") and getattr(settings, "WHITENOISE_AUTOREFRESH", settings.DEBUG):
        return False  # looks for the file at each request
    return path in DIRECT


def _is_sync(middleware: Any) -> bool:
    """Whether it only has sync code, which `MiddlewareMixin` alone turns into async code."""
    return (
        isinstance(middleware, type)
        and issubclass(middleware, MiddlewareMixin)
        and middleware.__call__ is MiddlewareMixin.__call__
        and middleware.__acall__ is MiddlewareMixin.__acall__
        and (hasattr(middleware, "process_request") or hasattr(middleware, "process_response"))
        # one that sets it keeps its choice
        and not any("async_capable" in vars(kind) for kind in middleware.__mro__ if kind is not MiddlewareMixin)
    )


def _loader(paths: list[str]) -> Callable[[str], Any]:
    """
    How to import the middleware. When none needs a thread, there is none. Otherwise all
    the sync ones are given to Django as such: it goes through them in one trip.
    """
    others = [import_string(path) for path in paths if not _is_direct(path)]
    if any(_is_sync(other) or not getattr(other, "async_capable", False) for other in others):

        def load(path: str) -> Any:
            middleware = import_string(path)
            return (lambda get_response: middleware(get_response)) if _is_sync(middleware) else middleware
    else:

        def load(path: str) -> Any:
            middleware = import_string(path)
            return type(middleware.__name__, (DIRECT[path], middleware), {}) if _is_direct(path) else middleware

    return load


# the start and the end of a request

_CLEANING = {reset_queries, close_old_connections, close_caches, base.reset_urlconf}


def _only_cleans(signal: Any, sender: Any) -> bool:
    receivers, async_receivers = signal._live_receivers(sender)
    return not async_receivers and _CLEANING.issuperset(receivers)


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


def _worker() -> Worker | None:
    """That of the request, unless its sync code runs elsewhere."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    worker = SyncToAsync.context_to_thread_executor.get(context) if context else None
    return worker if isinstance(worker, Worker) and not getattr(AsyncToSync.executors, "current", None) else None


def _is_clean() -> bool:
    """Whether the thread of the request has no connection to clean, for instance because it has run nothing."""
    worker = _worker()
    return worker is not None and (worker.last is None or worker.cleaned == worker.jobs)


async def _started(sender: Any, **named: Any) -> Any:
    if _is_clean() and _only_cleans(signals.request_started, sender):
        return []
    return await signals.request_started.asend(sender=sender, **named)


def _with(function: Any, **names: Any) -> Any:
    """`function`, with other globals: Django's code, not a copy of it."""
    return FunctionType(function.__code__, {**function.__globals__, **names}, function.__name__, function.__defaults__)


def _tidy(sender: Any) -> None:
    """What `request_finished` does when there is no connection."""
    close_caches()
    base.reset_urlconf(sender)


_close = _with(HttpResponseBase.close, signals=SimpleNamespace(request_finished=SimpleNamespace(send=_tidy)))


def _closing(close: Any) -> Callable[[], Awaitable[None]]:
    response = close.__self__

    async def closed() -> None:
        if (
            _is_clean()
            and len(response._resource_closers) <= 1  # the request; more are files
            and _only_cleans(signals.request_finished, response._handler_class)
            and not connections.all(initialized_only=True)
        ):
            if type(response).close is HttpResponseBase.close:
                _close(response)
            else:
                close()
        else:
            await sync_to_async(close)()

    return closed


class RequestProcessed(Exception):
    """What Django raises once it has answered: it makes this class again for each request."""


def _build_class(body: Any, name: str, *bases: Any, **options: Any) -> Any:
    return RequestProcessed if name == "RequestProcessed" else builtins.__build_class__(body, name, *bases, **options)


_loading = RLock()


class Handler(ASGIHandler):
    def load_middleware(self, is_async: bool = False) -> None:
        with _loading:
            imported = base.import_string
            if imported is not import_string:  # a tool that measures the middleware
                return super().load_middleware(is_async)
            base.import_string = _loader(settings.MIDDLEWARE)
            try:
                super().load_middleware(is_async)
            finally:
                base.import_string = imported

    def make_view_atomic(self, view: Any) -> Any:
        atomic: Any = super().make_view_atomic(view)
        worker = None if base.iscoroutinefunction(atomic) else _worker()
        if worker is None:
            return atomic

        def last(request: Any, *args: Any, **values: Any) -> Any:
            """The view, then what would be another trip once the response is sent."""
            response = atomic(request, *args, **values)
            modified = getattr(getattr(request, "session", None), "modified", False)
            if not getattr(response, "streaming", True) and not hasattr(response, "render") and not modified:
                close_old_connections()
                worker.cleaned = worker.jobs
            return response

        return last

    async def handle(self, scope: Any, receive: Any, send: Any) -> None:
        context = SyncToAsync.thread_sensitive_context.get()
        workers = SyncToAsync.context_to_thread_executor
        if context in workers:  # this request is part of another
            await self._handle(scope, receive, send)
            return
        worker = workers[context] = _workers.pop() if _workers else Worker()
        try:
            await self._handle(scope, receive, send)
        finally:
            # one still at work, for a request that was cancelled, is left to asgiref
            if worker.last is None or worker.last.done():
                # what outlives the request gets a thread of its own
                del workers[context]
                worker.last = None
                worker.jobs = worker.cleaned = 0
                if len(_workers) == _workers.maxlen:
                    worker.shutdown(wait=False)
                else:
                    _workers.append(worker)

    _handle = _with(
        ASGIHandler.handle,
        __builtins__={**vars(builtins), "__build_class__": _build_class},
        sync_to_async=_closing,
        signals=SimpleNamespace(
            request_started=SimpleNamespace(asend=_started), request_finished=signals.request_finished
        ),
    )
