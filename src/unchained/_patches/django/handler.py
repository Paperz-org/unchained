"""
Django's ASGI handler, going to a thread only for what can block.

A class that inherits from Django's, for `Unchained` alone: Django's own is left as it is. Django 5.2 to 6.1 go to
a thread to clean the database connections of requests that opened none.
"""

import asyncio
import builtins
from collections.abc import Awaitable, Callable
from io import BytesIO
from threading import RLock
from types import FunctionType, SimpleNamespace
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import signals
from django.core.cache import close_caches
from django.core.exceptions import RequestAborted
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler
from django.db import close_old_connections, connections, reset_queries
from django.http.response import HttpResponseBase
from django.utils.module_loading import import_string

from ..asgiref import Context, Worker, executors, request_context
from .listening import Listening
from .middleware import loader

base: Any = django_base  # its stubs lack what is used here

_CLEANING = {reset_queries, close_old_connections, close_caches, base.reset_urlconf}


_listening: dict[tuple[Any, Any], tuple[list[Any], bool]] = {}


def _only_cleans(signal: Any, sender: Any) -> bool:
    """Whether a signal has no other receivers than Django's; found again when they change."""
    known = _listening.get((signal, sender))
    if known and known[0] == signal.receivers and not signal._dead_receivers:
        return known[1]
    receivers, async_receivers = signal._live_receivers(sender)
    cleans = not async_receivers and _CLEANING.issuperset(receivers)
    _listening[signal, sender] = [*signal.receivers], cleans
    return cleans


def _is_clean() -> bool:
    context = request_context()
    return context is not None and context.is_clean()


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


def _opened_nothing(response: Any) -> bool:
    """Whether closing a response has no connection to close, which would need a thread."""
    return (
        len(response._resource_closers) <= 1  # the request; more are files
        and _only_cleans(signals.request_finished, response._handler_class)
        # one never opened may be there since the app was loaded, by a server whose loop was already running
        and all(connection.connection is None for connection in connections.all(initialized_only=True))
    )


def _closing(close: Any) -> Callable[[], Awaitable[None]]:
    response = close.__self__

    async def closed() -> None:
        if not (_is_clean() and _opened_nothing(response)):
            await sync_to_async(close)()
        elif type(response).close is HttpResponseBase.close:
            _close(response)
        else:
            close()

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
            base.import_string = loader(settings.MIDDLEWARE)
            try:
                super().load_middleware(is_async)
            finally:
                base.import_string = imported

    def make_view_atomic(self, view: Any) -> Any:
        atomic: Any = super().make_view_atomic(view)
        if base.iscoroutinefunction(atomic) or (context := request_context()) is None:
            return atomic

        def last(request: Any, *args: Any, **values: Any) -> Any:
            """The view, then what would be another trip once the response is sent."""
            response = atomic(request, *args, **values)
            modified = getattr(getattr(request, "session", None), "modified", False)
            if not getattr(response, "streaming", True) and not hasattr(response, "render") and not modified:
                close_old_connections()
                if isinstance(worker := executors.get(context), Worker):
                    worker.cleaned = worker.jobs
            return response

        return last

    async def read_body(self, receive: Any) -> Any:
        """Django writes any body in a temporary file, which goes to the disk past a size: only that one needs it."""
        pieces: list[bytes] = []
        size, more = 0, True
        while more and size <= settings.FILE_UPLOAD_MAX_MEMORY_SIZE:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise RequestAborted
            piece = message.get("body", b"")
            pieces.append(piece)
            size += len(piece)
            more = message.get("more_body", False)
        body = b"".join(pieces)
        if size <= settings.FILE_UPLOAD_MAX_MEMORY_SIZE:
            return BytesIO(body)
        already = [{"type": "http.request", "body": body, "more_body": more}]

        async def rest() -> Any:
            return already.pop() if already else await receive()

        return await super().read_body(rest)

    __call__ = _with(ASGIHandler.__call__, ThreadSensitiveContext=Context)

    handle = _with(
        ASGIHandler.handle,
        # not in Django 5.2 and 6.0, which use two tasks
        asyncio=SimpleNamespace(**{**vars(asyncio), "TaskGroup": Listening}),
        __builtins__={**vars(builtins), "__build_class__": _build_class},
        sync_to_async=_closing,
        signals=SimpleNamespace(
            request_started=SimpleNamespace(asend=_started), request_finished=signals.request_finished
        ),
    )
