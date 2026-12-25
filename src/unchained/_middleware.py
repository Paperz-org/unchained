"""Django 6.2's fix for https://code.djangoproject.com/ticket/37177, for the versions before."""

from typing import Any

from django.conf import settings
from django.utils.deprecation import MiddlewareMixin
from django.utils.module_loading import import_string


def _is_sync(middleware: Any) -> bool:
    """Whether it only has sync code, which `MiddlewareMixin` alone turns into async code."""
    return (
        isinstance(middleware, type)
        and issubclass(middleware, MiddlewareMixin)
        and middleware.__call__ is MiddlewareMixin.__call__
        and middleware.__acall__ is MiddlewareMixin.__acall__
        and (hasattr(middleware, "process_request") or hasattr(middleware, "process_response"))
    )


def _has_chosen(middleware: type) -> bool:
    return any("async_capable" in vars(base) for base in middleware.__mro__ if base is not MiddlewareMixin)


def cross_in_one_trip() -> None:
    """
    Under ASGI, `MiddlewareMixin` goes to a thread and back for each step of each middleware.
    Declared as the sync code they are, Django goes through all of them in one trip.

    A middleware that sets `async_capable` itself keeps its choice.
    """
    for path in settings.MIDDLEWARE:
        middleware: Any = import_string(path)
        if _is_sync(middleware) and not _has_chosen(middleware):
            middleware.async_capable = False
