"""
Sync checks in async code: those of the session use the async driver, the others share a trip to the thread.

What ninja does (1.8): `AsyncOperation._run_authentication` calls each sync check of `auth=[...]` with its own
`sync_to_async`. `django_auth` is one of them: it reads `request.user`, so Django fetches the session and the user
there.

The problem: a trip for each check, and another connection to the database for the user, while the ORM of an async view
uses the async driver.

Ours: the checks that follow each other share a trip. Those of ninja for the session (`django_auth`, staff, superuser)
run with the async driver, on the event loop, when all that they call is Django's own code, which waits for the database
and nothing else. With a login backend, a session or a user that has code of its own there, they go to the thread. The
checks, their order and what they decide are those of ninja: an async one runs where it is, in its turn.

What it costs: checking whose code it is, once for each set of login backends.
"""

from collections.abc import Callable, Iterable
from enum import Enum, auto
from functools import lru_cache
from inspect import getattr_static
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.module_loading import import_string
from ninja.errors import AuthenticationError
from ninja.operation import AsyncOperation
from ninja.security.session import SessionAuth, SessionAuthIsStaff, SessionAuthSuperUser
from ninja.utils import is_async_callable

from ...asyncdb import run_sync
from ...asyncdb.scopes import on_threads
from ..django.requests import has_django_user
from ..own import is_own, is_own_class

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
#: What Django calls to know the user of a session, besides the ORM
_OF_BACKEND = "get_user", "user_can_authenticate"
_OF_USER = (
    *("get_session_auth_hash", "get_session_auth_fallback_hash", "_get_session_auth_hash"),
    *("is_authenticated", "is_active", "is_staff", "is_superuser"),
)


@lru_cache
def _are_django(backends: tuple[str, ...], user_model: str) -> bool:
    """Whether Django's own code finds the user of a session, whatever the backend that the session names."""
    used = [(import_string(path), name) for path in backends for name in _OF_BACKEND]
    used += [(get_user_model(), name) for name in _OF_USER]
    return all(is_own(getattr_static(owner, name, None)) for owner, name in used)


def _only_queries(request: Any) -> bool:
    """Whether the database is all that a check of the session waits for."""
    return (
        has_django_user(request)
        and type(request.session).__module__ in _SESSIONS
        and is_own_class(type(request.session))
        and request.content_type not in _FORMS  # the CSRF token may be in it
        and _are_django(tuple(settings.AUTHENTICATION_BACKENDS), settings.AUTH_USER_MODEL)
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
    """`AsyncOperation._run_authentication`, with a trip for the sync checks that follow each other."""
    left = [*self.auth_callbacks]
    result: Any = None
    try:
        while left and not result:
            runs = _runs(left[0], request)  # now: the check before may have changed the user
            if runs is _Runs.ASYNC:
                waited = left.pop(0)(request)
                result = None if waited is None else await waited
                continue
            others = (place for place, callback in enumerate(left) if _runs(callback, request) is not runs)
            together = left[: next(others, len(left))]
            del left[: len(together)]
            if runs is _Runs.THREAD:
                result = await sync_to_async(_first)(together, request)
            else:
                result = await run_sync(_first, together, request)
    except Exception as error:  # noqa: BLE001 - the API answers it
        return self.api.on_exception(request, error)
    if result:
        request.auth = result
        return None
    return self.api.on_exception(request, AuthenticationError())


def apply() -> None:
    operation: Any = AsyncOperation
    operation._run_authentication = _run_authentication
