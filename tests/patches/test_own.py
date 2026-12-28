"""What another package or the project changed is known, and is called."""

import functools
from importlib import import_module
from inspect import getattr_static
from typing import Any

import pytest
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import User
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.backends import cache, cached_db, db, file, signed_cookies
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.handlers.asgi import ASGIHandler
from django.http import HttpResponse, JsonResponse
from django.http.response import HttpResponseBase
from django.middleware.common import CommonMiddleware
from django.middleware.csrf import CsrfViewMiddleware
from django.middleware.security import SecurityMiddleware
from django.urls import URLPattern
from django.utils.functional import cached_property
from django.views.decorators.debug import sensitive_variables

from unchained import _patches
from unchained._patches import own
from unchained._patches.own import Unchanged, is_own, is_own_class

pytestmark = pytest.mark.patches

OURS = ("django.http", "django.settings", "django.urls", "django.uploads", "django.streaming", "uvicorn")


def wrapper(function: Any) -> Any:
    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        return function(*args, **kwargs)

    return wrapped


class Proxy:
    """As those of `wrapt`, which tools that measure use: it says that it is what it wraps."""

    def __init__(self, wrapped: Any) -> None:
        self.__wrapped__ = wrapped

    @property  # type: ignore[misc]
    def __class__(self) -> Any:
        return type(self.__wrapped__)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__wrapped__, name)

    def __eq__(self, other: object) -> bool:
        return bool(self.__wrapped__ == other)

    def __hash__(self) -> int:
        return hash(self.__wrapped__)

    def __get__(self, one: Any, kind: Any = None) -> Any:
        return Proxy(self.__wrapped__.__get__(one, kind))

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.__wrapped__(*args, **kwargs)


def found(path: str) -> tuple[Any, str]:
    """The module or the class that has something, and its name there."""
    before, _, name = path.rpartition(".")
    try:
        return import_module(before), name
    except ModuleNotFoundError:
        module, _, kind = before.rpartition(".")
        return getattr(import_module(module), kind), name


REPLACED = [
    (patch.module, path)
    for patch in (*_patches.OPTIONAL, _patches.SERVER)
    if patch.module in OURS
    for path in patch.replaces
    if not path.endswith("_re")  # not a function: its search is asked through ours
]


@pytest.mark.parametrize("wrap", [wrapper, Proxy])
@pytest.mark.parametrize(("module", "path"), REPLACED)
def test_what_another_package_put_first_stays(
    monkeypatch: pytest.MonkeyPatch, module: str, path: str, wrap: Any
) -> None:
    for name, other in REPLACED:
        if name == module:  # they are applied together
            owner, attribute = found(other)
            monkeypatch.setattr(owner, attribute, getattr(owner, attribute))
    if module == "django.http":
        responses: Any = import_module("django.http.response")
        monkeypatch.setattr(responses, "_charset_from_content_type_re", responses._charset_from_content_type_re)
    owner, attribute = found(path)
    theirs = wrap(vars(owner).get(attribute) or getattr(owner, attribute))
    monkeypatch.setattr(owner, attribute, theirs)
    import_module(f"unchained._patches.{module}").apply()
    assert vars(owner)[attribute] is theirs


class Mine(HttpResponse):
    def items(self) -> Any:
        return []


def on_one() -> HttpResponse:
    response = HttpResponse()
    vars(response)["items"] = list
    return response


def test_an_object_that_was_changed() -> None:
    usual = Unchanged(HttpResponseBase, "items")
    for _ in range(2):  # what is known of the classes is kept
        assert [usual.of(one) for one in (HttpResponse(), JsonResponse({}), Mine(), on_one())] == [
            *(True, True),
            *(False, False),
        ]


@pytest.mark.parametrize("wrap", [wrapper, Proxy])
def test_a_class_that_was_changed(monkeypatch: pytest.MonkeyPatch, wrap: Any) -> None:
    usual = Unchanged(HttpResponseBase, "items")
    assert usual.of(HttpResponse())
    with monkeypatch.context() as patch:
        patch.setattr(HttpResponseBase, "items", wrap(HttpResponseBase.items))
        assert not usual.of(HttpResponse())
        assert not Unchanged(HttpResponseBase, "items").of(HttpResponse())
    assert usual.of(HttpResponse())


def test_what_holds_a_function() -> None:
    def mine(*_: Any) -> None: ...

    django: Any = URLPattern.resolve
    for hold in (lambda one: one, classmethod, staticmethod, property, cached_property, functools.cached_property):
        assert is_own(hold(django))
        assert not is_own(hold(mine))
        assert is_own_class(type("Of", (), {"one": hold(django), "__module__": "django.of"}))
        assert not is_own_class(type("Of", (), {"one": hold(mine), "__module__": "django.of"}))
    assert not is_own(Proxy(django))
    assert not is_own(Proxy(HttpResponse().close))
    assert not is_own(wrapper(django))


def test_a_class_is_read_while_another_thread_keeps_something_in_it() -> None:
    class Base:
        def one(self) -> None: ...

        def two(self) -> None: ...

    class Kind(Base):
        def three(self) -> None: ...

    seen = list[Any]()
    real = getattr_static

    def adding(kind: Any, name: str, *default: Any) -> Any:
        seen.append(name)
        setattr(Base, f"new_{len(seen)}", 1)
        return real(kind, name, *default)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(own, "getattr_static", adding)
        patched.setattr(own, "is_own", lambda _: True)
        assert own.keeps(Kind, Base)
    assert seen == ["one", "two"]


def test_a_method_that_only_python_gives_can_be_added() -> None:
    class Held:
        __module__ = "ninja.schema"

    def made(cls: Any) -> Any:
        return object.__new__(cls)

    own.replace(Held, "__new__", made)
    assert vars(Held)["__new__"] is made

    def other(cls: Any) -> Any:
        return object.__new__(cls)

    own.replace(Held, "__new__", other)  # `made` is not of a library
    assert vars(Held)["__new__"] is made


def theirs(self: Any) -> None:
    pass


class Closes(HttpResponse):
    def close(self) -> None:
        super().close()


OWN = [
    *(HttpResponse.close, HttpResponse().close, Mine().close, ASGIHandler.handle, ModelBackend.get_user, User.is_staff),
    *(vars(HttpResponse)["content"], sensitive_variables("a")(ModelBackend.get_user), True, None, "a"),
]
NOT_OWN = [
    *(theirs, wrapper(HttpResponse.close), Closes.close, Closes().close, sensitive_variables("a")(theirs)),
    *(Proxy(HttpResponse.close), Proxy(HttpResponse().close), Proxy(vars(HttpResponse)["content"])),
    *(property(theirs), property(wrapper(HttpResponse.close)), cached_property(theirs), classmethod(theirs)),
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
