"""Django's middleware under ASGI: a thread only when needed, with the same result."""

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
    from django.template.response import TemplateResponse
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

    class Quick(Plain):
        unchained_blocks = False

        def process_view(self, request, view, args, kwargs):
            seen.append("quick view")

    class QuickLast(Quick):
        unchained_blocks = False

        def process_request(self, request):
            seen.append("last in")

    class Saves(Plain):
        def unchained_blocks(self, request):
            seen.append(f"asked for {request.path}")
            return True

    class QuickInDjango62(Quick):
        async_capable = False
        unchained_blocks = False

    class SaysNothing(Quick):
        "It may do more than what it inherits from."

    class OtherWord(Plain):
        "Its own idea of what blocks."
        blocks = False

    class OtherMethod(Plain):
        def blocks(self, address):
            return False

    class Renders(Quick):
        unchained_blocks = False

        def process_template_response(self, request, response):
            response.context_data = {"name": "Ann"}
            return response

    class Around(Quick):
        unchained_blocks = False

        def __call__(self, request):
            return super().__call__(request)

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

    @app.route("/template", name="template")
    async def template(request):
        from django.template import engines
        return TemplateResponse(request, engines["django"].from_string("Hello {{ name }}"))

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


def asked(folder: Path, result: str) -> Any:
    # whitenoise warns that there are no static files
    return probe(folder, f"{ASK}\n    result = {result}", PYTHONWARNINGS="ignore")


def source(*extra: str) -> str:
    names = ", ".join(f'"main.{name}"' for name in extra)
    return MAIN.replace("*EXTRA", names)


@pytest.mark.patches
def test_the_default_middleware_need_no_thread(tmp_path: Path) -> None:
    write(tmp_path, source())
    assert asked(tmp_path, "[status, trips['all']]") == [200, 0]


@pytest.mark.patches
@pytest.mark.parametrize("extra", [("Plain",), ("Plain", "Mine"), ("Mine",)])
def test_with_others_all_take_one_trip(tmp_path: Path, extra: tuple[str, ...]) -> None:
    write(tmp_path, source(*extra))
    # the stack, the check of the CSRF token, the end
    assert asked(tmp_path, "[status, trips['all'] <= 4]") == [200, True]


@pytest.mark.patches
@pytest.mark.parametrize("extra", ["OwnAsync", "Chosen"])
def test_middleware_with_async_code_or_a_choice_stay_async(tmp_path: Path, extra: str) -> None:
    write(tmp_path, source(extra))
    trips = {"OwnAsync": 0, "Chosen": 3}[extra]  # its two steps, and the end since there was a thread
    assert asked(tmp_path, "[status, trips['all']]") == [200, trips]


@pytest.mark.patches
@pytest.mark.parametrize(
    ("extra", "trips"),
    [
        (("Quick", "QuickLast"), 0),
        (("QuickInDjango62",), 0),
        (("Quick", "Saves"), 2),  # what it saves, and the end since there was a thread
        (("Quick", "OwnAsync", "Quick"), 0),
    ],
)
def test_middleware_that_says_it_never_waits(tmp_path: Path, extra: tuple[str, ...], trips: int) -> None:
    write(tmp_path, source(*extra))
    assert asked(tmp_path, "[status, trips['all']]") == [200, trips]


@pytest.mark.patches
@pytest.mark.parametrize(
    "extra", [("Quick", "Plain"), ("Around",), ("SaysNothing",), ("OtherWord",), ("OtherMethod",), ("Mine", "Quick")]
)
def test_one_that_may_wait_goes_to_the_thread(tmp_path: Path, extra: tuple[str, ...]) -> None:
    write(tmp_path, source(*extra))
    assert asked(tmp_path, "[status, 0 < trips['all'] <= 5]") == [200, True]


def test_steps_that_never_wait_come_in_the_same_order(tmp_path: Path) -> None:
    write(tmp_path, source("Quick", "OwnAsync", "Saves", "QuickLast"))
    seen = asked(tmp_path, "main.seen")
    assert [one for one in seen if not one.startswith("asked")] == [
        *("plain in", "own in", "plain in", "last in", "quick view", "quick view"),
        *("plain out", "plain out", "own out", "plain out"),
    ]


def test_a_step_for_templates(tmp_path: Path) -> None:
    write(tmp_path, source("Renders"))
    with serving("uvicorn", "main:app", "--port", "PORT", cwd=tmp_path) as client:
        assert client.get("/template").text == "Hello Ann"


