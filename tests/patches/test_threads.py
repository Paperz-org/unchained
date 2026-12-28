"""The threads kept for the next requests: whatever one leaves there, the next one finds what Django would give it."""

import os
from pathlib import Path

import pytest

from ..servers import probe
from .both import ASK, both, site

MAIN = """
    import asyncio, os, threading, time
    from asgiref.sync import async_to_sync, markcoroutinefunction, sync_to_async
    from django.db import connection, transaction
    from django.http import StreamingHttpResponse
    from django.utils.deprecation import MiddlewareMixin
    from unchained import Unchained, atomic

    class Around:
        async_capable, sync_capable = True, False

        def __init__(self, get_response):
            self.get_response = get_response
            markcoroutinefunction(self)

        async def __call__(self, request):
            return await arounds[os.environ["AROUND"]](self.get_response, request)

    async def in_a_transaction(get_response, request):
        block = transaction.atomic()
        await sync_to_async(block.__enter__)()
        try:
            return await get_response(request)
        finally:
            await sync_to_async(block.__exit__)(None, None, None)

    async def rolled_back(get_response, request):
        block = transaction.atomic()
        await sync_to_async(block.__enter__)()
        response = await get_response(request)
        await sync_to_async(transaction.set_rollback)(True)
        await sync_to_async(block.__exit__)(None, None, None)
        return response

    async def by_hand(get_response, request):
        await sync_to_async(transaction.set_autocommit)(False)
        response = await get_response(request)
        await sync_to_async(transaction.commit)()
        await sync_to_async(transaction.set_autocommit)(True)
        return response

    async def ours(get_response, request):
        async with atomic():
            return await get_response(request)

    async def with_a_table(get_response, request):
        def make():
            connection.cursor().execute("CREATE TEMP TABLE of_request (a int)")

        def read():
            connection.cursor().execute("SELECT count(*) FROM of_request")

        await sync_to_async(make)()
        response = await get_response(request)
        await sync_to_async(read)()
        return response

    async def with_a_late_query(get_response, request):
        async def note():
            await running.wait()
            await Group.objects.acount()

        running = view.running = asyncio.Event()
        view.loop = asyncio.get_running_loop()
        view.tasks.append(asyncio.create_task(note()))
        return await get_response(request)

    arounds = {
        one.__name__: one for one in (in_a_transaction, rolled_back, by_hand, ours, with_a_table, with_a_late_query)
    }

    class TransactionMiddleware(MiddlewareMixin):
        "Its two steps, as older ones do."
        async_capable = True

        def process_request(self, request):
            request.block = transaction.atomic()
            request.block.__enter__()

        def process_response(self, request, response):
            request.block.__exit__(None, None, None)
            return response

    extra = {"": [], "steps": ["main.TransactionMiddleware"]}.get(os.environ.get("AROUND", ""), ["main.Around"])
    app = Unchained(ALLOWED_HOSTS=["localhost"], MIDDLEWARE=lambda default: [*default, *extra])

    from django.contrib.auth.models import Group

    @app.get("/view")
    def view() -> int:
        Group.objects.create(name="written")
        if running := getattr(view, "running", None):
            view.loop.call_soon_threadsafe(running.set)
        return Group.objects.count()

    view.tasks = []

    @app.get("/count")
    def count() -> int:
        return Group.objects.count()

    @app.get("/acount")
    async def acount() -> int:
        return await Group.objects.acount()

    @app.get("/plain")
    async def plain() -> str:
        return "ok"

    # what follows leaves something behind

    @app.get("/open_transaction")
    def open_transaction() -> int:
        transaction.atomic().__enter__()
        return Group.objects.count()

    @app.get("/two_transactions")
    async def two_transactions() -> int:
        for _ in range(2):
            await sync_to_async(transaction.atomic().__enter__)()
        return await Group.objects.acount()

    @app.get("/no_autocommit")
    def no_autocommit() -> int:
        transaction.set_autocommit(False)
        return Group.objects.count()

    @app.get("/fails")
    def fails() -> int:
        Group.objects.count()
        raise ValueError

    @app.get("/fails_in_transaction")
    def fails_in_transaction() -> int:
        transaction.atomic().__enter__()
        raise ValueError

    @app.route("/failing_stream", name="failing_stream")
    async def failing_stream(request):
        async def parts():
            yield str(await Group.objects.acount())
            raise ValueError
        return StreamingHttpResponse(parts())

    class Slow:
        "A transaction whose client leaves while it opens."
        opening = None

        def __enter__(self):
            Slow.loop.call_soon_threadsafe(Slow.opening.set)
            Slow.left.wait()
            transaction.atomic().__enter__()

    @app.get("/left_while_opening")
    async def left_while_opening() -> None:
        await sync_to_async(Slow().__enter__)()

    @app.get("/left_while_waiting")
    async def left_while_waiting() -> None:
        await Group.objects.acount()
        Slow.opening.set()
        await asyncio.Event().wait()
"""

