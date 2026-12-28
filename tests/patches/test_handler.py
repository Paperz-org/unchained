"""Requests answered with and without Django's own ASGI handler: nothing but the threads differs."""

import asyncio
import threading
from pathlib import Path

import django as django_
import pytest
from asgiref.sync import sync_to_async

from unchained._patches import asgiref as asgiref_patch

from ..servers import UNCHAINED, ok, probe, write

MAIN = """
    import threading
    from django.contrib import messages
    from django.http import FileResponse, HttpResponse, StreamingHttpResponse
    from django.middleware.csrf import get_token
    from unchained import Request, Unchained

    app = Unchained(**OPTIONS)

    from django.contrib.auth.models import Group, User
    from django.contrib.messages.storage.cookie import CookieStorage

    class OwnStorage(CookieStorage):
        cookie_name = "own"

    @app.get("/plain")
    async def plain() -> str:
        return "ok"

    @app.get("/sync")
    def sync() -> int:
        return Group.objects.count()

    @app.get("/orm")
    async def orm() -> int:
        return await Group.objects.acount()

    @app.get("/where")
    def where() -> None:
        Group.objects.count()
        where.used.append(threading.get_ident())

    @app.get("/background")
    async def background() -> None:
        background.start()

    @app.get("/refused")
    async def refused(number: int) -> int:
        return number

    @app.get("/fails")
    async def fails() -> int:
        raise ValueError("on purpose")

    @app.get("/set")
    async def set_(request: Request) -> str:
        await request.session.aset("seen", "yes")
        return "set"

    @app.get("/read")
    async def read(request: Request) -> str:
        return await request.session.aget("seen", "no")

    @app.get("/flush")
    async def flush(request: Request) -> str:
        await request.session.aflush()
        return "flushed"

    @app.get("/login")
    async def login(request: Request) -> str:
        from django.contrib.auth import alogin
        await alogin(request, await User.objects.aget(username="ann"))
        return "in"

    @app.get("/me")
    async def me(request: Request) -> str:
        return str(await request.auser())

    @app.get("/say")
    def say(request: Request) -> str:
        messages.info(request, "hello")
        return "said"

    @app.get("/hear")
    def hear(request: Request) -> list[str]:
        return [str(message) for message in messages.get_messages(request)]

    @app.route("/page/", name="page")
    async def page(request):
        return HttpResponse("page")

    @app.route("/token/", name="token")
    async def token(request):
        return HttpResponse(get_token(request)[:0] + "token")

    @app.route("/file/", name="file")
    async def file(request):
        return FileResponse(open(__file__, "rb"))

    class Own(HttpResponse):
        def close(self):
            super().close()
            Own.closed.append(self.closed)

    @app.route("/own/", name="own")
    async def own(request):
        Own.closed = []
        return Own("own")

    @app.route("/closed/", name="closed")
    async def closed(request):
        return HttpResponse(str(Own.closed))

    @app.route("/stream/", name="stream")
    async def stream(request):
        async def parts():
            yield "a"
            yield str(await Group.objects.acount())
        return StreamingHttpResponse(parts())
"""

ASK = """
    import asyncio, logging, re, sys
    from http.cookies import SimpleCookie
    logging.disable(logging.CRITICAL)
    import main
    main.app._pre_xsgi()
    from django.contrib.auth.models import User
    from django.contrib.sessions.models import Session
    from django.core.handlers.asgi import ASGIHandler
    from unchained._patches.django.handler import Handler

    async def ask(handler, path, cookies, method="GET", headers=(), body=b""):
        sent, asked, finished = [], [], asyncio.Event()

        async def receive():
            asked.append(1)
            if len(asked) > 1:
                await finished.wait()
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": body}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                finished.set()

        jar = "; ".join(f"{name}={value}" for name, value in cookies.items())
        path, _, query = path.partition("?")
        scope = {
            "type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": query.encode(),
            "headers": [(b"host", b"localhost"), (b"cookie", jar.encode()), *headers],
            "http_version": "1.1", "scheme": "http",
        }
        await handler(scope, receive, send)
        given = []
        for name, value in sent[0]["headers"]:
            name, value = name.decode().lower(), value.decode()
            if name == "set-cookie":
                for cookie in SimpleCookie(value).values():
                    cookies[cookie.key] = cookie.value
                value = re.sub(r"(sessionid|csrftoken)=\\w+", r"\\1=...", re.sub(r"expires=[^;]+", "", value))
            value = re.sub(r":\\w{6}:[\\w-]{43}", ":signed", value)
            if name == "expires":
                value = "..."
            given.append([name, value])
        body = b"".join(message.get("body", b"") for message in sent[1:]).decode(errors="replace")
        body = re.sub(r'(name="csrfmiddlewaretoken" value)="\\w{64}"', r"\\1", body)
        return [method, path, sent[0]["status"], sorted(given), body]
"""

