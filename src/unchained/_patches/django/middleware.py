"""
Middleware made of `process_request` and `process_response`: the steps that follow each other are run together.

What Django does (5.2 to 6.1): `MiddlewareMixin.__acall__` goes to the thread for `process_request`, and again for
`process_response`, for each middleware of an async stack. https://code.djangoproject.com/ticket/37177

The problem: twelve trips for the default middleware, of which none has anything to wait for in most requests.

Ours: `Steps` stands for the middleware that follow each other, and runs their steps in the same order. It stays on the
event loop as long as a step never waits, then goes to the thread, once, for the first that may and all those after it.
That is one trip on the way in and one on the way out at most, and none for the default middleware.

A step never waits when it is known not to: it is in the list below and still Django's own code, or its class says so
with `unchained_blocks`. Any other is run in the thread.

What it does not change: middleware with a `__call__` of their own, and all those around one that only has sync code.
Django gives them to the thread together, view included. A task that an async view starts there, and that outlives the
request, can't use `sync_to_async`: "CurrentThreadExecutor already quit". This is a limit of asgiref, with Django alone
too.
"""

from collections.abc import Callable
from functools import lru_cache
from importlib import import_module
from inspect import iscoroutine, isfunction
from types import MethodType
from typing import TYPE_CHECKING, Any, NamedTuple

from asgiref.sync import markcoroutinefunction, sync_to_async
from django import VERSION
from django.conf import settings
from django.core.handlers import base as django_base
from django.core.handlers.exception import response_for_exception
from django.utils.module_loading import import_string

from ..own import is_own_class
from .requests import gives, was_read

if TYPE_CHECKING or VERSION < (6, 2):
    from django.utils.deprecation import MiddlewareMixin
else:
    from django.middleware import MiddlewareMixin

base: Any = django_base  # its stubs lack what is used here
#: What Django asks to know whether a middleware is async
iscoroutinefunction = base.iscoroutinefunction

#: What a middleware has to say that its steps never wait. A name that no other package has by chance
SAYS = "unchained_blocks"


class Step(NamedTuple):
    """A middleware, as it is seen here."""

    ask: Any
    answer: Any
    #: whether `ask` may wait
    asks_in_thread: bool
    #: whether `answer` may wait, or what tells it for a request
    blocks: Any


class _Passage:
    """A request on its way through the steps."""

    def __init__(self, steps: tuple[Step, ...], request: Any) -> None:
        self.steps, self.request = steps, request
        #: how many steps have been asked, and are still to answer
        self.passed = 0
        self.response: Any = None

    def go_in(self, in_thread: bool = False) -> bool:
        """Ask each step, until one gives a response. False when the next one needs the thread."""
        for step in self.steps[self.passed :]:
            if step.ask:
                if step.asks_in_thread and not in_thread:
                    return False
                self.passed += 1
                if response := step.ask(self.request):
                    self.response = response
                    break
            else:
                self.passed += 1
        return True

    def go_out(self, in_thread: bool = False) -> bool:
        """Give the response to each step that was asked, the last one first. False when the next needs the thread."""
        while self.passed:
            step = self.steps[self.passed - 1]
            self.passed -= 1  # first: one that fails is not asked again
            if step.answer:
                if not in_thread and step.blocks and (step.blocks is True or step.blocks(self.request)):
                    self.passed += 1
                    return False
                self.response = step.answer(self.request, self.response)
        return True


class Steps:
    """
    Middleware that follow each other, in place of the first of them. The result is that of Django, where each calls
    the next one: those between a step that answers, or fails, and the view are not asked, and the others answer.
    """

    #: these ones, then what comes next
    steps: tuple[Step, ...]
    after: Any

    def __init__(self, middleware: Any, get_response: Any) -> None:
        itself: Any = self
        markcoroutinefunction(itself)
        is_known = _says(type(middleware))
        ask, answer = getattr(middleware, "process_request", None), getattr(middleware, "process_response", None)
        step = Step(ask, answer, not is_known, getattr(middleware, SAYS) if is_known else True)
        # Django puts each in a function that turns errors into responses
        following = getattr(get_response, "__wrapped__", None)
        if isinstance(following, Steps):
            self.steps, self.after = (step, *following.steps), following.after
        else:
            self.steps, self.after = (step,), get_response
        for name in ("process_view", "process_template_response", "process_exception"):
            if hook := getattr(middleware, name, None):
                # Django runs those that are not async in the thread; the last one is always there
                is_run_here = is_known and name != "process_exception" and not iscoroutinefunction(hook)
                setattr(self, name, _as_async(middleware, hook) if is_run_here else hook)

    async def __call__(self, request: Any) -> Any:
        passage = _Passage(self.steps, request)
        try:
            if not passage.go_in():
                await sync_to_async(passage.go_in)(True)
            if iscoroutine(passage.response):
                passage.response = await passage.response
            if passage.response is None:
                passage.response = await self.after(request)
        except Exception as error:  # noqa: BLE001 - as Django does
            passage.response = await _failed(request, error)
            passage.passed -= 1  # its own answer is not asked for
        while passage.passed:
            try:
                if not passage.go_out():
                    await sync_to_async(passage.go_out)(True)
            except Exception as error:  # noqa: BLE001
                passage.response = await _failed(request, error)
        return passage.response


def _as_async(middleware: Any, hook: Any) -> Any:
    """A method, since Django looks for the name of its middleware."""

    async def called(_: Any, *args: Any, **kwargs: Any) -> Any:
        return hook(*args, **kwargs)

    return MethodType(called, middleware)


