"""The connections of an event loop, which another cannot use: SQLAlchemy keeps them."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy.pool import AsyncAdaptedQueuePool

from .bridge import spawn, wait


class _Pools(dict[Any, tuple[Any, AsyncAdaptedQueuePool]]):
    end: AsyncGenerator[None]

    def __init__(self) -> None:
        super().__init__()
        self.streams: set[Any] = set()


_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, _Pools] = WeakKeyDictionary()


def open_streams() -> set[Any]:
    """The readings that keep a connection of this loop between two queries."""
    return _pools[asyncio.get_running_loop()].streams


def pool_of(options: Any, make: Callable[[], AsyncAdaptedQueuePool]) -> AsyncAdaptedQueuePool:
    """That of a database, from bridged code. `options` is its part of the settings."""
    loop = asyncio.get_running_loop()
    if loop not in _pools:
        _pools[loop] = pools = _Pools()
        pools.end = _closing()
        wait(anext(pools.end))
    pools = _pools[loop]
    key = id(options), options["NAME"]  # the name changes when Django tests
    if key not in pools:
        pools[key] = options, make()  # with the options, so that nothing else gets their id
    return pools[key][1]


async def _closing() -> AsyncGenerator[None]:
    """`asyncio.run`, like the servers, ends the generators of the loop before it closes it."""
    try:
        yield
    finally:
        await close_pools()


async def close_pools() -> None:
    """Close the connections of the running event loop. Another query opens some again."""
    pools = _pools.pop(asyncio.get_running_loop(), None)
    if pools is None:
        return
    for stream in [*pools.streams]:
        await spawn(stream.end)
    for _, pool in pools.values():
        await spawn(pool.dispose)