SCRIPT = f"""{ASK}
    FORM = [(b"content-type", b"application/x-www-form-urlencoded")]
    PATHS = [
        "/api/plain", "/api/sync", "/api/orm", "/api/refused", "/api/refused?number=3", "/api/fails", "/api/nowhere",
        "/api/read", "/api/set", "/api/read", "/api/say", "/api/hear", "/api/hear", "/api/login", "/api/me",
        "/api/flush", "/api/me", "/page/", "/page", "/nowhere", "/token/", "/file/", "/stream/", "/own/", "/closed/", "/admin/",
        "/admin/login/", "/static/one.css", "/static/none.css",
    ]

    async def everything(handler):
        cookies = {{}}
        answers = [await ask(handler, path, cookies) for path in PATHS]
        answers.append(await ask(handler, "/page/", cookies, "POST", FORM, b"a=1"))
        token = f"csrfmiddlewaretoken={{cookies.get('csrftoken')}}".encode()
        answers.append(await ask(handler, "/page/", cookies, "POST", FORM, token))
        answers.append(await ask(handler, "/page/", cookies, "POST", [*FORM, (b"origin", b"http://evil")], token))
        answers.append(await ask(handler, "/page/", cookies, "HEAD"))
        answers.append(await ask(handler, "/page/", {{"csrftoken": "bad", "sessionid": "unknown"}}))
        answers.append(await ask(handler, "/api/me", {{"sessionid": "unknown"}}))
        wrong = [(b"host", b"evil.example")]
        answers.append(await ask(handler, "/page/", {{}}, headers=wrong))
        return answers

    User.objects.get_or_create(username="ann")
    result = [asyncio.run(everything(kind())) for kind in (ASGIHandler, Handler)]
"""


@pytest.mark.parametrize(
    "options",
    [
        "{}",
        "{'SESSION_SAVE_EVERY_REQUEST': True}",
        "{'CSRF_USE_SESSIONS': True}",
        "{'SESSION_ENGINE': 'django.contrib.sessions.backends.signed_cookies'}",
        "{'SESSION_ENGINE': 'django.contrib.sessions.backends.cached_db'}",
        "{'MESSAGE_STORAGE': 'django.contrib.messages.storage.session.SessionStorage'}",
        "{'MESSAGE_STORAGE': 'main.OwnStorage'}",
        "{'SECURE_SSL_REDIRECT': True, 'SECURE_REDIRECT_EXEMPT': ['^api']}",
        "{'PREPEND_WWW': True}",
        "{'MIDDLEWARE': lambda default: [*default, 'django.middleware.locale.LocaleMiddleware']}",
        "{'DEBUG': True}",
    ],
)
def test_the_answers_are_those_of_django(tmp_path: Path, options: str) -> None:
    write(tmp_path, MAIN.replace("**OPTIONS", f"ALLOWED_HOSTS=['localhost', 'www.localhost'], **{options}"))
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "one.css").write_text("a{}")
    ok(UNCHAINED, "manage", "migrate", cwd=tmp_path)
    django, ours = probe(tmp_path, SCRIPT, PYTHONWARNINGS="ignore")
    for expected, given in zip(django, ours, strict=True):
        if expected[2] in (400, 500) and "DEBUG" in options:  # the page shows the stack
            expected, given = expected[:3], given[:3]
        assert given == expected
    statuses = {answer[2] for answer in django}
    assert statuses >= ({301} if "SECURE" in options or "WWW" in options else {200, 302, 400, 403, 404, 422, 500})


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    write(tmp_path, MAIN.replace("**OPTIONS", "ALLOWED_HOSTS=['localhost']"))
    ok(UNCHAINED, "manage", "migrate", cwd=tmp_path)
    return tmp_path


