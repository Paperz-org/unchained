"""
Django's ASGI handler, going to a thread only for what can block.

What Django does (5.2 to 6.1): `ASGIHandler.handle` sends the signals `request_started` and `request_finished` with
`asend`, and calls `response.close` with `sync_to_async`. Each goes to a thread, to clean the database connections of a
request that often opened none.

The problem: a thread and two or three trips to it, for an answer that needs no thread at all.

Ours: `Handler` inherits from Django's, for `Unchained` alone. It makes the same calls in the same order, and does those
two on the event loop when all that they would run is known: the receivers are Django's own, no connection is
open, and `response.close` is Django's. `request_started` then has nothing to clean yet, and is not sent. Whatever is
not known goes to the thread, as with Django.

A tool may wrap the methods of `ASGIHandler`, to measure each request. `__call__` is Django's. `handle` and `read_body`
step aside when Django's were wrapped. The signals say that they come from `ASGIHandler`, as `handler.__class__` does.

What it changes: a view runs in the task that called the app, as in Django 6.1, and no longer in one of its own. The
language that it activates, for instance, stays for a caller which goes on in the same task. Servers have a task for
each request.
"""

from contextlib import closing
from io import BytesIO
from threading import RLock
from typing import Any, cast

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import signals
from django.core.cache import caches, close_caches
from django.core.exceptions import RequestAborted
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler, get_script_prefix
from django.db import close_old_connections, connections, reset_queries
from django.http.response import HttpResponse
from django.urls import set_script_prefix

from ..asgiref import lend_thread, request_thread, take_back
from ..own import is_own
from .listening import Listening
from .middleware import loader
from .requests import Request

base: Any = django_base  # its stubs lack what is used here

#: The receivers of Django, which never wait when no connection is open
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


def _used_nothing() -> bool:
    """Whether the thread of this request has nothing to clean."""
    thread = request_thread()
    return thread is not None and thread.is_done


def _never_waits(sender: Any) -> bool:
    """
    Whether the end of a request can be told from the event loop: all that listens is known, and has nothing to close.
    """
    return (
        _used_nothing()
        and _only_cleans(signals.request_finished, sender)
        # one never opened may be there since the app was loaded, by a server whose loop was already running
        and all(connection.connection is None for connection in connections.all(initialized_only=True))
        and all(is_own(cache.close) for cache in caches.all(initialized_only=True))
    )


_loading = RLock()


class Handler(ASGIHandler):
    request_class = Request

    #: What Django gives as the sender of its signals: receivers can ask for those of `ASGIHandler`
    __class__: Any = property(lambda self: ASGIHandler)

    def load_middleware(self, is_async: bool = False) -> None:
        """
        `BaseHandler.load_middleware`, which finds each middleware with `import_string`.

        This name is replaced meanwhile, by one that imports in the same way and gives those that can share a trip to
        the thread in another form: see `middleware.py`.
        """
        with _loading:
            imported = base.import_string
            base.import_string = loader(imported)
            try:
                super().load_middleware(is_async)
            finally:
                base.import_string = imported

    def make_view_atomic(self, view: Any) -> Any:
        """
        `BaseHandler.make_view_atomic`, which gives the view to run, within a transaction with `ATOMIC_REQUESTS`.

        Django then goes to the thread again once the response is sent, to close the connection. A sync view is in that
        thread already: it does it before it leaves. Not when the response or the session still has queries to do, which
        would open another connection.
        """
        atomic: Any = super().make_view_atomic(view)
        if base.iscoroutinefunction(atomic) or (thread := request_thread()) is None:
            return atomic

        def tidied(request: Any, *args: Any, **values: Any) -> Any:
            response = atomic(request, *args, **values)
            modified = getattr(getattr(request, "session", None), "modified", False)
            if not getattr(response, "streaming", True) and not hasattr(response, "render") and not modified:
                thread.tidy()
            return response

        return tidied

    async def read_body(self, receive: Any) -> Any:
        """
        `ASGIHandler.read_body`, which writes any body in a `SpooledTemporaryFile`.

        That file goes to the disk past `FILE_UPLOAD_MAX_MEMORY_SIZE`: only a body of that size needs it. A smaller one
        stays in memory, as it would there. A larger one is given to Django from its first byte.
        """
        if not is_own(ASGIHandler.read_body):
            return await super().read_body(receive)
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

    async def handle(self, scope: Any, receive: Any, send: Any) -> None:
        """
        `ASGIHandler.handle`, with a thread that is kept. Django's own, or what a tool made of it, when it is wrapped.
        """
        thread = lend_thread()
        try:
            if is_own(ASGIHandler.handle):
                await self._handle(scope, receive, send)
            else:
                await super().handle(scope, receive, send)
        finally:
            if thread:
                take_back(thread)

    async def _handle(self, scope: Any, receive: Any, send: Any) -> None:
        """
        `ASGIHandler.handle` of Django 6.1, line by line.

        A copy, because Django has no method for what differs: who listens to the client, and the two signals.
        `tests/patches/test_copies.py` fails when a version of Django changes it.
        """
        try:
            body = await self.read_body(receive)
        except RequestAborted:
            return
        with closing(body):
            set_script_prefix(get_script_prefix(scope))
            if not (_used_nothing() and _only_cleans(signals.request_started, self.__class__)):
                await signals.request_started.asend(sender=self.__class__, scope=scope)
            request, refused = self.create_request(scope, body)
            if request is None:
                body.close()
                await self.send_response(cast(HttpResponse, refused), send)
                return await self._close(refused, None)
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
                await self._close(response, request)
            elif _never_waits(self.__class__):
                signals.request_finished.send(sender=self.__class__)
            else:
                await signals.request_finished.asend(sender=self.__class__)

    async def _close(self, response: Any, request: Any) -> None:
        """`response.close()`, which closes the request and the files of the response, then sends `request_finished`."""
        if (
            _never_waits(response._handler_class)
            and is_own(response.close)
            and all(close == getattr(request, "close", None) and is_own(close) for close in response._resource_closers)
        ):
            response.close()
        else:
            await sync_to_async(response.close)()
