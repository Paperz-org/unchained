"""Who asks: sync checks in one trip to the thread, with the same outcome as ninja's."""

import asyncio
import threading
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.http import HttpRequest
from ninja.errors import HttpError
from ninja.operation import AsyncOperation

from unchained import API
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