def test_no_connection_stays_open(folder: Path) -> None:
    script = f"""{ASK}
    from django.db.backends.signals import connection_created
    opened = []
    connection_created.connect(lambda connection, **_: opened.append(connection), weak=False)

    async def left(path):
        opened.clear()
        cookies = {{}}
        await ask(handler, "/api/set", cookies)
        made = len(opened)
        opened.clear()
        await ask(handler, path, cookies)
        return [made > 0, len(opened) > 0, sum(wrapper.connection is not None for wrapper in opened)]

    handler = Handler()
    paths = ["/api/plain", "/api/sync", "/api/orm", "/api/me", "/api/read", "/api/set", "/stream/"]
    result = [asyncio.run(left(path)) for path in paths]
    """
    used = [False, True, True, True, True, True, True]
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [[True, opened, 0] for opened in used]


def test_threads_serve_several_requests_one_at_a_time(folder: Path) -> None:
    script = f"""{ASK}
    import threading, time
    from django.db import connection
    from django.db.backends.signals import connection_created
    from asgiref.sync import sync_to_async
    opened, threads, late = [], [], []
    connection_created.connect(lambda connection, **_: opened.append(connection), weak=False)

    async def later():
        await finished.wait()
        late.append(await sync_to_async(threading.get_ident)())

    async def all_():
        global finished
        finished = asyncio.Event()
        main.where.used = threads
        main.background.start = lambda: tasks.append(asyncio.create_task(later()))
        await ask(handler, "/api/where", {{}})
        await ask(handler, "/api/where", {{}})
        kept = len(opened)
        opened[0].close_at = time.monotonic() - 1  # too old: not used by the next one
        await ask(handler, "/api/where", {{}})
        renewed = len(opened)
        same = len(set(threads))
        threads.clear()
        await asyncio.gather(*(ask(handler, "/api/where", {{}}) for _ in range(60)))
        from unchained._patches.asgiref import _workers
        await ask(handler, "/api/background", {{}})
        finished.set()
        await asyncio.gather(*tasks)
        idle = {{thread.ident for worker in _workers for thread in worker._threads}}
        return [kept, renewed, same, len(_workers) <= _workers.maxlen, late[0] not in idle]

    tasks = []
    connection.settings_dict["CONN_MAX_AGE"] = 60
    handler = Handler()
    result = asyncio.run(all_())
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [1, 2, 1, True, True]


def test_a_sync_view_takes_one_trip(folder: Path) -> None:
    script = f"""{ASK}
    from asgiref.sync import SyncToAsync
    trips, call = [], SyncToAsync.__call__

    async def counted(self, *args, **kwargs):
        trips.append(1)
        return await call(self, *args, **kwargs)

    handler = Handler()
    asyncio.run(ask(handler, "/api/sync", {{}}))
    SyncToAsync.__call__ = counted
    result = [asyncio.run(ask(handler, "/api/sync", {{}}))[2], len(trips)]
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [200, 1]


def test_only_an_open_connection_takes_a_thread_to_close(folder: Path) -> None:
    """An app loaded in a running loop, as with `uvicorn --workers`, leaves there a connection never opened."""
    script = f"""{ASK}
    from unittest.mock import Mock
    from asgiref.sync import SyncToAsync
    from django.db import connections
    trips, call = [], SyncToAsync.__call__

    async def counted(self, *args, **kwargs):
        trips.append(1)
        return await call(self, *args, **kwargs)

    async def with_(opened):
        connections["default"].inc_thread_sharing()
        connections["default"].connection = opened
        trips.clear()
        return [(await ask(handler, "/api/plain", {{}}))[2], len(trips)]

    SyncToAsync.__call__ = counted
    handler = Handler()
    asyncio.run(ask(handler, "/api/plain", {{}}))
    result = [asyncio.run(with_(opened)) for opened in (None, Mock())]
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [[200, 0], [200, 1]]


def test_a_request_inside_another_shares_its_thread(folder: Path) -> None:
    script = f"""{ASK}
    from asgiref.sync import ThreadSensitiveContext

    async def inside():
        async with ThreadSensitiveContext():
            for _ in range(2):
                await ask(handler, "/api/where", {{}})
        return len(set(main.where.used)), len(main.where.used)

    main.where.used = []
    handler = Handler()
    result = asyncio.run(inside())
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [1, 2]


