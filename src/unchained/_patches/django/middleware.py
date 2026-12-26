"""
The middleware of Django, without a thread for what cannot block.

Django 5.2 to 6.1 go to a thread for each step of each one. https://code.djangoproject.com/ticket/37177
"""

from collections.abc import Callable
from functools import partial
from inspect import iscoroutine
from typing import Any

from asgiref.sync import markcoroutinefunction, sync_to_async
from django.conf import settings
from django.contrib.messages.storage import default_storage
from django.core.handlers.exception import response_for_exception
from django.utils.deprecation import MiddlewareMixin
from django.utils.functional import SimpleLazyObject, empty
from django.utils.module_loading import import_string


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


def loader(paths: list[str]) -> Callable[[str], Any]:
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
