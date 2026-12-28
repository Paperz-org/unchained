"""Whose code it is: a library's, or that of someone who changed it."""

import functools
from collections.abc import Callable
from typing import Any

import pytest
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import User
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.backends import cache, cached_db, db, file, signed_cookies
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.handlers.asgi import ASGIHandler
from django.http import HttpResponse
from django.middleware.common import CommonMiddleware
from django.middleware.csrf import CsrfViewMiddleware
from django.middleware.security import SecurityMiddleware
from django.utils.functional import cached_property
from django.views.decorators.debug import sensitive_variables

from unchained._patches.own import is_own, is_own_class


class Proxy:
    """As those of wrapt: it answers as what it wraps, even for its class."""

    def __init__(self, wrapped: Any) -> None:
        vars(self)["wrapped"] = wrapped

    __class__: Any = property(lambda self: type(vars(self)["wrapped"]))

    def __getattr__(self, name: str) -> Any:
        return getattr(vars(self)["wrapped"], name)

    def __call__(self, *args: Any) -> Any:
        return vars(self)["wrapped"](*args)


def wrapped(function: Callable[..., Any]) -> Any:
    return functools.wraps(function)(lambda *args: function(*args))


def theirs(self: Any) -> None:
    pass


class Mine(HttpResponse):
    pass


class Closes(HttpResponse):
    def close(self) -> None:
        super().close()


OWN = [
    *(HttpResponse.close, HttpResponse().close, Mine().close, ASGIHandler.handle, ModelBackend.get_user, User.is_staff),
    *(vars(HttpResponse)["content"], sensitive_variables("a")(ModelBackend.get_user), True, None, "a"),
]
NOT_OWN = [
    *(theirs, wrapped(HttpResponse.close), Closes.close, Closes().close, sensitive_variables("a")(theirs)),
    *(Proxy(HttpResponse.close), Proxy(HttpResponse().close), Proxy(vars(HttpResponse)["content"])),
    *(property(theirs), property(wrapped(HttpResponse.close)), cached_property(theirs), classmethod(theirs)),
    *(functools.cached_property(theirs), functools.partial(HttpResponse.close), open, print),
]


@pytest.mark.parametrize("thing", OWN, ids=lambda one: type(one).__name__)
def test_that_of_a_library(thing: Any) -> None:
    assert is_own(thing)


@pytest.mark.parametrize("thing", NOT_OWN, ids=lambda one: type(one).__name__)
def test_that_of_someone_else(thing: Any) -> None:
    assert not is_own(thing)


ENGINES: list[Any] = [cache, cached_db, db, file, signed_cookies]
CLASSES: list[Any] = [
    *(SecurityMiddleware, SessionMiddleware, CommonMiddleware, CsrfViewMiddleware, MessageMiddleware, ModelBackend),
    *(one.SessionStore for one in ENGINES),
]


@pytest.mark.parametrize("kind", CLASSES, ids=lambda one: one.__module__)
def test_classes(kind: Any) -> None:
    assert is_own_class(kind)
    assert not is_own_class(type("Same", (kind,), {"__module__": "shop", "added": theirs}))
    assert not is_own_class(type("Changed", (kind,), {"__module__": "django.somewhere", "added": theirs}))
    assert not is_own_class(type("Wrapped", (kind,), {"__module__": "django.somewhere", "added": Proxy(theirs)}))
