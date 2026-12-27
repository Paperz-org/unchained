"""
Middleware that says it never waits is run on the event loop. Any can, with `blocks = False`.

Django 5.2 to 6.1 go to a thread for each step of each one, then 6.2 for all of them at once.
https://code.djangoproject.com/ticket/37177
"""

from collections.abc import Callable
from functools import partial
from inspect import iscoroutine, iscoroutinefunction, isfunction
from typing import TYPE_CHECKING, Any

from asgiref.sync import sync_to_async
from django import VERSION
from django.conf import settings
from django.contrib.messages.storage import default_storage
from django.core.handlers.exception import response_for_exception
from django.utils.functional import SimpleLazyObject, empty
from django.utils.module_loading import import_string

if TYPE_CHECKING or VERSION < (6, 2):
    from django.utils.deprecation import MiddlewareMixin
else:
    from django.middleware import MiddlewareMixin


class Direct:
    """
    In front of a middleware that has `blocks`: its steps are run without a thread.

    Those that follow each other are run by the first of them, in a loop: the result is that of
    Django, where each calls the next one.
    """

    async_capable = True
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
        step = ask, answer, getattr(self, "blocks", None) or None
        for name in ("process_view", "process_template_response"):
            # Django runs those that are not async in a thread
            if (hook := getattr(self, name, None)) and not iscoroutinefunction(hook):
                setattr(self, name, _as_async(hook))
        if isinstance(following, Direct):
            self.steps, self.after = (step, *following.steps), following.after
        else:
            self.steps, self.after = (step,), get_response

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


def _as_async(hook: Any) -> Any:
    async def called(*args: Any, **kwargs: Any) -> Any:
        return hook(*args, **kwargs)

    return called


def _failed(request: Any, error: Exception) -> Any:
    return sync_to_async(response_for_exception, thread_sensitive=False)(request, error)


# What those of Django and whitenoise would say of themselves


class Never:
    blocks = False


class Session:
    def blocks(self, request: Any) -> bool:
        """Before `process_response`, which may save it."""
        session = getattr(request, "session", None)
        return bool(settings.SESSION_SAVE_EVERY_REQUEST or getattr(session, "modified", True))


class Messages:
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


class Csrf(Never):
    async def process_view(self, request: Any, view: Any, args: Any, kwargs: Any) -> Any:
        middleware: Any = super()
        check = middleware.process_view
        if getattr(view, "csrf_exempt", False) or request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            return check(request, view, args, kwargs)
        return await sync_to_async(check)(request, view, args, kwargs)  # reads the form


class WhiteNoise(Never, MiddlewareMixin):
    """Its files were found when the app started: only one that is sent needs a thread."""

    sync_capable = False
    files: dict[str, Any]
    serve: Any

    def __init__(self, get_response: Any) -> None:
        super().__init__(get_response)
        self.get_response = get_response  # whitenoise's own `__init__` was given none

    def process_request(self, request: Any) -> Any:
        file = self.files.get(request.path_info)
        return sync_to_async(self.serve)(file, request) if file else None


def _said_for_others() -> dict[str, type]:
    found: dict[str, type] = {
        "django.middleware.security.SecurityMiddleware": Never,
        "django.contrib.sessions.middleware.SessionMiddleware": Session,
        "django.middleware.common.CommonMiddleware": Never,
        "django.contrib.auth.middleware.AuthenticationMiddleware": Never,
        "django.contrib.messages.middleware.MessageMiddleware": Messages,
        "django.middleware.clickjacking.XFrameOptionsMiddleware": Never,
    }
    if not settings.CSRF_USE_SESSIONS:
        found["django.middleware.csrf.CsrfViewMiddleware"] = Csrf
    if not getattr(settings, "WHITENOISE_AUTOREFRESH", settings.DEBUG):  # else it looks for the file at each request
        found["whitenoise.middleware.WhiteNoiseMiddleware"] = WhiteNoise
    return found


def _has_steps_only(middleware: Any) -> bool:
    """Whether `MiddlewareMixin` alone calls the next one, so that its steps can be run in another way."""
    return (
        isinstance(middleware, type)
        and issubclass(middleware, MiddlewareMixin)
        and all(getattr(middleware, name) is getattr(MiddlewareMixin, name) for name in ("__call__", "__acall__"))
    )


def _is_sync(middleware: Any) -> bool:
    """Whether it only has sync code, which `MiddlewareMixin` alone turns into async code."""
    return (
        _has_steps_only(middleware)
        and (hasattr(middleware, "process_request") or hasattr(middleware, "process_response"))
        # one that sets it keeps its choice
        and not any("async_capable" in vars(kind) for kind in middleware.__mro__ if kind is not MiddlewareMixin)
    )


def _direct(middleware: Any, said: type | None) -> Any:
    """The same without a thread, or None when it does not say that it can be."""
    kind = type(middleware.__name__, (said, middleware), {}) if said else middleware
    blocks = getattr(kind, "blocks", None)
    if (blocks is False or isfunction(blocks)) and _has_steps_only(kind):
        return type(middleware.__name__, (Direct, kind), {})
    return None


def loader(paths: list[str]) -> Callable[[str], Any]:
    """
    How to import the middleware. When none needs a thread, there is none. Otherwise all
    the sync ones are given to Django as such: it goes through them in one trip.
    """
    said = _said_for_others()
    direct = {path: _direct(import_string(path), said.get(path)) for path in paths}
    others = [import_string(path) for path in paths if not direct[path]]
    if any(_is_sync(other) or not getattr(other, "async_capable", False) for other in others):

        def load(path: str) -> Any:
            middleware = import_string(path)
            return (lambda get_response: middleware(get_response)) if _is_sync(middleware) else middleware
    else:

        def load(path: str) -> Any:
            return direct[path] or import_string(path)

    return load
