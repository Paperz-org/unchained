import asyncio
from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest

from unchained.lifespan import Lifespan, LifespanFunction, Message


def serve(function: LifespanFunction | None) -> tuple[list[str], dict[str, Any]]:
    """What an ASGI server sees: the events it gets and the state it shares."""
    events: list[str] = []
    state: dict[str, Any] = {}

    async def app(scope: Message, receive: Any, send: Any) -> None:
        events.append(scope["type"])

    async def receive() -> Message:
        return {}

    async def send(message: Message) -> None:
        events.append(message["type"].removeprefix("lifespan."))
        events.extend(message.get("message", "").splitlines()[-1:])

    async def main() -> None:
        asgi = Lifespan(app, function)
        await asgi({"type": "lifespan", "state": state}, receive, send)
        await asgi({"type": "http"}, receive, send)

    asyncio.run(main())
    return events, state


def sync() -> Generator[dict[str, int]]:
    yield {"a": 1}


async def aio() -> AsyncGenerator[dict[str, int]]:
    yield {"a": 1}


def nothing() -> Generator[None]:
    yield


def broken_start() -> Generator[None]:
    raise RuntimeError("no database")
    yield


async def broken_stop() -> AsyncGenerator[None]:
    yield
    raise RuntimeError("stuck")


@pytest.mark.parametrize(
    "function, events, state",
    [
        (sync, ["startup.complete", "shutdown.complete"], {"a": 1}),
        (aio, ["startup.complete", "shutdown.complete"], {"a": 1}),
        (nothing, ["startup.complete", "shutdown.complete"], {}),
        (None, ["startup.complete", "shutdown.complete"], {}),
        (broken_start, ["startup.failed", "RuntimeError: no database"], {}),
        (broken_stop, ["startup.complete", "shutdown.failed", "RuntimeError: stuck"], {}),
    ],
)
def test_lifespan(function: LifespanFunction | None, events: list[str], state: dict[str, int]) -> None:
    assert serve(function) == ([*events, "http"], state)
