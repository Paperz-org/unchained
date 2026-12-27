"""A sync iterator is read piece by piece, and what it gives is sent as it comes."""

import asyncio
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import aclosing
from contextvars import ContextVar
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from asgiref.sync import ThreadSensitiveContext, sync_to_async
from django.http import FileResponse, StreamingHttpResponse

from tests.servers import STUCK, serving, write
from tests.shelf.models import Author
from unchained._patches.django.streaming import _aiter

pytestmark = pytest.mark.patches


def body(response: Any) -> AsyncIterator[bytes]:
    return cast("AsyncIterator[bytes]", aiter(response))


async def read(response: Any) -> list[bytes]:
    return [part async for part in body(response)]


def gives(*parts: Any) -> Callable[[], Iterator[Any]]:
    return lambda: (part for part in parts)


def test_it_is_in_place() -> None:
    assert vars(StreamingHttpResponse)["__aiter__"] is _aiter


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize(
    "make",
    [
        gives(),
        gives("é", b"b", 3, memoryview(b"four"), b""),
        lambda: iter([b"x" * 50_000] * 9),
        lambda: (str(n) for n in range(20_000)),
    ],
)
@pytest.mark.asyncio
async def test_the_parts_are_those_of_django(make: Callable[[], Iterator[Any]]) -> None:
    assert await read(StreamingHttpResponse(make())) == list(StreamingHttpResponse(make()))


@pytest.mark.asyncio
async def test_an_async_iterator_is_left_to_the_loop() -> None:
    async def parts() -> AsyncIterator[str]:
        yield threading.current_thread().name

    assert await read(StreamingHttpResponse(parts())) == [threading.current_thread().name.encode()]


@pytest.mark.asyncio
async def test_a_part_does_not_wait_for_the_next_one() -> None:
    received = [threading.Event() for _ in range(4)]

    def parts() -> Iterator[str]:
        for number, event in enumerate(received):
            yield str(number)
            assert event.wait(STUCK), "the part was held back"

    async for part in body(StreamingHttpResponse(parts())):
        received[int(part)].set()


@pytest.mark.asyncio
async def test_the_loop_goes_on_while_a_part_is_made() -> None:
    from_the_loop = threading.Event()

    def parts() -> Iterator[str]:
        yield str(from_the_loop.wait(STUCK))

    asyncio.get_running_loop().call_soon(from_the_loop.set)
    assert await read(StreamingHttpResponse(parts())) == [b"True"]


@pytest.mark.asyncio
async def test_little_is_read_ahead_of_the_client() -> None:
    made: list[int] = []

    def large() -> Iterator[bytes]:
        for _ in range(300):
            made.append(1)
            yield b"x" * 10_000
        raise AssertionError("read to its end")

    async with aclosing(cast(Any, body(StreamingHttpResponse(large())))) as parts:
        for sent in range(1, 100):
            await anext(parts)
            assert len(made) <= sent + 7
    ended = len(made)
    await sync_to_async(lambda: None)()
    assert len(made) == ended


@pytest.mark.asyncio
async def test_an_error_comes_after_what_was_read() -> None:
    def parts() -> Iterator[bytes]:
        yield b"a"
        yield b"b"
        raise TypeError("broken")

    seen = []
    with pytest.raises(TypeError, match="broken"):
        async for part in body(StreamingHttpResponse(parts())):
            seen.append(part)
    assert seen == [b"a", b"b"]


@pytest.mark.django_db  # Django looks at its connections when a response is closed
@pytest.mark.asyncio
async def test_it_stops_when_the_client_leaves() -> None:
    waiting, go_on, seen = asyncio.Event(), threading.Event(), list[str]()
    loop = asyncio.get_running_loop()

    def parts() -> Iterator[bytes]:
        try:
            yield b"first"
            loop.call_soon_threadsafe(waiting.set)
            assert go_on.wait(STUCK)
            yield b"second"
            seen.append("read on")
        finally:
            seen.append("closed")

    response = StreamingHttpResponse(parts())
    client = asyncio.create_task(read(response))
    await waiting.wait()
    client.cancel()
    await asyncio.sleep(0)
    go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await client
    assert seen == []
    await sync_to_async(response.close)()
    assert seen == ["closed"]


