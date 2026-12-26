"""What must hold whatever the engine: Django's ORM, transactions and tasks."""

import asyncio
import os
import threading
from collections.abc import Iterator
from contextlib import closing, suppress
from importlib import import_module
from typing import Any

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ImproperlyConfigured, SynchronousOnlyOperation
from django.db import IntegrityError, connection, connections, transaction
from django.db.models import Count, Prefetch
from django.db.models.signals import post_save
from django.utils.connection import ConnectionDoesNotExist

from unchained.asyncdb import atomic, run_sync

ENGINE = os.environ["DATABASE"]
DRIVER = settings.DATABASES["default"].get("OPTIONS", {}).get("driver")
HAS_DRIVER = ENGINE != "sqlite3"
SLEEP = {"postgresql": "(select pg_sleep({})) is not null", "mysql": "sleep({}) = 0"}.get(ENGINE, "")
needs_driver = pytest.mark.skipif(not HAS_DRIVER, reason="SQLite does not wait")
only_postgresql = pytest.mark.skipif(ENGINE != "postgresql", reason="asks PostgreSQL")
pytestmark = pytest.mark.asyncio


async def names(**filters: Any) -> list[str]:
    return [group.name async for group in Group.objects.filter(**filters).order_by("name")]


async def fill(count: int) -> None:
    await Group.objects.abulk_create([Group(name=f"g{number:03}") for number in range(count)])


@pytest.fixture
def receivers() -> Iterator[Any]:
    added: list[Any] = []

    def connect(receiver: Any) -> None:
        added.append(receiver)
        post_save.connect(receiver, sender=Group)

    yield connect
    for receiver in added:
        post_save.disconnect(receiver, sender=Group)


# Django's ORM


async def test_an_object_is_written_and_read() -> None:
    user = await User.objects.acreate(username="ann")
    user.first_name = "Ann"
    await user.asave()
    await user.arefresh_from_db()
    assert user.first_name == "Ann"
    assert user.date_joined.tzinfo
    await user.adelete()
    assert not await User.objects.aexists()


async def test_relations() -> None:
    await fill(3)
    user = await User.objects.acreate(username="ann")
    await user.groups.aadd(*[group async for group in Group.objects.all()])
    ordered = Prefetch("groups", Group.objects.order_by("-name"))
    [read] = [user async for user in User.objects.prefetch_related(ordered)]
    assert [group.name for group in read.groups.all()] == ["g002", "g001", "g000"]
    assert (await User.objects.aaggregate(count=Count("groups")))["count"] == 3
    permission = await Permission.objects.select_related("content_type").afirst()
    assert permission
    assert permission.content_type.app_label


async def test_raw_sql() -> None:
    await fill(20)
    found = Group.objects.raw("select * from auth_group where name like %s", ["g01%"])
    assert len([group async for group in found]) == 10


async def test_bytes_and_text_are_given_as_they_are() -> None:
    def echo(value: Any) -> Any:
        with connection.cursor() as cursor:
            cursor.execute("select %s", [value])
            return cursor.fetchone()[0]

    assert bytes(await run_sync(echo, b"\x00'\\\xff")) == b"\x00'\\\xff"
    assert await run_sync(echo, "é ' \\ %s 🎉") == "é ' \\ %s 🎉"


async def test_a_lazy_query_is_still_refused_in_async_code() -> None:
    with pytest.raises(SynchronousOnlyOperation):
        list(Group.objects.all())


@needs_driver
async def test_the_connection_of_a_transaction_is_not_for_async_code() -> None:
    async with atomic():
        cursor = await run_sync(connection.cursor)
        with pytest.raises(SynchronousOnlyOperation, match="run_sync"):
            cursor.cursor.execute("select 1")
        assert await run_sync(connection.is_usable)


async def test_many_rows_are_read_by_parts() -> None:
    await fill(300)
    assert len([group async for group in Group.objects.aiterator(chunk_size=50)]) == 300


