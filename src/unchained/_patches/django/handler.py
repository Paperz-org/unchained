"""
Django's ASGI handler, going to a thread only for what can block.

A class that inherits from Django's, for `Unchained` alone: Django's own is left as it is. Django 5.2 to 6.1 go to
a thread to clean the database connections of requests that opened none.
"""

from contextlib import closing, suppress
from io import BytesIO
from threading import RLock
from typing import Any, cast

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import signals
from django.core.cache import close_caches
from django.core.exceptions import RequestAborted
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler, get_script_prefix
from django.db import close_old_connections, connections, reset_queries
from django.http.response import HttpResponse, HttpResponseBase
from django.urls import set_script_prefix
from django.utils.module_loading import import_string

from ..asgiref import Context, request_thread
from .listening import Listening
from .middleware import loader
from .requests import Request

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
    thread = request_thread()
    return thread is not None and thread.is_clean()


def _opened_nothing(sender: Any) -> bool:
    """Whether the end of a request has no connection to close, which would need a thread."""
    return (
        _is_clean()
        and _only_cleans(signals.request_finished, sender)
        # one never opened may be there since the app was loaded, by a server whose loop was already running
        and all(connection.connection is None for connection in connections.all(initialized_only=True))
    )


_loading = RLock()


class Handler(ASGIHandler):
    request_class = Request

    def load_middleware(self, is_async: bool = False) -> None:
        """That of Django, which takes the middleware from nowhere else than the function it imports them with."""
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
        if base.iscoroutinefunction(atomic) or (thread := request_thread()) is None:
            return atomic

        def last(request: Any, *args: Any, **values: Any) -> Any:
            """The view, then what would be another trip once the response is sent."""
            response = atomic(request, *args, **values)
            modified = getattr(getattr(request, "session", None), "modified", False)
            if not getattr(response, "streaming", True) and not hasattr(response, "render") and not modified:
                close_old_connections()
                thread.cleaned = thread.jobs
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

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return await super().__call__(scope, receive, send)
        async with Context():
            await self.handle(scope, receive, send)

    async def handle(self, scope: Any, receive: Any, send: Any) -> None:
        """That of Django 6.1, which has no method for what differs: its signals, its task and its last thread."""
        try:
            body = await self.read_body(receive)
        except RequestAborted:
            return
        with closing(body):
            set_script_prefix(get_script_prefix(scope))
            if not (_is_clean() and _only_cleans(signals.request_started, type(self))):
                await signals.request_started.asend(sender=type(self), scope=scope)
            request, refused = self.create_request(scope, body)
            if request is None:
                body.close()
                await self.send_response(cast(HttpResponse, refused), send)
                return await self._close(refused)
            response = None
            try:
                try:
                    async with Listening() as client:
                        client.create_task(self.listen_for_disconnect(receive))
                        response = await self.run_get_response(request)
                        await self.send_response(response, send)
                except* RequestAborted:
                    pass
            except BaseExceptionGroup as errors:
                if len(errors.exceptions) == 1:
                    raise errors.exceptions[0]  # noqa: B904 - as Django does
                raise
            if response is not None:
                await self._close(response)
            elif _opened_nothing(type(self)):
                self._finish()
            else:
                await signals.request_finished.asend(sender=type(self))

    async def _close(self, response: Any) -> None:
        # the first to close is the request; more are files
        if len(response._resource_closers) > 1 or not _opened_nothing(response._handler_class):
            await sync_to_async(response.close)()
        elif type(response).close is not HttpResponseBase.close:
            response.close()
        else:
            for close in response._resource_closers:
                with suppress(Exception):
                    close()
            response._resource_closers.clear()
            response.closed = True
            self._finish()

    def _finish(self) -> None:
        """What the signal does, when its receivers are known and have no connection to close."""
        close_caches()
        base.reset_urlconf(type(self))
