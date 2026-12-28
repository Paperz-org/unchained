"""Who asks: sync checks in one trip to the thread, with the same outcome as ninja's."""

import asyncio
import threading
from functools import wraps
from io import BytesIO
from types import SimpleNamespace
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.models import User
from django.contrib.sessions.backends import db
from django.http import HttpRequest
from ninja.errors import HttpError
from ninja.operation import AsyncOperation
from ninja.security.session import SessionAuth

from unchained import API
from unchained._patches.django.requests import Request, gives
from unchained._patches.ninja import auth
from unchained.testing import TestAsyncClient

calls: list[tuple[str, bool]] = []


def check(name: str, result: Any) -> Any:
    def sync(request: HttpRequest) -> Any:
        calls.append((name, threading.current_thread() is threading.main_thread()))
        if isinstance(result, Exception):
            raise result
        return result

    return sync


def acheck(name: str, result: Any) -> Any:
    ordinary = check(name, result)

    async def ours(request: HttpRequest) -> Any:
        return ordinary(request)

    return ours


class Marked:
    """One that says it is async, and may answer at once that it is not concerned."""

    is_async = True

    def __call__(self, request: HttpRequest) -> Any:
        calls.append(("marked", threading.current_thread() is threading.main_thread()))


NO, YES = check("no", None), check("yes", "ann")
CASES: list[tuple[list[Any], int]] = [
    ([YES], 1),
    ([NO], 1),
    ([NO, NO, YES, NO], 1),
    ([NO, NO], 1),
    ([check("raises", HttpError(418, "tea")), YES], 1),
    ([NO, check("raises", HttpError(418, "tea")), YES], 1),
    ([NO, acheck("async", None), NO, YES], 2),
    ([NO, NO, acheck("async", "bob"), YES], 1),
    ([acheck("async", None), acheck("async", HttpError(403, "no")), YES], 0),
    ([Marked(), NO, YES], 1),
    ([check("empty", 0), check("text", "")], 1),
]


def asked(checks: list[Any]) -> Any:
    api = API(auth=checks)

    @api.get("/")
    async def view(request: HttpRequest) -> str:
        return str(request.auth)  # type: ignore[attr-defined]

    calls.clear()
    answer = asyncio.run(TestAsyncClient(api).get("/"))
    return answer.status_code, answer.json(), [*calls]


@pytest.mark.parametrize("case", range(len(CASES)))
def test_the_same_as_ninja(monkeypatch: pytest.MonkeyPatch, case: int) -> None:
    checks, trips = CASES[case]
    made: list[Any] = []

    def counted(function: Any) -> Any:
        made.append(function)
        return sync_to_async(function)

    monkeypatch.setattr(auth, "sync_to_async", counted)
    monkeypatch.setattr(AsyncOperation, "_run_authentication", auth._run_authentication)
    found = asked(checks)
    assert len(made) == trips
    monkeypatch.setattr(AsyncOperation, "_run_authentication", auth._ninja)
    assert found == asked(checks)
    assert len(made) == trips


class Asks(ModelBackend):
    """Its users may be refused by another service."""

    def user_can_authenticate(self, user: Any) -> bool:
        return super().user_can_authenticate(user)


class Finds(ModelBackend):
    def get_user(self, user_id: Any) -> Any:
        return super().get_user(user_id)


class Inherits(ModelBackend):
    """What it adds has no part in finding the user of a session."""

    def authenticate(self, *args: Any, **kwargs: Any) -> Any:
        return None


class Store(db.SessionStore):
    def decode(self, session_data: Any) -> Any:
        return super().decode(session_data)


def asks_elsewhere(self: Any) -> Any:
    return True


CHANGES: dict[str, tuple[Any, bool]] = {
    "nothing": (lambda patch, settings: None, True),
    "a backend that adds what is not used": (lambda patch, settings: backend(settings, "Inherits"), True),
    "a backend that refuses users": (lambda patch, settings: backend(settings, "Asks"), False),
    "a backend that finds users": (lambda patch, settings: backend(settings, "Finds"), False),
    "a tool around Django's backend": (
        lambda patch, settings: patch.setattr(ModelBackend, "get_user", wraps(ModelBackend.get_user)(asks_elsewhere)),
        False,
    ),
    **{
        f"a user with its own {name}": (
            lambda patch, settings, name=name: patch.setattr(User, name, property(asks_elsewhere)),
            False,
        )
        for name in ("is_authenticated", "is_staff", "is_superuser", "is_active")
    },
    "a user with its own hash": (
        lambda patch, settings: patch.setattr(User, "get_session_auth_hash", asks_elsewhere),
        False,
    ),
}


def backend(settings: Any, name: str) -> None:
    settings.AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend", f"{__name__}.{name}"]


def request(store: Any) -> Any:
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}
    made = Request(scope, BytesIO())
    vars(made)["session"] = store()
    gives(made, "user", "auser")
    return made


@pytest.mark.parametrize("change", CHANGES)
def test_only_what_is_known_leaves_the_thread(monkeypatch: pytest.MonkeyPatch, settings: Any, change: str) -> None:
    """With an async driver, that SQLite does not have."""
    monkeypatch.setattr(auth, "on_threads", lambda: False)
    apply, is_known = CHANGES[change]
    auth._are_django.cache_clear()
    apply(monkeypatch, settings)
    assert auth._only_queries(request(db.SessionStore)) is is_known
    auth._are_django.cache_clear()


def test_a_session_of_the_project_stays_in_the_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "on_threads", lambda: False)
    assert auth._only_queries(request(Store)) is False


def test_a_check_that_changes_the_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next one reads it: where it runs is known once this one is done."""
    monkeypatch.setattr(auth, "on_threads", lambda: False)
    where: list[bool] = []

    class Theirs:
        @property
        def is_authenticated(self) -> bool:
            where.append(threading.current_thread() is threading.main_thread())
            return True

    def changes(asked: Any) -> None:
        asked.user = Theirs()

    async def ask() -> None:
        operation: Any = SimpleNamespace(auth_callbacks=[changes, SessionAuth(csrf=False)], api=None)
        asked = request(db.SessionStore)
        assert await auth._run_authentication(operation, asked) is None
        assert isinstance(asked.auth, Theirs)

    asyncio.run(ask())
    assert where == [False]