LEFTOVERS = [
    *("open_transaction", "two_transactions", "no_autocommit", "fails", "fails_in_transaction", "failing_stream"),
    *("left_while_opening", "left_while_waiting"),
]


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return site(tmp_path_factory.mktemp("threads"), MAIN)


@pytest.mark.parametrize("age", ["0", "60", "None"])
def test_the_next_request_is_not_concerned(folder: Path, age: str) -> None:
    django, ours = both(
        folder,
        f"""
        from django.db import connections
        from unchained._patches.asgiref import _workers
        connections.settings["default"]["CONN_MAX_AGE"] = {age}

        async def one(handler, path):
            main.Slow.loop, main.Slow.opening = asyncio.get_running_loop(), asyncio.Event()
            main.Slow.left = threading.Event()
            asked = alone(handler, path, leave=main.Slow.opening if "left" in path else None)
            if "left" in path:
                await main.Slow.opening.wait()
                for _ in range(20):
                    await asyncio.sleep(0)
                main.Slow.left.set()
            return await asked

        async def everything(handler):
            found = {{}}
            for path in {LEFTOVERS}:
                _workers.clear()
                first = await one(handler, "/failing_stream" if "stream" in path else f"/api/{{path}}")
                found[path] = [first, *[await alone(handler, "/api/count") for _ in range(3)]]
            return found
        """,
    )
    assert ours == django
    assert all(answers[1:] == [[200, "0"]] * 3 for answers in ours.values())


@pytest.mark.parametrize(
    "path", ["/api/count", "/api/acount", *(f"/api/{name}" for name in LEFTOVERS[:5]), "/failing_stream"]
)
def test_no_connection_waits_with_its_thread(folder: Path, path: str) -> None:
    """`CONN_MAX_AGE` is 0: they end with the request."""
    script = f"""
        from concurrent.futures import Future
        from unchained._patches import asgiref

        leave, shutdown, leaving = asgiref._leave, asgiref.RequestThread.shutdown, []

        def told(worker):
            "A thread looks at itself after the request, then waits for the next one or ends."
            try:
                leave(worker)
            finally:
                next(done for one, done in leaving if one is worker and not done.done()).set_result(None)

        def noted(self, *args, **options):
            if self.worker:
                leaving.append((self.worker, Future()))
            shutdown(self, *args, **options)

        asgiref._leave, asgiref.RequestThread.shutdown = told, noted

        async def everything(handler):
            await asyncio.gather(*(alone(handler, "{path}") for _ in range(4)))
            for _, done in leaving:
                await asyncio.wrap_future(done)
            return open_connections()
        """
    assert both(folder, script)[1] == 0


@pytest.mark.parametrize("around", ["in_a_transaction", "rolled_back", "by_hand", "ours", "steps", "with_a_table"])
def test_what_is_open_around_a_view_stays_open(folder: Path, around: str) -> None:
    script = """
        from django.contrib.auth.models import Group

        async def everything(handler):
            made.clear()
            answer = await alone(handler, "/api/view")
            count = len(made)
            kept = await sync_to_async(Group.objects.count)()
            await sync_to_async(Group.objects.all().delete)()
            return [answer, kept, count]
        """
    django, ours = both(folder, script, AROUND=around)
    assert ours == django
    assert ours[:2] == [[200, "1"], 0 if around == "rolled_back" else 1]


