"""A body is read as Django reads it, in memory up to the size that Django keeps there."""

import asyncio
from collections.abc import Awaitable, Callable
from io import BytesIO
from tempfile import SpooledTemporaryFile
from typing import Any

import pytest
from django.core.exceptions import RequestAborted
from django.core.handlers.asgi import ASGIHandler

from unchained._patches.django.handler import Handler


def receiving(messages: list[dict[str, Any]]) -> tuple[Callable[[], Awaitable[Any]], list[Any]]:
    left = [*messages]

    async def receive() -> Any:
        return left.pop(0)

    return receive, left


def pieces(*sizes: int) -> list[dict[str, Any]]:
    last = len(sizes) - 1
    return [
        {"type": "http.request", "body": bytes([65 + n]) * size, "more_body": n < last} for n, size in enumerate(sizes)
    ]


GONE = {"type": "http.disconnect"}


@pytest.mark.parametrize("most", [0, 10, 11, 1000])
@pytest.mark.parametrize(
    "messages",
    [
        pieces(0),
        pieces(5),
        pieces(5, 5),
        pieces(5, 6),
        pieces(10, 0, 0),
        pieces(11, 3, 7),
        pieces(3, 0, 30, 1),
        [{"type": "http.request"}],
        [{"type": "http.request", "more_body": True}, *pieces(4)],
    ],
)
def test_the_body_of_django(settings: Any, messages: list[dict[str, Any]], most: int) -> None:
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = most
    ours, ours_left = receiving([*messages, GONE])
    theirs, theirs_left = receiving([*messages, GONE])
    read_here = asyncio.run(Handler().read_body(ours))
    read_there = asyncio.run(ASGIHandler().read_body(theirs))
    with read_here, read_there:
        size = sum(len(message.get("body", b"")) for message in messages)
        assert type(read_here) is (BytesIO if size <= most else SpooledTemporaryFile)
        assert read_here.read() == read_there.read()
        assert read_here.seek(0) == 0
        assert ours_left == theirs_left == [GONE]


@pytest.mark.parametrize("before", [[], pieces(5, 5)[:1], pieces(50, 5)[:1]])
def test_the_client_leaves_before_the_end(settings: Any, before: list[dict[str, Any]]) -> None:
    settings.FILE_UPLOAD_MAX_MEMORY_SIZE = 10
    receive, _ = receiving([*before, GONE])
    with pytest.raises(RequestAborted):
        asyncio.run(Handler().read_body(receive))