async def test_a_reading_that_stops_early_gives_its_connection_back() -> None:
    await fill(60)
    for _ in range(12):  # more than the pool has
        async for _group in Group.objects.aiterator(chunk_size=20):
            break
    assert await Group.objects.acount() == 60


async def test_no_thread_is_used_with_a_driver(receivers: Any) -> None:
    threads = []

    def receiver(**_: Any) -> None:
        threads.append(threading.current_thread() is threading.main_thread())

    receivers(receiver)
    await Group.objects.acreate(name="a")
    assert threads == [HAS_DRIVER]


async def test_a_signal_can_have_an_async_receiver(receivers: Any) -> None:
    seen = []

    async def receiver(instance: Group, **_: Any) -> None:
        seen.append(await Group.objects.filter(pk=instance.pk).aexists())

    receivers(receiver)
    async with atomic():
        await Group.objects.acreate(name="a")
    assert seen == [True]


# what only PostgreSQL has


@only_postgresql
async def test_copy() -> None:
    def there_and_back() -> list[bytes]:
        with connection.cursor() as cursor:
            with cursor.copy("copy auth_group (name) from stdin") as copy:
                for name in ("a", "b"):
                    copy.write_row([name])
            with cursor.copy("copy (select name from auth_group order by name) to stdout") as copy:
                return [bytes(row) for row in copy]

    assert await run_sync(there_and_back) == [b"a\n", b"b\n"]


@only_postgresql
async def test_a_function_of_the_database() -> None:
    def call() -> Any:
        with connection.cursor() as cursor:
            cursor.callproc("upper", ["dune"])
            return cursor.fetchone()[0]

    assert await run_sync(call) == "DUNE"


@only_postgresql
async def test_the_options_of_the_connection_hold() -> None:
    def level() -> Any:
        with connections["other"].cursor() as cursor:
            cursor.execute("show transaction_isolation")
            return cursor.fetchone()[0]

    async with atomic("other"):
        assert await run_sync(level) == "serializable"
    # with parameters bound by the server
    await Group.objects.using("other").abulk_create([Group(name=name) for name in "abc"])
    found = Group.objects.using("other").filter(name__gt="a").order_by("name")
    assert [group.name async for group in found.aiterator(chunk_size=1)] == ["b", "c"]


@only_postgresql
async def test_an_isolation_level_that_does_not_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        f"unchained.asyncdb.postgresql.{'asyncpg_driver' if DRIVER == 'asyncpg' else 'driver'}.connect", None
    )  # nothing to leave open
    options = connections["other"].settings_dict["OPTIONS"]
    given = options["isolation_level"]
    options["isolation_level"] = 99
    try:
        with pytest.raises(ImproperlyConfigured, match="Invalid transaction isolation level 99"):
            async with atomic("other"):
                await asyncio.gather(*[Group.objects.using("other").acount() for _ in range(2)])
    finally:
        options["isolation_level"] = given


@pytest.mark.skipif(ENGINE != "mysql", reason="aiomysql has no such step on its own")
async def test_a_connection_cut_while_it_opens_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from unchained.asyncdb.mysql.driver import _Real

    async def cut(self: Any, *_: Any) -> None:
        opened.append(self)
        raise asyncio.CancelledError

    opened: list[Any] = []
    with monkeypatch.context() as patched:
        patched.setattr(_Real, "query", cut)
        with pytest.raises(asyncio.CancelledError):
            await names()
    assert [real.closed for real in opened] == [True]
    assert await names() == []


# transactions


async def test_a_transaction_is_kept_or_not() -> None:
    async with atomic():
        await Group.objects.acreate(name="kept")
    with suppress(KeyError):
        async with atomic():
            await Group.objects.acreate(name="lost")
            assert await names() == ["kept", "lost"]
            raise KeyError
    assert await names() == ["kept"]


async def test_a_nested_one_fails_alone() -> None:
    async with atomic():
        await Group.objects.acreate(name="a")
        with pytest.raises(IntegrityError):
            async with atomic():
                await Group.objects.acreate(name="b")
                await Group.objects.acreate(name="a")
        await Group.objects.acreate(name="c")
    assert await names() == ["a", "c"]


