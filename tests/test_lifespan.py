import asyncio
import gc
from collections.abc import AsyncGenerator, Generator
from typing import Any

import pytest

from unchained.lifespan import Lifespan, LifespanFunction, Message


def serve(function: LifespanFunction | None) -> list[str]:
    """What an ASGI server sees: the events it gets."""
    events: list[str] = []

    async def app(scope: Message, receive: Any, send: Any) -> None:
        events.append(scope["type"])

    async def receive() -> Message:
        return {}

    async def send(message: Message) -> None:
        events.append(message["type"].removeprefix("lifespan."))
        events.extend(message.get("message", "").splitlines()[-1:])

    async def main() -> None:
        asgi = Lifespan(app, function)
        await asgi({"type": "lifespan"}, receive, send)
        await asgi({"type": "http"}, receive, send)

    asyncio.run(main())
    return events


def sync() -> Generator[None]:
    yield


async def aio() -> AsyncGenerator[None]:
    yield


def broken_start() -> Generator[None]:
    raise RuntimeError("no database")
    yield


async def broken_stop() -> AsyncGenerator[None]:
    yield
    raise RuntimeError("stuck")


@pytest.mark.parametrize(
    "function, events",
    [
        (sync, ["startup.complete", "shutdown.complete"]),
        (aio, ["startup.complete", "shutdown.complete"]),
        (None, ["startup.complete", "shutdown.complete"]),
        (broken_start, ["startup.failed", "RuntimeError: no database"]),
        (broken_stop, ["startup.complete", "shutdown.failed", "RuntimeError: stuck"]),
    ],
)
def test_lifespan(function: LifespanFunction | None, events: list[str]) -> None:
    assert serve(function) == [*events, "http"]


def test_startup_objects_are_not_collected_while_it_runs() -> None:
    frozen: list[int] = []

    async def main() -> None:
        async def send(message: Message) -> None:
            frozen.append(gc.get_freeze_count())

        async def receive() -> Message:
            return {}

        async def app(*_: Any) -> None: ...

        before = gc.get_freeze_count()
        await Lifespan(app)({"type": "lifespan"}, receive, send)
        started, stopped = frozen
        assert started > before
        assert stopped == 0

    asyncio.run(main())
