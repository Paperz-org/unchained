"""
What a sync iterator gives is sent as it comes, files included.

Django reads it to the end first, then sends all of it: a stream does not stream, and a file is whole in memory.
"""

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Iterator
from contextvars import copy_context
from time import monotonic
from typing import Any

from asgiref.sync import sync_to_async
from django.http.response import StreamingHttpResponse

#: Going to the thread costs more than most parts, so it stays there for a few milliseconds...
_SECONDS = 0.005
#: ...unless this many bytes wait for the client.
_BYTES = 2**20


class _Reader:
    """Reads an iterator in the thread of the request, a few parts each time. Each can be sent once it is read."""

    def __init__(self, content: Iterator[bytes]) -> None:
        self.content = content
        self.parts: deque[bytes] = deque()
        self.size = self.sent = 0
        self.news = asyncio.Event()
        self.is_told = False
        self.is_over = self.is_left = False
        self.error: BaseException | None = None

    def read(self, loop: asyncio.AbstractEventLoop) -> None:
        end = monotonic() + _SECONDS
        try:
            for part in self.content:
                self.parts.append(part)
                self.size += len(part)
                if self.is_left or self.size - self.sent >= _BYTES or monotonic() >= end:
                    return
                if not self.is_told:
                    self.is_told = True
                    loop.call_soon_threadsafe(self.news.set)
        except BaseException as error:  # noqa: BLE001 - for the one who reads the response, after what came before
            self.error = error
        self.is_over = True

    async def __aiter__(self) -> AsyncIterator[bytes]:
        loop, parts = asyncio.get_running_loop(), self.parts
        context = copy_context()  # one for the whole iterator, as when it is read at once
        while not self.is_over:
            trip = loop.create_task(sync_to_async(self.read)(loop), context=context)
            trip.add_done_callback(lambda _: self.news.set())
            try:
                while parts or not trip.done():
                    self.news.clear()
                    self.is_told = False
                    if not parts and not trip.done():
                        await self.news.wait()
                    while parts:
                        part = parts.popleft()
                        self.sent += len(part)
                        yield part
            finally:
                if not trip.done():  # the client left: the iterator can be closed after this part
                    self.is_left = True
                    await asyncio.wait([trip])
            trip.result()
        if self.error:
            raise self.error


_django: Any = StreamingHttpResponse.__aiter__


def _aiter(self: Any) -> AsyncIterator[bytes]:
    content = self.streaming_content
    return _django(self) if hasattr(content, "__aiter__") else aiter(_Reader(content))


def apply() -> None:
    streaming: Any = StreamingHttpResponse
    streaming.__aiter__ = _aiter