async def test_as_a_decorator() -> None:
    @atomic
    async def add(name: str) -> None:
        await Group.objects.acreate(name=name)
        if name == "bad":
            raise KeyError

    @atomic(durable=True)
    async def add_two() -> None:
        await add("a")
        await add("b")

    await add_two()
    with pytest.raises(KeyError):
        await add("bad")
    assert await names() == ["a", "b"]


async def test_it_is_still_that_of_django_in_sync_code() -> None:
    @atomic
    def add() -> None:
        Group.objects.create(name="lost")
        raise KeyError

    with pytest.raises(KeyError):
        await run_sync(add)
    assert await names() == []


async def test_one_that_cannot_start_leaves_nothing_open() -> None:
    with pytest.raises(ConnectionDoesNotExist):
        async with atomic("missing"):
            pass
    async with atomic():
        await Group.objects.acreate(name="a")
    assert await names() == ["a"]


async def test_on_commit() -> None:
    ran = []
    async with atomic():
        transaction.on_commit(lambda: ran.append("yes"))
        assert not ran
    assert ran == ["yes"]
    with suppress(KeyError):
        async with atomic():
            transaction.on_commit(lambda: ran.append("no"))
            raise KeyError
    assert ran == ["yes"]


async def test_two_databases() -> None:
    with suppress(KeyError):
        async with atomic("other"):
            await Group.objects.using("other").acreate(name="a")
            await sync_to_async(Group.objects.using("other").create)(name="b")
            raise KeyError
    assert await Group.objects.using("other").acount() == 0


async def test_a_thread_is_part_of_the_transaction_of_its_task() -> None:
    def add() -> bool:
        with transaction.atomic():
            Group.objects.create(name="b")
        # another database, first used from here
        with transaction.atomic("other"):
            Group.objects.using("other").create(name="c")
        return Group.objects.filter(name="a").exists()

    with suppress(KeyError):
        async with atomic():
            await Group.objects.acreate(name="a")
            assert await sync_to_async(add)()
            assert await names() == ["a", "b"]
            raise KeyError
    assert await names() == []


# tasks


async def test_tasks_do_not_share_their_transactions() -> None:
    inside, seen = asyncio.Event(), asyncio.Event()

    async def add() -> None:
        async with atomic():
            await Group.objects.acreate(name="a")
            inside.set()
            await seen.wait()

    task = asyncio.create_task(add())
    await inside.wait()
    assert await names() == []
    seen.set()
    await task
    assert await names() == ["a"]


async def test_the_tasks_of_a_transaction_are_part_of_it() -> None:
    async def add(number: int) -> None:
        await Group.objects.acreate(name=f"g{number}")

    with suppress(KeyError):
        async with atomic():
            await asyncio.gather(*map(add, range(8)))
            assert await Group.objects.acount() == 8
            raise KeyError
    assert await Group.objects.acount() == 0


async def test_a_task_cannot_nest_in_the_transaction_of_another() -> None:
    async def nest() -> None:
        async with atomic():
            pass

    async with atomic():
        with pytest.raises(RuntimeError, match="savepoints would mix"):
            await asyncio.create_task(nest())


async def test_a_task_that_outlives_the_transaction_has_its_own_connection() -> None:
    over = asyncio.Event()

    async def later() -> list[str]:
        await over.wait()
        return await names()

    async with atomic():
        await Group.objects.acreate(name="a")
        task = asyncio.create_task(later())
    over.set()
    assert await task == ["a"]


async def test_cancelled_tasks_leave_nothing() -> None:
    async def add(inside: asyncio.Event) -> None:
        async with atomic():
            await Group.objects.acreate(name="a")
            inside.set()
            await asyncio.Event().wait()

    for _ in range(12):  # more than the pool has
        inside = asyncio.Event()
        task = asyncio.create_task(add(inside))
        await inside.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await names() == []


@needs_driver
async def test_a_query_cut_short_does_not_answer_the_next_one() -> None:
    await fill(3)

    async def slow() -> None:
        await Group.objects.extra(where=[SLEEP.format(5)]).afirst()

    for _ in range(12):
        task = asyncio.create_task(slow())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await names() == ["g000", "g001", "g002"]