def test_a_request_below_sync_code_uses_its_thread(folder: Path) -> None:
    """As in the tests of Django: the request must see what their transaction wrote."""
    script = f"""{ASK}
    import threading
    from asgiref.sync import async_to_sync
    main.where.used = []
    handler = Handler()
    async_to_sync(ask)(handler, "/api/where", {{}})
    result = main.where.used == [threading.get_ident()]
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") is True


def test_a_thread_still_at_work_is_waited_for() -> None:
    """The request was cancelled, and its sync code goes on: another request must not share its thread."""
    going, finish, seen = threading.Event(), threading.Event(), list[str]()

    def work() -> None:
        going.set()
        finish.wait()
        seen.append("done")

    async def request() -> None:
        async with asgiref_patch.Context():
            tasks.append(asyncio.create_task(sync_to_async(work)()))
            while not going.is_set():
                await asyncio.sleep(0)

    async def all_() -> None:
        kept = len(asgiref_patch._workers)
        asked = asyncio.create_task(request())
        while not going.is_set():
            await asyncio.sleep(0)
        for _ in range(50):
            await asyncio.sleep(0)
        assert not asked.done()
        assert len(asgiref_patch._workers) <= kept
        finish.set()
        await asked
        assert seen == ["done"]
        assert asgiref_patch._workers
        await tasks[0]

    tasks: list[asyncio.Task[None]] = []
    asyncio.run(all_())


def test_who_listens_to_the_signals_is_called(folder: Path) -> None:
    script = f"""{ASK}
    from django.core.signals import request_finished, request_started
    heard = []

    def listen(signal, **_):
        heard.append("started" if signal is request_started else "finished")

    async def alisten(signal, **_):
        heard.append("astarted" if signal is request_started else "afinished")

    async def with_(*receivers):
        heard.clear()
        for signal in (request_started, request_finished):
            for receiver in receivers:
                signal.connect(receiver)
        await ask(handler, "/api/plain", {{}})
        for signal in (request_started, request_finished):
            for receiver in receivers:
                signal.disconnect(receiver)
        return sorted(heard)

    handler = Handler()
    result = [asyncio.run(with_(*receivers)) for receivers in [(listen,), (alisten,), (listen, alisten), ()]]
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [
        ["finished", "started"],
        ["afinished", "astarted"],
        ["afinished", "astarted", "finished", "started"],
        [],
    ]


def test_requests_at_once_do_not_mix(folder: Path) -> None:
    script = f"""{ASK}
    from django.contrib.sessions.backends.db import SessionStore

    async def made(number):
        session = SessionStore()
        await session.aset("seen", str(number))
        await session.asave()
        return session.session_key

    async def one(key):
        paths = ["/api/read", "/api/plain", "/api/read"]
        cookies = {{"sessionid": key}}
        return [(await ask(handler, path, cookies))[4] for path in paths]

    async def all_():
        keys = [await made(number) for number in range(40)]  # SQLite has one writer at a time
        return await asyncio.gather(*map(one, keys))

    handler = Handler()
    result = asyncio.run(all_())
    """
    answers = probe(folder, script, PYTHONWARNINGS="ignore")
    assert answers == [[f'"{number}"', '"ok"', f'"{number}"'] for number in range(40)]


def test_tools_that_measure_the_middleware_still_do(folder: Path) -> None:
    script = f"""{ASK}
    from django.core.handlers import base
    imported, load = [], base.import_string

    def measured(path):
        imported.append(path)
        return load(path)

    base.import_string = measured
    handler = Handler()
    result = [len(imported), asyncio.run(ask(handler, "/api/plain", {{}}))[2]]
    """
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [8, 200]


def test_messages_are_made_when_used(folder: Path) -> None:
    script = f"""{ASK}
    from django.contrib.messages.storage.fallback import FallbackStorage
    made, init = [], FallbackStorage.__init__

    def counted(self, request, *args, **kwargs):
        made.append(request.path)
        init(self, request, *args, **kwargs)

    FallbackStorage.__init__ = counted

    async def all_():
        cookies = {{}}
        return [(await ask(handler, path, cookies))[-1] for path in ("/api/plain", "/api/say", "/api/hear")]

    handler = Handler()
    result = [asyncio.run(all_()), made]
    """
    answers = ['"ok"', '"said"', '["hello"]']
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [answers, ["/api/say", "/api/hear"]]