@pytest.mark.asyncio
async def test_it_is_read_in_the_thread_of_the_request() -> None:
    seen: ContextVar[int] = ContextVar("seen", default=0)

    def parts() -> Iterator[str]:
        for size in (1, 2**16, 1, 2**16):  # more than one trip
            seen.set(seen.get() + 1)
            yield f"{threading.get_ident()} {seen.get()}".ljust(size)

    async with ThreadSensitiveContext():
        thread = await sync_to_async(threading.get_ident)()
        found = [part.split() for part in await read(StreamingHttpResponse(parts()))]
    assert found == [[str(thread).encode(), str(number).encode()] for number in (1, 2, 3, 4)]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_it_may_use_the_database() -> None:
    await Author.objects.abulk_create([Author(name=str(number)) for number in range(300)])
    names = (author.name.ljust(1000) for author in Author.objects.order_by("id").iterator(chunk_size=50))
    assert [int(part) for part in await read(StreamingHttpResponse(names))] == [*range(300)]


@pytest.mark.asyncio
async def test_a_file_is_read_in_large_pieces(tmp_path: Path) -> None:
    path = tmp_path / "file.bin"
    path.write_bytes(bytes(range(256)) * 1000)
    parts = await read(FileResponse(path.open("rb")))
    assert b"".join(parts) == path.read_bytes()
    assert [len(part) for part in parts] == [2**16] * 3 + [256_000 - 3 * 2**16]

    class Small(FileResponse):
        block_size = 100_000

    assert [len(part) for part in await read(Small(BytesIO(bytes(256_000))))] == [100_000, 100_000, 56_000]


APP = """
import threading

from unchained import Unchained

app = Unchained(ALLOWED_HOSTS=["*"])

from django.http import FileResponse, StreamingHttpResponse
from ninja.streaming import JSONL

received, closed = threading.Event(), threading.Event()

def parts(kind):
    try:
        yield kind(1)
        yield kind("held back" if not received.wait(60) else 2)
        for _ in range(100_000):  # more than what the network keeps
            yield kind(3)
    finally:
        closed.set()

@app.get("/plain")
def plain(request):
    return StreamingHttpResponse(parts(lambda part: f"{part}\\n"))

@app.get("/items")
def items(request) -> JSONL[int]:
    yield from parts(lambda part: part if part != "held back" else -1)

@app.get("/received")
def tell(request) -> bool:
    received.set()
    return True

@app.get("/closed")
def is_closed(request) -> bool:
    done = closed.wait(60)
    received.clear()
    closed.clear()
    return done

@app.get("/file")
def file(request):
    return FileResponse(open(__file__, "rb"))
"""


def test_on_a_server(tmp_path: Path) -> None:
    write(tmp_path, APP)
    (tmp_path / "static-collected").mkdir()
    (tmp_path / "static-collected" / "large.txt").write_text("static " * 50_000)
    with serving("uvicorn", "main:app", "--port", "PORT", cwd=tmp_path, PYTHONWARNINGS="default") as client:
        for path in ("/api/plain", "/api/items"):
            with client.stream("GET", path) as response:
                lines = response.iter_lines()
                assert next(lines) == "1"
                assert client.get("/api/received").json() is True
                assert next(lines) == "2"
            assert client.get("/api/closed").json() is True
        assert client.get("/api/file").content == (tmp_path / "main.py").read_bytes()
        assert client.get("/static/large.txt").text == "static " * 50_000
    assert not [log for log in tmp_path.glob("*.log") if "synchronous iterators" in log.read_text()]
