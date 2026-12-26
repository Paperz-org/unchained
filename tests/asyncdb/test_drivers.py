"""Which driver of PostgreSQL is used, and how it connects."""

import asyncio
import os
from typing import Any

import pytest
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError, OperationalError, connection, connections

from unchained.asyncdb import run_sync

if os.environ["DATABASE"] != "postgresql":
    pytest.skip("asks PostgreSQL", allow_module_level=True)

from unchained.asyncdb.postgresql import base

DRIVER = settings.DATABASES["default"]["OPTIONS"]["driver"]
only_asyncpg = pytest.mark.skipif(DRIVER != "asyncpg", reason="needs asyncpg")
pytestmark = pytest.mark.asyncio


def wrapper(options: dict[str, Any], **given: Any) -> Any:
    return base.DatabaseWrapper({**connections["default"].settings_dict, "OPTIONS": options, **given}, "default")


@only_asyncpg
@pytest.mark.parametrize(
    ("options", "given", "driver"),
    [
        ({}, {}, "asyncpg"),
        ({"pool": True, "isolation_level": 2, "sslmode": "prefer", "application_name": "shop"}, {}, "asyncpg"),
        ({"driver": "psycopg"}, {}, "psycopg"),
        ({"service": "shop"}, {}, "psycopg"),
        ({"keepalives": 1}, {}, "psycopg"),
        ({"prepare_threshold": 5}, {}, "asyncpg"),
        ({"prepare_threshold": None}, {}, "psycopg"),
        ({}, {"DISABLE_SERVER_SIDE_CURSORS": True}, "psycopg"),
        ({"driver": "asyncpg"}, {"DISABLE_SERVER_SIDE_CURSORS": True}, "asyncpg"),
    ],
)
async def test_the_driver_that_can(options: dict[str, Any], given: dict[str, Any], driver: str) -> None:
    assert await run_sync(lambda: wrapper(options, **given).uses_asyncpg) is (driver == "asyncpg")


async def test_without_asyncpg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(base, "find_spec", lambda name: None)
    assert await run_sync(lambda: wrapper({}).uses_asyncpg) is False


async def test_sync_code_has_psycopg() -> None:
    used = connections.create_connection("default")
    assert not getattr(used, "uses_asyncpg", False)


async def test_a_driver_that_does_not_exist() -> None:
    with pytest.raises(ImproperlyConfigured, match="'pg8000' is not one of asyncpg, psycopg"):
        await run_sync(wrapper, {"driver": "pg8000"})


@only_asyncpg
async def test_an_option_that_asyncpg_does_not_have() -> None:
    def ask() -> None:
        wrapper({"driver": "asyncpg", "keepalives": 1}).ensure_connection()

    with pytest.raises(ImproperlyConfigured, match="asyncpg does not have these OPTIONS: keepalives"):
        await run_sync(ask)


async def test_the_options_are_those_of_the_connection() -> None:
    def ask() -> Any:
        used = wrapper(
            {
                "driver": DRIVER,
                "application_name": "shop",
                "options": "-c statement_timeout=1234",
                "connect_timeout": 5,
                "sslmode": "prefer",
            }
        )
        with used.cursor() as cursor:
            cursor.execute("select current_setting('application_name'), current_setting('statement_timeout')")
            found = cursor.fetchone()
        used.close()
        return found

    assert await run_sync(ask) == ("shop", "1234ms")


async def test_a_server_that_does_not_answer() -> None:
    def ask() -> None:
        wrapper({"driver": DRIVER}, HOST="127.0.0.1", PORT="1").ensure_connection()

    with pytest.raises(OperationalError):
        await run_sync(ask)


async def test_a_database_that_does_not_exist() -> None:
    def ask() -> None:
        wrapper({"driver": DRIVER}, NAME="nowhere").ensure_connection()

    with pytest.raises(OperationalError, match='database "nowhere" does not exist'):
        await run_sync(ask)


async def test_the_role_of_the_connection() -> None:
    def ask() -> Any:
        with connection.cursor() as cursor:
            cursor.execute("drop role if exists clerk")
            cursor.execute("create role clerk")
        used = wrapper({"driver": DRIVER, "assume_role": "clerk"})
        try:
            with used.cursor() as cursor:
                cursor.execute("select current_user")
                return cursor.fetchone()
        finally:
            used.close()

    assert await run_sync(ask) == ("clerk",)


@only_asyncpg
async def test_a_pooler_keeps_nothing_prepared() -> None:
    def ask() -> Any:
        used = wrapper({"driver": "asyncpg"}, DISABLE_SERVER_SIDE_CURSORS=True)
        with used.cursor() as cursor:
            for _ in range(2):
                cursor.execute("select %s", [1])
                cursor.execute("select 1")
            cursor.execute("select count(*) from pg_prepared_statements where name <> ''")
            found = cursor.fetchone()
        used.close()
        return found

    assert await run_sync(ask) == (0,)


@pytest.mark.skipif("PGBOUNCER" not in os.environ, reason="no PGBOUNCER given")
@pytest.mark.parametrize("options", [{}, {"driver": DRIVER}], ids=["chosen for it", "asked"])
async def test_behind_pgbouncer(options: dict[str, Any]) -> None:
    """More clients than it has connections, which it lends for a transaction: each has its own answers."""
    # the database of the tests could not be dropped: PgBouncer keeps its connections
    host, _, port = os.environ["PGBOUNCER"].partition(":")

    def ask(client: int) -> None:
        used = wrapper(options, NAME="postgres", HOST=host, PORT=port, DISABLE_SERVER_SIDE_CURSORS=True)
        for turn in range(15):
            with used.cursor() as cursor:
                cursor.execute("select %s, %s", [client, turn])
                assert cursor.fetchone() == (client, turn)
                cursor.execute(f"select {client}")
                assert cursor.fetchone() == (client,)
                getattr(cursor.cursor, "__dict__", {})["is_typed"] = True
                cursor.execute(f"select %s::int, {client}", [turn])
                assert cursor.fetchone() == (turn, client)
        used.close()

    await asyncio.gather(*[run_sync(ask, client) for client in range(8)])


@only_asyncpg
@pytest.mark.skipif("PGBOUNCER" not in os.environ, reason="no PGBOUNCER given")
async def test_pgbouncer_without_the_setting() -> None:
    """The answer is an error that says what to do, or the right one: never that of another client."""
    host, _, port = os.environ["PGBOUNCER"].partition(":")
    failed = []

    def ask(client: int) -> None:
        used = wrapper({"driver": "asyncpg"}, NAME="postgres", HOST=host, PORT=port)
        for turn in range(15):
            with used.cursor() as cursor:
                for typed in (True, False):
                    cursor.cursor.is_typed = typed
                    try:
                        cursor.execute(f"select %s::int, {client}", [turn])
                    except DatabaseError as error:
                        failed.append(str(error))
                    else:
                        assert cursor.fetchone() == (turn, client)
        used.close()

    await asyncio.gather(*[run_sync(ask, client) for client in range(8)])
    assert all("DISABLE_SERVER_SIDE_CURSORS=True" in error for error in failed), failed


@only_asyncpg
async def test_a_level_of_isolation_that_does_not_exist() -> None:
    with pytest.raises(ImproperlyConfigured, match="Invalid transaction isolation level 9"):
        await run_sync((await run_sync(wrapper, {"isolation_level": 9})).connect)
