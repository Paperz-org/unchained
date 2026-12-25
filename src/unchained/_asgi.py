"""
Django's ASGI handler, going to a thread only for what can block.

Django 5.2 to 6.1 go there for each step of each middleware, and to clean the database
connections of requests that opened none. https://code.djangoproject.com/ticket/37177
"""

from collections.abc import Awaitable, Callable
from threading import RLock
from types import FunctionType, SimpleNamespace
from typing import Any

from asgiref.sync import AsyncToSync, SyncToAsync, markcoroutinefunction, sync_to_async
from django.conf import settings
from django.core import signals
from django.core.cache import close_caches
from django.core.handlers import base as django_base
from django.core.handlers.asgi import ASGIHandler
from django.db import close_old_connections, connections, reset_queries
from django.utils.deprecation import MiddlewareMixin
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
    def blocks(self, request: Any) -> bool:
        messages = getattr(request, "_messages", None)
        return bool(getattr(messages, "used", True) or getattr(messages, "added_new", True))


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


def _no_thread_yet() -> bool:
    """Whether the request has run no sync code. Its thread has its connections, and is not shared."""
    context = SyncToAsync.thread_sensitive_context.get(None)
    return (
        context is not None
        and context not in SyncToAsync.context_to_thread_executor
        and getattr(AsyncToSync.executors, "current", None) is None
    )


async def _started(sender: Any, **named: Any) -> Any:
    if _no_thread_yet() and _only_cleans(signals.request_started, sender):
        return []
    return await signals.request_started.asend(sender=sender, **named)


def _closing(close: Any) -> Callable[[], Awaitable[None]]:
    response = close.__self__

    async def closed() -> None:
        if (
            _no_thread_yet()
            and len(response._resource_closers) <= 1  # the request; more are files
            and _only_cleans(signals.request_finished, response._handler_class)
            and not connections.all(initialized_only=True)
        ):
            close()
        else:
            await sync_to_async(close)()

    return closed


def _with(function: Any, **names: Any) -> Any:
    """`function`, with other globals: Django's code, not a copy of it."""
    return FunctionType(function.__code__, {**function.__globals__, **names}, function.__name__, function.__defaults__)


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

    handle = _with(
        ASGIHandler.handle,
        sync_to_async=_closing,
        signals=SimpleNamespace(
            request_started=SimpleNamespace(asend=_started), request_finished=signals.request_finished
        ),
    )