@needs_driver
async def test_queries_wait_together() -> None:
    await Group.objects.acreate(name="a")
    loop = asyncio.get_running_loop()
    start = loop.time()
    slow = Group.objects.extra(where=[SLEEP.format(0.4)])
    await asyncio.gather(*[slow.afirst() for _ in range(5)])
    assert loop.time() - start < 1.2


@needs_driver
async def test_a_connection_the_server_closed_is_replaced() -> None:
    def close_all_others() -> None:
        with closing(connection), connection.cursor() as cursor:
            if ENGINE == "postgresql":
                cursor.execute("select pg_terminate_backend(pid) from pg_stat_activity where pid = %s", [other])
            else:
                cursor.execute(f"kill {other}")

    def identifier() -> int:
        with connection.cursor() as cursor:
            cursor.execute("select pg_backend_pid()" if ENGINE == "postgresql" else "select connection_id()")
            return int(cursor.fetchone()[0])

    other = await run_sync(identifier)
    await sync_to_async(close_all_others)()
    with suppress(Exception):  # the first to use it learns it
        await names()
    assert await names() == []
    assert await run_sync(identifier) != other


# where sync code further up holds a connection


async def test_a_transaction_of_the_thread_is_joined() -> None:
    def begin() -> None:
        block.__enter__()
        Group.objects.create(name="a")

    def undo() -> None:
        with closing(connection):
            block.__exit__(KeyError, KeyError(), None)

    block = transaction.atomic()
    await sync_to_async(begin)()
    try:
        assert await names() == ["a"]
        async with atomic():
            await Group.objects.acreate(name="b")
        assert await names() == ["a", "b"]
    finally:
        await sync_to_async(undo)()
    assert await names() == []


async def test_async_to_sync_keeps_the_connection_of_its_caller() -> None:
    def add() -> None:
        with closing(connection), transaction.atomic():
            Group.objects.create(name="a")
            assert async_to_sync(names)() == ["a"]
            transaction.set_rollback(True)

    await asyncio.to_thread(add)
    assert await names() == []


async def test_async_to_sync_from_bridged_code() -> None:
    def read() -> list[str]:
        Group.objects.create(name="a")
        return async_to_sync(names)()

    assert await run_sync(read) == ["a"]


@needs_driver
async def test_connections_are_closed_at_the_end_of_the_loop() -> None:
    def used() -> Any:
        connection.close()  # nothing yet
        with connection.cursor() as cursor:
            cursor.execute(f"select {SLEEP.format(0.05)}")
        return connection.connection

    async def several() -> list[Any]:
        found = await asyncio.gather(*[run_sync(used) for _ in range(4)])
        assert not any(real.closed for real in found)
        return found

    found = await asyncio.to_thread(lambda: asyncio.run(several()))
    assert len({id(real) for real in found}) == 4
    assert all(real.closed for real in found)


@only_postgresql
async def test_a_reading_that_stops_with_the_loop_leaves_nothing_open(monkeypatch: pytest.MonkeyPatch) -> None:
    from psycopg import AsyncConnection

    opened: list[Any] = []
    module: Any = import_module("asyncpg") if DRIVER == "asyncpg" else AsyncConnection
    connect = module.connect

    async def noted(*args: Any, **options: Any) -> Any:
        opened.append(await connect(*args, **options))
        return opened[-1]

    async def stop(turns: int) -> None:
        async def read() -> None:
            async for _group in Group.objects.aiterator(chunk_size=20):
                break

        await asyncio.gather(*[read() for _ in range(3)])
        for _ in range(turns):  # the loop ends at any moment of the clean-up
            await asyncio.sleep(0)

    await fill(60)
    monkeypatch.setattr(module, "connect", noted)
    for turns in range(25):
        await asyncio.to_thread(asyncio.run, stop(turns))
        assert all(real.is_closed() if DRIVER == "asyncpg" else real.closed for real in opened), turns
