"""
A request that does not hold itself, so that it leaves the memory once it is answered.

Django gives it a user, messages and upload handlers that have the request inside. All that it holds, its body
included, then stays until the garbage collector comes: with many clients, that is most of the memory.
"""

import weakref
from collections.abc import Callable
from functools import partial
from typing import Any

from django.contrib.messages.storage import default_storage
from django.core.handlers.asgi import ASGIRequest
from django.utils.functional import SimpleLazyObject


class _Once(SimpleLazyObject):  # type: ignore[type-arg]
    """Forgets how it was made once it is."""

    def _setup(self) -> None:
        lazy: Any = super()
        lazy._setup()
        vars(self)["_setupfunc"] = None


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
        if self.is_kept:
            vars(request)[self.name] = made
        return made


def _user(request: Any) -> Any:
    from django.contrib.auth.middleware import get_user  # needs the apps

    return _Once(partial(get_user, request))


def _auser(request: Any) -> Any:
    from django.contrib.auth.middleware import auser

    return partial(auser, request)


class Request(ASGIRequest):
    user: Any = _Later(_user)
    auser: Any = _Later(_auser, is_kept=False)
    _messages: Any = _Later(lambda request: default_storage(request))

    def parse_file_upload(self, META: Any, post_data: Any) -> Any:
        try:
            return super().parse_file_upload(META, post_data)
        finally:
            for handler in self.upload_handlers:
                if handler.request is self:
                    handler.request = weakref.proxy(self)


def gives(request: Any, *names: str) -> bool:
    """Tell a request what it has, when it is one that can make it later."""
    if not isinstance(request, Request):
        return False
    vars(request)["_later"] = (*vars(request).get("_later", ()), *names)
    return True


def was_read(request: Any, name: str) -> bool:
    return name in vars(request) or name not in vars(request).get("_later", ())
