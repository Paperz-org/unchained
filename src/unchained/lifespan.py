"""What lives as long as the server: the ASGI lifespan protocol, which Django leaves out."""

import gc
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, MutableMapping
from traceback import format_exc
from typing import Any

from .injection import as_async_context

Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Message, Receive, Send], Awaitable[None]]

#: Starts before the `yield`, stops after it.
LifespanFunction = Callable[..., AsyncGenerator[None] | Generator[None]]


def _nothing() -> Generator[None]:
    yield


class Lifespan:
    """An ASGI application, started and stopped by a lifespan function."""

    def __init__(self, app: ASGIApp, function: LifespanFunction | None = None) -> None:
        self.app = app
        self.function = function or _nothing

    async def __call__(self, scope: Message, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            return await self.app(scope, receive, send)

        phase = "startup"
        await receive()
        try:
            async with as_async_context(self.function, {}):
                # what lives as long as the server is not garbage: no need to look at it again and again
                gc.collect()
                gc.freeze()
                try:
                    await send({"type": "lifespan.startup.complete"})
                    phase = "shutdown"
                    await receive()
                finally:
                    gc.unfreeze()
        except Exception:  # noqa: BLE001 - the server reports it
            await send({"type": f"lifespan.{phase}.failed", "message": format_exc()})
        else:
            await send({"type": "lifespan.shutdown.complete"})