@pytest.mark.patches
@pytest.mark.parametrize("setting", ["SESSION_ENGINE", "MESSAGE_STORAGE"])
def test_what_a_middleware_uses_may_wait_too(tmp_path: Path, setting: str) -> None:
    """A session or messages of the project: only those of Django are known."""
    write(
        tmp_path,
        """
        import threading
        from django.contrib.messages.storage.cookie import CookieStorage
        from django.contrib.sessions.backends.signed_cookies import SessionStore as Signed

        seen = []

        class SessionStore(Signed):
            def __init__(self, key=None):
                seen.append(threading.current_thread() is threading.main_thread())
                super().__init__(key)

        class Storage(CookieStorage):
            def update(self, response):
                seen.append(threading.current_thread() is threading.main_thread())
                return super().update(response)
        """,
        "own.py",
    )
    value = {"SESSION_ENGINE": "own", "MESSAGE_STORAGE": "own.Storage"}[setting]
    write(tmp_path, source().replace("app = Unchained(", f"app = Unchained({setting}={value!r}, "))
    assert asked(tmp_path, "[status, __import__('own').seen]") == [200, [False, False]]


@pytest.mark.patches
@pytest.mark.parametrize(
    "says", [("never", "never", "never"), ("nothing", "never", "asks"), ("asks", "own", "nothing")]
)
def test_steps_in_a_loop_do_as_django(tmp_path: Path, says: tuple[str, ...]) -> None:
    """Whatever each one says of itself, and with one between them that has its own `__acall__`."""
    write(tmp_path, "urlpatterns = []")
    script = f"""
    import asyncio, itertools, logging
    from django.conf import settings
    settings.configure(ROOT_URLCONF="main")
    logging.disable(logging.CRITICAL)
    from django.core.exceptions import PermissionDenied
    from django.core.handlers.exception import convert_exception_to_response
    from django.http import Http404, HttpRequest, HttpResponse
    from django.utils.deprecation import MiddlewareMixin
    from unchained._patches.django.middleware import _grouped

    def step(name, asking, answering, says):
        class Step(MiddlewareMixin):
            def process_request(self, request):
                seen.append(f"{{name}} in")
                if asking == "raises":
                    raise PermissionDenied
                return HttpResponse(name) if asking == "answers" else None

            def process_response(self, request, response):
                seen.append(f"{{name}} out {{response.status_code}}")
                if answering == "raises":
                    raise Http404
                return HttpResponse(name, status=201) if answering == "replaces" else response

        if says == "never":
            Step.unchained_blocks = False
        elif says == "asks":
            Step.unchained_blocks = lambda self, request: answering != "raises"
        elif says == "own":
            async def __acall__(self, request, original=Step.__acall__):
                return await original(self, request)
            Step.__acall__ = __acall__
        return Step

    async def view(request):
        seen.append("view")
        if request.fails:
            raise PermissionDenied
        return HttpResponse("view")

    def chain(steps, ours):
        handler = convert_exception_to_response(view)
        for number, how in enumerate(steps):
            kind = step(str(number), *how, {says}[number])
            handler = convert_exception_to_response((_grouped(kind, None) if ours else kind)(handler))
        return handler

    hows = [*itertools.product(["", "raises", "answers"], ["", "raises", "replaces"])]
    different, count = [], 0

    async def everything():
        global seen, count
        for steps in itertools.product(hows, repeat=3):
            for fails in (False, True):
                found = []
                for ours in (False, True):
                    seen = []
                    request = HttpRequest()
                    request.fails = fails
                    response = await chain(steps, ours)(request)
                    found.append((seen, response.status_code, response.content))
                count += 1
                if found[0] != found[1]:
                    different.append([str(steps), str(found)])

    asyncio.run(everything())
    result = [count, different[:3]]
    """
    assert probe(tmp_path, script) == [1458, []]


@pytest.mark.patches
@pytest.mark.parametrize("extra", ["", "Plain", "Mine", "SaysNothing", "OwnAsync"])
def test_a_task_that_outlives_the_request_has_a_thread(tmp_path: Path, extra: str) -> None:
    write(
        tmp_path,
        source(*filter(None, [extra]))
        + """
    from asgiref.sync import sync_to_async

    @app.get("/starts")
    async def starts() -> None:
        async def later():
            await starts.answered.wait()
            return await sync_to_async(lambda: "done")()

        starts.task = asyncio.create_task(later())
""",
    )
    script = f"""{ASK}
    async def everything():
        main.starts.answered = asyncio.Event()
        await ask("/api/starts")
        main.starts.answered.set()
        return await main.starts.task

    result = asyncio.run(everything())
    """
    assert probe(tmp_path, script, PYTHONWARNINGS="ignore") == "done"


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
