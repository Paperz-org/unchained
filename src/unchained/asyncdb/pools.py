"""The connections of an event loop, which another cannot use: SQLAlchemy keeps them."""

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any
from weakref import WeakKeyDictionary

from sqlalchemy.pool import AsyncAdaptedQueuePool

from .bridge import spawn, wait


class Pool(AsyncAdaptedQueuePool):
    """Once closed, it does not keep the connections that come back late."""

    is_closed = False

    def dispose(self) -> None:
        self.is_closed = True
        super().dispose()


class _Pools(dict[Any, tuple[Any, Pool]]):
    end: AsyncGenerator[None]

    def __init__(self) -> None:
        super().__init__()
        #: the readings that keep a connection between two queries
        self.streams: set[Any] = set()
        #: the tasks that end some of them
        self.ending: set[asyncio.Task[None]] = set()


_pools: WeakKeyDictionary[asyncio.AbstractEventLoop, _Pools] = WeakKeyDictionary()


def pools_in_use() -> _Pools:
    """Those of the running loop, where a connection was taken."""
    return _pools[asyncio.get_running_loop()]


def pool_of(options: Any, make: Callable[[], Pool]) -> Pool:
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
    pools = _pools.pop(asyncio.get_running_loop(), _Pools())
    await asyncio.gather(*pools.ending, return_exceptions=True)
    for stream in [*pools.streams]:
        await spawn(stream.end)
    for _, pool in pools.values():
        await spawn(pool.dispose)
