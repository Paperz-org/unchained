"""
What a sync iterator gives is sent as it comes, files included.

Django reads it to the end first, then sends all of it: a stream does not stream, and a file is whole in memory.
"""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Iterator
from contextlib import aclosing
from contextvars import copy_context
from time import monotonic
from typing import Any

from asgiref.sync import sync_to_async
from django.http.response import FileResponse, StreamingHttpResponse

#: Going to the thread costs more than most parts: it brings back those of a few milliseconds, or this many bytes.
_SECONDS = 0.005
_BYTES = 2**16


class _Reader:
    """Reads an iterator in the thread of the request, a few parts each time. Each can be sent once it is read."""

    def __init__(self, content: Iterator[bytes]) -> None:
        self.content = content
        self.parts: deque[bytes] = deque()
        self.loop = asyncio.get_running_loop()
        self.news = asyncio.Event()
        self.is_told = False
        self.is_over = self.is_left = False
        self.error: BaseException | None = None

    def tell(self) -> None:
        if not self.is_told:
            self.is_told = True
            self.loop.call_soon_threadsafe(self.news.set)

    def read(self) -> None:
        end, size = monotonic() + _SECONDS, 0
        try:
            for part in self.content:
                self.parts.append(part)
                size += len(part)
                if self.is_left or size >= _BYTES or monotonic() >= end:
                    return
                self.tell()
        except BaseException as error:  # noqa: BLE001 - for the one who reads the response, after what came before
            self.error = error
        self.is_over = True

    async def sent(self) -> AsyncGenerator[bytes]:
        context = copy_context()  # one for the whole iterator, as when it is read at once
        while not self.is_over:
            trip = self.loop.create_task(sync_to_async(self.read)(), context=context)
            trip.add_done_callback(lambda _: self.news.set())
            try:
                while not trip.done():
                    self.news.clear()
                    self.is_told = False
                    if not self.parts and not trip.done():
                        await self.news.wait()
                    while self.parts:
                        yield self.parts.popleft()
            finally:
                self.is_left = True  # of use when the client left: the iterator can be closed after this part
                if not trip.done():
                    await asyncio.wait([trip])
            self.is_left = False
            trip.result()
            while self.parts:
                yield self.parts.popleft()
        if self.error:
            raise self.error


async def _aiter(self: Any) -> AsyncGenerator[bytes]:
    content = self.streaming_content
    if hasattr(content, "__aiter__"):
        async for part in content:
            yield part
    else:
        async with aclosing(_Reader(content).sent()) as parts:
            async for part in parts:
                yield part


def apply() -> None:
    streaming: Any = StreamingHttpResponse
    streaming.__aiter__ = _aiter
    # the size of what a server sends at once
    FileResponse.block_size = _BYTES
