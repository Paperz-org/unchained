"""Django's middleware under ASGI: crossed in one trip to a thread, with the same result."""

import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from .servers import UNCHAINED, ok, probe, serving, write

MAIN = """
    import asyncio
    from pathlib import Path

    from asgiref.sync import iscoroutinefunction
    from django.contrib.sessions.middleware import SessionMiddleware
    from django.http import StreamingHttpResponse
    from django.utils.deprecation import MiddlewareMixin
    from unchained import Request, Unchained

    seen = []

    class Plain(MiddlewareMixin):
        def process_request(self, request):
            seen.append("plain in")

        def process_response(self, request, response):
            seen.append("plain out")
            return response

    class Mine(SessionMiddleware):
        pass

    class Chosen(Plain):
        async_capable = True

    class OwnAsync(MiddlewareMixin):
        async def __acall__(self, request):
            seen.append("own in")
            response = await self.get_response(request)
            seen.append("own out")
            return response

    class NoSteps(MiddlewareMixin):
        def process_view(self, request, view, args, kwargs):
            seen.append("view")

    app = Unchained(MIDDLEWARE=lambda default: [*default, *EXTRA])

    @app.get("/plain")
    async def plain() -> str:
        return "ok"

    @app.get("/count")
    async def count(request: Request) -> int:
        count = await request.session.aget("count", 0) + 1
        await request.session.aset("count", count)
        return count

    @app.get("/user")
    async def user(request: Request) -> str:
        return str(await request.auser())

    @app.post("/form")
    async def form() -> str:
        return "accepted"

    @app.route("/page", name="page")
    async def page(request):
        return "page"

    @app.get("/slow")
    async def slow() -> None:
        Path("started").touch()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            Path("cancelled").touch()
            raise

    @app.get("/stream")
    async def stream(request: Request):
        async def parts():
            yield "first"
            while not Path("go").exists():
                await asyncio.sleep(0.01)
            yield "second"
        return StreamingHttpResponse(parts())
"""

ASK = """
    import asyncio
    from collections import Counter

    from asgiref.sync import SyncToAsync
    import main

    trips = Counter()
    call = SyncToAsync.__call__

    async def counted(self, *args, **kwargs):
        trips["all"] += 1
        return await call(self, *args, **kwargs)

    async def ask(path):
        sent, asked = [], []
        finished = asyncio.Event()

        async def receive():
            asked.append(1)
            if len(asked) > 1:
                await finished.wait()
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished.set()

        scope = {
            "type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"host", b"localhost")], "http_version": "1.1", "scheme": "http",
        }
        await main.app(scope, receive, send)
        return sent[0]["status"]

    async def measured():
        await ask("/api/plain")
        main.seen.clear()
        SyncToAsync.__call__ = counted
        return await ask("/api/plain")

    status = asyncio.run(measured())
"""


def asked(folder: Path, result: str, before: str = "") -> Any:
    # whitenoise warns that there are no static files
    return probe(folder, f"\n    {before}\n{ASK}\n    result = {result}", PYTHONWARNINGS="ignore")


def source(*extra: str) -> str:
    names = ", ".join(f'"main.{name}"' for name in extra)
    return MAIN.replace("*EXTRA", names)


@pytest.mark.parametrize("extra", [(), ("Plain",), ("Plain", "Mine")])
def test_all_the_middleware_take_one_trip(tmp_path: Path, extra: tuple[str, ...]) -> None:
    write(tmp_path, source(*extra))
    status, trips = asked(tmp_path, "[status, trips['all']]")
    # the stack, the check of the CSRF token, the end of the signal and of the response
    assert (status, trips) == (200, 4)


def test_without_it_each_step_is_a_trip(tmp_path: Path) -> None:
    write(tmp_path, source())
    before = "import unchained._nanodjango as n; n.cross_in_one_trip = lambda: None"
    assert asked(tmp_path, "trips['all']", before) > 10


@pytest.mark.parametrize(
    ("name", "kept"), [("Plain", False), ("Mine", False), ("Chosen", True), ("OwnAsync", True), ("NoSteps", True)]
)
def test_middleware_with_async_code_or_a_choice_are_left_alone(tmp_path: Path, name: str, kept: bool) -> None:
    write(tmp_path, source(name))
    assert asked(tmp_path, f"[status, main.{name}.async_capable]") == [200, kept]


def test_the_order_is_the_same(tmp_path: Path) -> None:
    write(tmp_path, source("Plain", "OwnAsync", "NoSteps"))
    seen = asked(tmp_path, "main.seen")
    assert seen == ["plain in", "own in", "view", "own out", "plain out"]


@pytest.fixture(scope="module")
def served(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, httpx.Client]]:
    folder = write(tmp_path_factory.mktemp("middleware"), source("Plain"))
    ok(UNCHAINED, "manage", "migrate", cwd=folder)
    with serving("uvicorn", "main:app", "--port", "PORT", cwd=folder) as client:
        yield folder, client


def test_sessions_users_csrf_and_headers(served: tuple[Path, httpx.Client]) -> None:
    client = served[1]
    assert [client.get("/api/count").json() for _ in range(3)] == [1, 2, 3]
    assert client.get("/api/user").json() == "AnonymousUser"
    assert client.get("/page").headers["X-Frame-Options"] == "DENY"
    assert client.post("/page").status_code == 403  # no CSRF token
    assert client.post("/api/form").status_code == 200  # an API has none


def appears(path: Path) -> None:
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline, f"{path.name} never came"
        time.sleep(0.01)


def test_a_view_is_cancelled_when_the_client_leaves(served: tuple[Path, httpx.Client]) -> None:
    folder, client = served
    with socket.create_connection((client.base_url.host, client.base_url.port or 80)) as connection:
        connection.sendall(b"GET /api/slow HTTP/1.1\r\nHost: localhost\r\n\r\n")
        appears(folder / "started")
    appears(folder / "cancelled")


def test_a_stream_is_not_held_back(served: tuple[Path, httpx.Client]) -> None:
    folder, client = served
    with client.stream("GET", "/api/stream") as response:
        parts = response.iter_text()
        assert next(parts) == "first"
        (folder / "go").touch()
        assert next(parts) == "second"
