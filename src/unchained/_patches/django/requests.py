"""
A request that does not hold itself, so that it leaves the memory once it is answered.

Django (5.2 to 6.1): `AuthenticationMiddleware` gives `ASGIRequest` a user, `MessageMiddleware` gives it messages, and
`HttpRequest.upload_handlers` its handlers. Each of them has the request inside.

Why change it: Python cannot free what holds itself until its garbage collector comes. All that a request has, its
body included, stays until then: with many clients, that is most of the memory.

How: `Request`, which only the handler of unchained uses, makes the user and the messages when they are first read. The
user forgets the request once it is known, and the request lets go of its upload handlers when it is closed, which
Django does once the answer is sent.

What it changes: `request.user` and `await request.auser()` give the same object, fetched once. `request.auser` is
another function each time it is read, and `vars(request)` has no user before it is read. A request still waits for
the garbage collector when its messages were read, when `request.user` was passed on but never looked at, or when the
client left before the answer.
"""

from collections.abc import Callable
from functools import partial
from typing import Any

from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.messages.storage import default_storage
from django.core.handlers.asgi import ASGIRequest
from django.utils.functional import SimpleLazyObject


class _Once(SimpleLazyObject):  # type: ignore[type-arg]
    """
    `SimpleLazyObject`, which keeps the function that makes its object, and here the request with it.

    Once the object is made, the function is replaced by one that gives it. There is always one to call, for a thread
    that asked before the other had finished.
    """

    def _setup(self) -> None:
        lazy: Any = super()
        lazy._setup()
        made = self._wrapped
        vars(self)["_setupfunc"] = lambda: made


class _Later:
    """What a middleware gives to a request, made when it is first read."""

    def __init__(self, make: Callable[[Any], Any], is_kept: bool = True) -> None:
        self.make, self.is_kept = make, is_kept

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, request: Any, kind: type | None = None) -> Any:
        if request is None:
            return self
        if self.name not in vars(request).get("_later", ()):
            raise AttributeError(f"{type(request).__name__!r} object has no attribute {self.name!r}")
        made = self.make(request)
        # two threads may come here at once: both get the first one that is kept
        return vars(request).setdefault(self.name, made) if self.is_kept else made


def _share(request: Any, name: str, other: str) -> None:
    """
    `request.user` and `await request.auser()` fetch the same user: the second takes the one of the first.

    Unless another one logged in since, or out: what the session says of the user has changed.
    """
    known = vars(request)
    user, session, said = known.get("_found_user", (None, None, None))
    is_there = user is not None and known.get(other) is user and request.session is session
    if name not in known and is_there and _said(session) == said:
        known[name] = user


def _found(request: Any, user: Any) -> Any:
    vars(request)["_found_user"] = user, request.session, _said(request.session)
    return user


def _said(session: Any) -> list[Any]:
    return [session.get(key) for key in (SESSION_KEY, BACKEND_SESSION_KEY, HASH_SESSION_KEY)]


def _get_user(request: Any) -> Any:
    from django.contrib.auth.middleware import get_user  # needs the apps

    _share(request, "_cached_user", "_acached_user")
    if "_cached_user" in vars(request):
        return get_user(request)
    return _found(request, get_user(request))


async def _aget_user(request: Any) -> Any:
    from django.contrib.auth.middleware import auser

    _share(request, "_acached_user", "_cached_user")
    if "_acached_user" in vars(request):
        return await auser(request)
    return _found(request, await auser(request))


def _user(request: Any) -> Any:
    return _Once(partial(_get_user, request))


def _auser(request: Any) -> Any:
    return partial(_aget_user, request)


class Request(ASGIRequest):
    """The request of Django, with what its middleware gives made later: see the module."""

    user: Any = _Later(_user)
    auser: Any = _Later(_auser, is_kept=False)
    _messages: Any = _Later(lambda request: default_storage(request))

    def close(self) -> None:
        """
        `HttpRequest.close`, which closes the files that were sent. The upload handlers are done too, and have the
        request inside: here it lets go of them. They are not changed, as they may belong to the view.
        """
        super().close()
        vars(self).pop("_upload_handlers", None)


def gives(request: Any, *names: str) -> bool:
    """Tell a request what it has, when it is one that can make it later."""
    if not isinstance(request, Request):
        return False
    vars(request)["_later"] = (*vars(request).get("_later", ()), *names)
    return True


def was_read(request: Any, name: str) -> bool:
    return name in vars(request) or name not in vars(request).get("_later", ())


def has_django_user(request: Any) -> bool:
    """Whether `request.user` is the one that Django's middleware gives, and no one else's."""
    if not isinstance(request, Request):
        return False
    return isinstance(vars(request).get("user"), _Once) or not was_read(request, "user")