def test_a_query_that_comes_late_is_closed_too(folder: Path) -> None:
    script = """
        async def everything(handler):
            main.view.tasks.clear()
            await alone(handler, "/api/view")
            await asyncio.gather(*main.view.tasks)
            from django.contrib.auth.models import Group
            await sync_to_async(Group.objects.all().delete)()
            from django.db import connections
            await sync_to_async(connections.close_all)()
            return open_connections()
        """
    assert both(folder, script, AROUND="with_a_late_query")[1] == 0


@pytest.mark.parametrize("first", ["/api/plain", "/api/count", "/api/acount"])
def test_a_request_started_within_another(folder: Path, first: str) -> None:
    """uvicorn starts a request that waited for another from there: it inherits its context, and not its thread."""
    script = f"""
        async def everything(handler):
            tasks = []

            def following():
                if len(tasks) < 4:
                    tasks.append(asyncio.create_task(ask(handler, "/api/acount", sending=following)))

            answers = [await ask(handler, "{first}", sending=following)]
            for task in tasks:
                answers.append(await task)
            return [answers, open_connections()]
        """
    django, ours = both(folder, script)
    assert ours[0] == django[0]
    assert ours[1] == 0  # Django 6.1 leaves one


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork here")
def test_a_forked_process_has_its_own_threads(folder: Path) -> None:
    script = f"""{ASK}
import signal
from unchained._patches.asgiref import _workers
from django.contrib.auth.hashers import acheck_password, make_password

handler = Handler()
asyncio.run(ask(handler, "/api/count"))
asyncio.run(acheck_password("a", make_password("a")))
kept = len(_workers)
read, write = os.pipe()
if not (child := os.fork()):
    signal.alarm(20)  # it would wait for ever
    answer = asyncio.run(ask(handler, "/api/count"))
    asyncio.run(acheck_password("a", make_password("a")))
    os.write(write, json.dumps(answer).encode())
    os._exit(0)
os.close(write)
os.waitpid(child, 0)
result = [kept, json.loads(os.read(read, 1000) or b"null")]
"""
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [1, [200, "0"]]


def test_a_thread_still_at_work_is_not_shared(folder: Path) -> None:
    """The request has ended, and its sync code goes on: its thread goes to no one before."""
    script = f"""{ASK}
from asgiref.sync import ThreadSensitiveContext
from unchained._patches.asgiref import _workers, lend_thread, take_back

going, finish, seen = threading.Event(), threading.Event(), []

def work():
    going.set()
    finish.wait()
    seen.append("done")

async def request(tasks):
    async with ThreadSensitiveContext():
        thread = lend_thread()
        tasks.append(asyncio.create_task(sync_to_async(work)()))
        await asyncio.to_thread(going.wait)
        take_back(thread)

async def everything():
    tasks = []
    asked = asyncio.create_task(request(tasks))
    await asyncio.to_thread(going.wait)
    for _ in range(50):
        await asyncio.sleep(0)
    during = [asked.done(), len(_workers)]
    finish.set()
    await asked
    return [during, seen]

result = asyncio.run(everything())
"""
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [[False, 0], ["done"]]


def test_a_new_loop_from_bridged_code(folder: Path) -> None:
    script = f"""{ASK}
from asgiref.sync import async_to_sync
from unchained.asyncdb.bridge import spawn
from unchained.asyncdb.scopes import current

async def where():
    return [id(asyncio.get_running_loop()), current.get()]

async def everything():
    here = id(asyncio.get_running_loop())
    same = await spawn(lambda: async_to_sync(where)())
    other = await spawn(lambda: async_to_sync(where, force_new_loop=True)())
    return [same[0] == here, other[0] == here, other[1]]

result = asyncio.run(everything())
"""
    assert probe(folder, script, PYTHONWARNINGS="ignore") == [True, False, None]