def _failed(request: Any, error: Exception) -> Any:
    return sync_to_async(response_for_exception, thread_sensitive=False)(request, error)


# What those of Django and whitenoise would say of themselves


class Never:
    unchained_blocks = False


class Authentication(Never):
    def process_request(self, request: Any) -> None:
        if not (hasattr(request, "session") and gives(request, "user", "auser")):
            middleware: Any = super()
            middleware.process_request(request)


class Session:
    def unchained_blocks(self, request: Any) -> bool:
        """Before `process_response`, which may save it."""
        session = getattr(request, "session", None)
        return bool(settings.SESSION_SAVE_EVERY_REQUEST or getattr(session, "modified", True))


class Messages:
    """Makes the messages of a request when they are first used."""

    def process_request(self, request: Any) -> None:
        if not (hasattr(request, "session") and gives(request, "_messages")):
            middleware: Any = super()
            middleware.process_request(request)

    def process_response(self, request: Any, response: Any) -> Any:
        if not was_read(request, "_messages"):
            return response
        middleware: Any = super()
        return middleware.process_response(request, response)

    def unchained_blocks(self, request: Any) -> bool:
        if not was_read(request, "_messages"):
            return False
        messages = getattr(request, "_messages", None)
        return bool(getattr(messages, "used", True) or getattr(messages, "added_new", True))


class Csrf(Never):
    async def process_view(self, request: Any, view: Any, args: Any, kwargs: Any) -> Any:
        middleware: Any = super()
        check = middleware.process_view
        if getattr(view, "csrf_exempt", False) or request.method in ("GET", "HEAD", "OPTIONS", "TRACE"):
            return check(request, view, args, kwargs)
        return await sync_to_async(check)(request, view, args, kwargs)  # reads the form


class WhiteNoise(Never, MiddlewareMixin):
    """Its files were found when the app started: only one that is sent needs a thread."""

    files: dict[str, Any]
    serve: Any

    def __init__(self, get_response: Any) -> None:
        super().__init__(get_response)
        self.get_response = get_response  # whitenoise's own `__init__` was given none

    def process_request(self, request: Any) -> Any:
        file = self.files.get(request.path_info)
        return sync_to_async(self.serve)(file, request) if file else None


def _known() -> dict[str, type]:
    """
    Those that never wait, by their path, with the settings of this project.

    A session or a storage of messages is part of its middleware: one that is not Django's may wait for anything.
    """
    found: dict[str, type] = {
        "django.middleware.security.SecurityMiddleware": Never,
        "django.middleware.common.CommonMiddleware": Never,
        "django.contrib.auth.middleware.AuthenticationMiddleware": Authentication,
        "django.middleware.clickjacking.XFrameOptionsMiddleware": Never,
    }
    if is_own_class(import_module(settings.SESSION_ENGINE).SessionStore):
        found["django.contrib.sessions.middleware.SessionMiddleware"] = Session
    if is_own_class(import_string(settings.MESSAGE_STORAGE)):
        found["django.contrib.messages.middleware.MessageMiddleware"] = Messages
    if not settings.CSRF_USE_SESSIONS:
        found["django.middleware.csrf.CsrfViewMiddleware"] = Csrf
    if not getattr(settings, "WHITENOISE_AUTOREFRESH", settings.DEBUG):  # else it looks for the file at each request
        found["whitenoise.middleware.WhiteNoiseMiddleware"] = WhiteNoise
    return found


def _says(middleware: type) -> bool:
    """Whether the class itself, not one it inherits from, says when it waits: a subclass may do more."""
    said = vars(middleware).get(SAYS)
    return said is False or isfunction(said)


def _has_steps_only(middleware: type) -> bool:
    """Whether `MiddlewareMixin` alone calls the next one, so that its steps can be run in another way."""
    return (
        issubclass(middleware, MiddlewareMixin)
        and all(getattr(middleware, name) is getattr(MiddlewareMixin, name) for name in ("__call__", "__acall__"))
        and not any(
            iscoroutinefunction(getattr(middleware, f"process_{name}", None)) for name in ("request", "response")
        )
    )


@lru_cache(maxsize=256)
def _completed(middleware: type, known: type) -> type:
    """The class of Django, with what it would say of itself."""
    return type(middleware.__name__, (known, middleware), {SAYS: getattr(known, SAYS)})


def _grouped(middleware: Any, known: type | None) -> Any:
    """What Django is given in place of a middleware: `Steps` below async code, and the middleware itself otherwise."""
    kind = middleware
    if known and isinstance(middleware, type) and is_own_class(middleware, "whitenoise"):
        kind = _completed(middleware, known)
    if not isinstance(kind, type) or not _has_steps_only(kind):
        return middleware
    if not (_says(kind) or getattr(kind, "async_capable", False)):  # Django keeps it out of async code
        return middleware

    def made(get_response: Any) -> Any:
        if iscoroutinefunction(get_response):
            return Steps(kind(get_response), get_response)
        return middleware(get_response)

    vars(made).update(async_capable=True, sync_capable=getattr(middleware, "sync_capable", True))
    return made


def loader(imported: Callable[[str], Any]) -> Callable[[str], Any]:
    """`import_string`, for the middleware. `imported` is the one that was there, which a tool may have replaced."""
    known = _known()
    return lambda path: _grouped(imported(path), known.get(path))
