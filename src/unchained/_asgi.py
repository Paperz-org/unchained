"""
Django's ASGI handler, going to a thread only for what can block.

Django 5.2 to 6.1 go there for each step of each middleware, and to clean the database
connections of requests that opened none. https://code.djangoproject.com/ticket/37177
"""

import asyncio
import builtins
import os
import sys
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache, partial
from inspect import iscoroutine
from io import BytesIO
from threading import RLock
from types import FunctionType, SimpleNamespace
from typing import Any, Self
from weakref import WeakKeyDictionary

from asgiref.sync import AsyncToSync, SyncToAsync, ThreadSensitiveContext, markcoroutinefunction, sync_to_async
from django.conf import settings
from django.contrib.messages.storage import default_storage
from django.core import signals
from django.core.cache import close_caches
from django.core.exceptions import RequestAborted
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler
from django.core.handlers.exception import response_for_exception
from django.db import close_old_connections, connections, reset_queries
from django.http import request as django_request
from django.http import response as django_response
from django.http.response import HttpResponseBase, ResponseHeaders
from django.utils.deprecation import MiddlewareMixin
from django.utils.functional import SimpleLazyObject, empty
from django.utils.module_loading import import_string

base: Any = django_base  # its stubs lack what is used here

# the same few texts for each request

_convert: Any = ResponseHeaders._convert_to_charset
_converted = lru_cache(1024)(partial(_convert, None))


def _convert_to_charset(self: Any, value: Any, charset: str, mime_encode: bool = False) -> Any:
    if type(value) is str and len(value) < 100:
        return _converted(value, charset, mime_encode)
    return _convert(self, value, charset, mime_encode)


_headers: Any = ResponseHeaders
_headers._convert_to_charset = _convert_to_charset

# Django searches the charset of a response in its content type each time it is asked
_responses: Any = django_response
_responses._charset_from_content_type_re = SimpleNamespace(
    search=lru_cache(256)(_responses._charset_from_content_type_re.search)
)
_hosts: Any = django_request
_hosts.split_domain_port = lru_cache(256)(django_request.split_domain_port)

# middleware


class Direct:
    """
    In front of a middleware of Django: its steps are run without a thread, unless they `block`.

    Those that follow each other are run by the first of them, in a loop: the result is that of
    Django, where each calls the next one.
    """

    get_response: Any
    #: this one and those after it, then what comes next
    steps: tuple[Any, ...]
    after: Any

    def __init__(self, get_response: Any) -> None:
        middleware: Any = super()
        middleware.__init__(get_response)
        # Django puts each in a function that turns errors into responses
        following = getattr(get_response, "__wrapped__", None)
        ask, answer = getattr(self, "process_request", None), getattr(self, "process_response", None)
        blocks = None if type(self).blocks is Direct.blocks else self.blocks
        step = ask, answer, blocks
        if isinstance(following, Direct):
            self.steps, self.after = (step, *following.steps), following.after
        else:
            self.steps, self.after = (step,), get_response

    def blocks(self, request: Any) -> bool:
        """Whether `process_response` can wait for something."""
        return False

    async def __acall__(self, request: Any) -> Any:
        response, passed = None, 0
        try:
            for ask, _, _ in self.steps:
                passed += 1
                if ask and (response := ask(request)):
                    if iscoroutine(response):
                        response = await response
                    break
            else:
                response = await self.after(request)
        except Exception as error:  # noqa: BLE001 - as Django does
            response = await _failed(request, error)
            passed -= 1  # its own answer is not asked for
        for _, answer, blocks in reversed(self.steps[:passed]):
            if answer:
                try:
                    if blocks and blocks(request):
                        response = await sync_to_async(answer)(request, response)
                    else:
                        response = answer(request, response)
                except Exception as error:  # noqa: BLE001
                    response = await _failed(request, error)
        return response


def _failed(request: Any, error: Exception) -> Any:
    return sync_to_async(response_for_exception, thread_sensitive=False)(request, error)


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


class DirectWhiteNoise(Direct):
    sync_capable = False
    async_capable = True
    files: dict[str, Any]
    serve: Any

    def __init__(self, get_response: Any) -> None:
        super().__init__(get_response)
        self.get_response = get_response
        this: Any = self
        markcoroutinefunction(this)

    def process_request(self, request: Any) -> Any:
        file = self.files.get(request.path_info)
        return sync_to_async(self.serve)(file, request) if file else None

    async def __call__(self, request: Any) -> Any:
        return await self.__acall__(request)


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
        worker = _executors.get(self)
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
        worker = _executors.get(self)
        if worker is None:
            SyncToAsync.thread_sensitive_context.reset(self.token)
        elif not isinstance(worker, Worker) or not (worker.last is None or worker.last.done()):
            # one still at work, for a request that was cancelled, is left to asgiref
            asgiref: Any = super()
            await asgiref.__aexit__(None, None, None)
            return
        else:
            # what outlives the request gets a thread of its own
            del _executors[self]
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


_executors = _Executors()


_asgiref: Any = SyncToAsync
_executors.update(_asgiref.context_to_thread_executor)
_asgiref.context_to_thread_executor = _executors


def _request() -> Context | None:
    """The context of the request, unless its sync code runs elsewhere."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    return context if type(context) is Context and not getattr(AsyncToSync.executors, "current", None) else None


def _is_clean() -> bool:
    context = _request()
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


class Listening:
    """
    The `TaskGroup` in which Django answers while it waits for the client to leave.

    Its task starts the first time the answer waits for something: nothing is noticed before, with
    Django's too. Most small answers never do.
    """

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.answering: Any = asyncio.current_task()
        self.task: asyncio.Task[None] | None = None
        self.error: BaseException | None = None

    async def __aenter__(self) -> Self:
        return self

    def create_task(self, listen: Coroutine[Any, Any, None]) -> None:
        self.listen = listen
        self.start = self.loop.call_soon(self._start)

    def _start(self) -> None:
        self.task = self.loop.create_task(self.listen)
        self.task.add_done_callback(self._left)

    def _left(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) and self.answering:
            self.error = error
            self.answering.cancel()

    async def __aexit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        answering, self.answering = self.answering, None
        if self.task:
            self.task.cancel()
        else:
            self.start.cancel()
            self.listen.close()
        left = self.error if self.error and not answering.uncancel() else None
        if isinstance(error, asyncio.CancelledError):
            error = None
            if not left:
                return  # the server stops: that cancellation goes on
        if (left or error) and sys.version_info >= (3, 13) and answering.cancelling():
            # the server stops and the view went on: it comes again
            answering.uncancel()
            answering.cancel()
        if left:
            raise BaseExceptionGroup("unhandled errors in a TaskGroup", [left, *filter(None, [error])])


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
        if base.iscoroutinefunction(atomic) or (context := _request()) is None:
            return atomic

        def last(request: Any, *args: Any, **values: Any) -> Any:
            """The view, then what would be another trip once the response is sent."""
            response = atomic(request, *args, **values)
            modified = getattr(getattr(request, "session", None), "modified", False)
            if not getattr(response, "streaming", True) and not hasattr(response, "render") and not modified:
                close_old_connections()
                if isinstance(worker := _executors.get(context), Worker):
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
