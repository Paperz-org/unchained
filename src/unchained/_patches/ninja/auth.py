"""
Sync checks in async code: those of the session use the async driver, the others share a trip to the thread.

ninja makes a trip for each, where the user is fetched with another connection. An async one runs where it is, in
its turn.
"""

from collections.abc import Callable, Iterable
from enum import Enum, auto
from functools import lru_cache, partial
from itertools import groupby
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils.module_loading import import_string
from ninja.errors import AuthenticationError
from ninja.operation import AsyncOperation
from ninja.security.session import SessionAuth, SessionAuthIsStaff, SessionAuthSuperUser
from ninja.utils import is_async_callable

from ...asyncdb import run_sync
from ...asyncdb.scopes import on_threads
from ..django.requests import has_django_user

_ninja: Any = AsyncOperation._run_authentication


def _is_async(callback: Any) -> bool:
    return is_async_callable(callback) or bool(getattr(callback, "is_async", False))


class _Runs(Enum):
    ASYNC = auto()
    BRIDGED = auto()
    THREAD = auto()


_SESSION_CHECKS = SessionAuth, SessionAuthSuperUser, SessionAuthIsStaff
_FORMS = "multipart/form-data", "application/x-www-form-urlencoded"
_SESSIONS = "django.contrib.sessions.backends.db", "django.contrib.sessions.backends.signed_cookies"


@lru_cache
def _are_django(backends: tuple[str, ...]) -> bool:
    """Whether Django's own code fetches the user, which waits for nothing else than the database."""
    return all(
        getattr(getattr(import_string(path), "get_user", None), "__module__", None) == "django.contrib.auth.backends"
        for path in backends
    )


def _only_queries(request: Any) -> bool:
    """Whether the database is all that a check of the session waits for."""
    return (
        has_django_user(request)
        and type(request.session).load.__module__ in _SESSIONS
        and request.content_type not in _FORMS  # the CSRF token may be in it
        and _are_django(tuple(settings.AUTHENTICATION_BACKENDS))
        and not on_threads()
    )


def _runs(callback: Any, request: Any) -> _Runs:
    if _is_async(callback):
        return _Runs.ASYNC
    return _Runs.BRIDGED if type(callback) in _SESSION_CHECKS and _only_queries(request) else _Runs.THREAD


def _first(callbacks: Iterable[Callable[[Any], Any]], request: Any) -> Any:
    """What the first that accepts the request says."""
    result = None
    for callback in callbacks:
        if result := callback(request):
            break
    return result


async def _run_authentication(self: Any, request: Any) -> Any:
    result: Any = None
    try:
        for runs, callbacks in groupby(self.auth_callbacks, partial(_runs, request=request)):
            if runs is _Runs.THREAD:
                result = await sync_to_async(_first)([*callbacks], request)
            elif runs is _Runs.BRIDGED:
                result = await run_sync(_first, [*callbacks], request)
            else:
                for callback in callbacks:
                    waited = callback(request)
                    if result := None if waited is None else await waited:
                        break
            if result:
                request.auth = result
                return None
    except Exception as error:  # noqa: BLE001 - the API answers it
        return self.api.on_exception(request, error)
    return self.api.on_exception(request, AuthenticationError())


def apply() -> None:
    operation: Any = AsyncOperation
    operation._run_authentication = _run_authentication