def test_a_request_leaves_nothing_behind(folder: Path) -> None:
    script = f"""{ASK}
    from django.core.cache import caches
    from django.http import HttpResponse
    from django.urls import get_urlconf, set_urlconf
    closed, seen = [], []

    class Own(HttpResponse):
        def close(self):
            closed.append("own")
            super().close()

    async def view(request):
        set_urlconf("elsewhere")
        caches["default"].close = lambda **_: closed.append("cache")
        response = kind("a")
        response._resource_closers.append(lambda: closed.append("resource"))
        response._resource_closers.append(lambda: 1 / 0)
        response._resource_closers.pop(0)
        seen.append(response)
        return response

    async def all_(handler):
        closed.clear()
        await ask(handler, "/page/", {{}})
        return [closed.copy(), get_urlconf(), seen[-1].closed, len(seen[-1]._resource_closers)]

    from django.urls import path
    import types
    urls = types.ModuleType("urls")
    urls.urlpatterns = [path("page/", view)]
    result = []
    for kind in (HttpResponse, Own):
        for made in (ASGIHandler, Handler):
            handler = made()
            request_class = handler.request_class

            def request(*args):
                given = request_class(*args)
                given.urlconf = urls
                return given

            handler.request_class = request
            result.append(asyncio.run(all_(handler)))
    """
    django, ours, django_own, ours_own = probe(folder, script, PYTHONWARNINGS="ignore")
    if django_.VERSION < (6, 1):  # it closes in another task, which does not see the cache of the view
        for one in (django, django_own):
            one[0].append("cache")
    assert ours == django
    assert ours_own == django_own
    assert "own" in ours_own[0] and ours[1:] == [None, True, 0]


LEAVE = f"""{ASK}
    from asgiref.sync import SyncToAsync
    from django.core.signals import request_finished
    from django.db import close_old_connections, connections, reset_queries
    from django.db.backends.signals import connection_created
    trips, opened, call = [], [], SyncToAsync.__call__
    connection_created.connect(lambda connection, **_: opened.append(connection), weak=False)

    async def counted(self, *args, **kwargs):
        trips.append(1)
        return await call(self, *args, **kwargs)

    async def leave(handler, path):
        \"\"\"Ask, and go once the view waits.\"\"\"
        sent, body = [], [{{"type": "http.request", "body": b""}}]

        async def receive():
            if body:
                return body.pop()
            await main.waits.everyone.wait()
            return {{"type": "http.disconnect"}}

        async def send(message):
            sent.append(message)

        await handler({{
            "type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [(b"host", b"localhost")], "http_version": "1.1", "scheme": "http",
        }}, receive, send)
        return len(sent)

    async def all_leave(handler, path, count):
        main.waits.everyone, main.waits.count, main.waits.left = asyncio.Event(), count, 0
        return sum(await asyncio.gather(*(leave(handler, path) for _ in range(count))))

    SyncToAsync.__call__ = counted
"""

WAITS = """
    import asyncio

    async def waits() -> None:
        waits.count -= 1
        if not waits.count:
            waits.everyone.set()
        try:
            await asyncio.Event().wait()
        finally:
            waits.left += 1

    app.get("/waits")(waits)

    @app.get("/opens")
    async def opens() -> None:
        await Group.objects.acount()
        await waits()
"""


@pytest.fixture
def left(tmp_path: Path) -> Path:
    write(tmp_path, MAIN.replace("**OPTIONS", "ALLOWED_HOSTS=['localhost']") + WAITS)
    ok(UNCHAINED, "manage", "migrate", cwd=tmp_path)
    return tmp_path


def test_clients_that_leave_at_once_take_no_thread(left: Path) -> None:
    script = f"""{LEAVE}
    result = [asyncio.run(all_leave(Handler(), "/api/waits", 100)), main.waits.left, len(trips)]
    """
    assert probe(left, script, PYTHONWARNINGS="ignore") == [0, 100, 0]


def test_a_client_that_leaves_leaves_no_connection(left: Path) -> None:
    script = f"""{LEAVE}
    sent = asyncio.run(all_leave(Handler(), "/api/opens", 10))
    result = [sent, len(opened) > 0, [wrapper.connection is not None for wrapper in opened].count(True)]
    """
    assert probe(left, script, PYTHONWARNINGS="ignore") == [0, True, 0]


def test_a_client_that_leaves_leaves_nothing_behind(left: Path) -> None:
    script = f"""{LEAVE}
    from django.core.cache import caches
    from django.urls import get_urlconf, set_urlconf
    closed, heard, seen = [], [], []

    def finished(**_):
        heard.append(1)

    async def one(handler):
        set_urlconf("elsewhere")
        caches["default"].close = lambda **_: closed.append(1)
        main.waits.everyone, main.waits.count, main.waits.left = asyncio.Event(), 1, 0
        await leave(handler, "/api/waits")
        seen.append(get_urlconf())

    asyncio.run(one(Handler()))
    without = len(closed)
    request_finished.connect(finished)
    asyncio.run(one(Handler()))
    result = [without, seen[0], len(heard)]
    """
    assert probe(left, script, PYTHONWARNINGS="ignore") == [1, None, 1]
