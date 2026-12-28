"""
Sync checks that follow each other, in async code: in a single trip to the thread.

ninja makes a trip for each. An async one runs where it is, in its turn.
"""

from collections.abc import Callable, Iterable
from itertools import groupby
from typing import Any

from asgiref.sync import sync_to_async
from ninja.errors import AuthenticationError
from ninja.operation import AsyncOperation
from ninja.utils import is_async_callable

_ninja: Any = AsyncOperation._run_authentication


def _is_async(callback: Any) -> bool:
    return is_async_callable(callback) or bool(getattr(callback, "is_async", False))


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
        for is_async, callbacks in groupby(self.auth_callbacks, _is_async):
            if not is_async:
                result = await sync_to_async(_first)([*callbacks], request)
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
