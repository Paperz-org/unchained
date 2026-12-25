"""What lives as long as the server: the ASGI lifespan protocol, which Django leaves out."""

from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping, MutableMapping
from traceback import format_exc
from typing import Annotated, Any

from django.http import HttpRequest

from .injection import Depends, as_async_context

Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Message, Receive, Send], Awaitable[None]]

#: Starts before the `yield`, stops after it, and yields what the requests share.
LifespanFunction = Callable[[], AsyncGenerator[Mapping[str, Any] | None] | Generator[Mapping[str, Any] | None]]


def _nothing() -> Generator[None]:
    yield


def _state(request: HttpRequest) -> Any:
    return getattr(request, "scope")["state"]  # noqa: B009 - only there under ASGI


#: What the lifespan function yielded.
State = Annotated[Mapping[str, Any], Depends(_state)]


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
            async with as_async_context(self.function, {}) as state:
                if state:
                    scope["state"].update(state)
                await send({"type": "lifespan.startup.complete"})
                phase = "shutdown"
                await receive()
        except Exception:  # noqa: BLE001 - the server reports it
            await send({"type": f"lifespan.{phase}.failed", "message": format_exc()})
        else:
            await send({"type": "lifespan.shutdown.complete"})
