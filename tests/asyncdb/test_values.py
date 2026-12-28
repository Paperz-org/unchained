"""What asyncpg gives and refuses is what psycopg does: each query is asked to both."""

import asyncio
import datetime
import enum
import json
import os
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from ipaddress import ip_address, ip_interface
from typing import Any
from zoneinfo import ZoneInfo

import psycopg
import pytest
from django.conf import settings
from django.contrib.auth.models import Group, User
from django.db import DatabaseError, InterfaceError, ProgrammingError, connection, connections, models
from django.db.backends.postgresql.psycopg_any import DateRange, DateTimeTZRange, Inet, Jsonb, NumericRange
from django.db.models import Count, F, Value
from django.db.models.functions import Cast, Concat
from psycopg import sql
from psycopg.types.multirange import Multirange

from unchained.asyncdb import atomic, run_sync

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.environ["DATABASE"] != "postgresql", reason="asks PostgreSQL"),
]


class Colour(enum.Enum):
    RED = "red"


class Text(str):
    pass


UTC = datetime.UTC
PARIS = ZoneInfo("Europe/Paris")
WHEN = datetime.datetime(2026, 12, 26, 9, 30, 1, 123456, tzinfo=UTC)
DAY = datetime.date(2026, 12, 26)
VALUES: list[Any] = [
    None,
    True,
    False,
    0,
    -1,
    32767,
    32768,
    -32769,
    2**31,
    2**63 - 1,
    2**63,
    10**40,
    1.5,
    -0.0,
    1e300,
    float("inf"),
    float("nan"),
    Decimal("1.50"),
    Decimal("-1E+5"),
    Decimal("NaN"),
    Decimal("0.000001"),
    "",
    "é ' \\ %s 🎉",
    "12",
    Text("sub"),
    Colour.RED,
    b"\x00'\\\xff",
    bytearray(b"a"),
    memoryview(b"b"),
    DAY,
    datetime.date(1, 1, 1),
    datetime.date(9999, 12, 31),
    WHEN,
    WHEN.replace(tzinfo=None),
    WHEN.astimezone(PARIS),
    datetime.time(9, 30),
    datetime.time(9, 30, tzinfo=UTC),
    datetime.timedelta(days=-3, seconds=5, microseconds=7),
    datetime.timedelta(days=4000),
    uuid.UUID(int=5),
    ip_address("10.0.0.1"),
    ip_interface("10.0.0.1/8"),
    ip_address("::1"),
    Jsonb({"a": [1, None, "é"]}),
    Jsonb(None),
    [1, 2, None],
    [70000, 1],
    ["a", 'b"c', None],
    ["a", "b"],
    ["a b", "", "NULL", "null", "{}", ",", "\\", "\n", " ", "é\u2003", "x"],
    ['"'],
    [["a", None], ["b c", '"']],
    [None, "a"],
    [Text("sub"), "a"],
    [Jsonb({"a": ['"', "\\", "\u0000"]}), Jsonb(None)],
    [memoryview(b"a"), b"\\"],
    ["a\x00b"],
    [[1, 2], [3, 4]],
    [DAY],
    [WHEN],
    [1.5],
    [Decimal("1.5")],
    [uuid.UUID(int=5)],
    [],
    [None],
    [True],
    [Colour.RED],
    [b"\x00'\\"],
    psycopg.Binary(b"\x00'\\"),
    NumericRange(1, 5),
    NumericRange(None, 5, "(]"),
    NumericRange(empty=True),
    DateRange(DAY, None),
    DateTimeTZRange(WHEN, None),
    [NumericRange(1, 2)],
    Multirange([NumericRange(1, 2)]),
    (1, "a"),
]

READ = [
    "1::smallint",
    "1::bigint",
    "1.1::real",
    "1.1::double precision",
    "'a'::char(3)",
    "'a'::\"char\"",
    "'n'::name",
    "'12:00+02'::timetz",
    "'24:00'::time",
    "'1 mon 2 days 03:04:05.6'::interval",
    "'-1 year'::interval",
    "'2 years 3 months'::interval",
    "'10.0.0.1'::inet",
    "'10.0.0.0/8'::cidr",
    "'08:00:2b:01:02:03'::macaddr",
    "'(1,2)'::point",
    "'<(1,2),3>'::circle",
    "'101'::bit(3)",
    "'101'::varbit",
    "'{\"a\": 1}'::json",
    "'{\"a\": 1.10}'::jsonb",
    "'<a/>'::xml",
    "12.5::money",
    "'a b'::tsvector",
    "'a & b'::tsquery",
    "null::int",
    "'{1,null}'::int[]",
    "'{{a,b},{c,d}}'::text[]",
    "'{}'::int[]",
    "'{2020-01-01 00:00+02}'::timestamptz[]",
    "'[1,3)'::int4range",
    "'{[1,3)}'::int4multirange",
    "'[2020-01-01 00:00+02,)'::tstzrange",
    "row(1,'a',null)",
    "array[row(1,'b')]",
    "pg_sleep(0)",
    "'pg_class'::regclass",
    "1::oid",
    "'infinity'::float",
    "'NaN'::numeric",
    "'Infinity'::numeric",
    "'2020-06-01 12:00+00'::timestamptz",
    "'2020-06-01 12:00'::timestamp",
    "'\\x00ff'::bytea",
    "'0/16B3748'::pg_lsn",
    "1.10::numeric(10,3)",
    "'x'::unknown",
    "'a'",
    "array['10.0.0.1'::inet]",
    "'00000000-0000-0000-0000-000000000005'::uuid",
    "'{12:00}'::time[]",
]

DRIVER = settings.DATABASES["default"].get("OPTIONS", {}).get("driver")
only_asyncpg = pytest.mark.skipif(DRIVER == "psycopg", reason="SQLAlchemy's cursor for psycopg tells less")
told_types = pytest.mark.skipif(DRIVER == "psycopg", reason="how asyncpg asks")

Ask = Callable[[Any], Any]


def told(ask: Ask, using: str = "default") -> Any:
    """What a query gives, or how it fails."""
    used = connections[using]
    try:
        with used.cursor() as cursor:
            found = ask(cursor)
        return repr(found)
    except (DatabaseError, psycopg.Error) as error:
        cause: Any = error.__cause__ if isinstance(error, DatabaseError) else error
        return type(error), type(cause), cause.sqlstate, cause.diag.message_primary
    except (TypeError, ValueError, ArithmeticError) as error:
        return type(error), str(error)
    finally:
        if using == "default":
            used.close()


async def same(ask: Ask) -> Any:
    [ours, django] = await run_sync(told, ask), await asyncio.to_thread(told, ask)
    assert ours == django
    return ours


@pytest.mark.parametrize("value", VALUES, ids=lambda value: repr(value)[:40])
async def test_a_parameter(value: Any) -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("select %s", [value])
        return cursor.fetchall()

    await same(ask)
    await same(lambda cursor: [cursor.execute("select pg_typeof(%s)::text", [value]), cursor.fetchall()][1])


@pytest.mark.parametrize("value", VALUES, ids=lambda value: repr(value)[:40])
@told_types
async def test_a_parameter_whose_type_is_told(value: Any) -> None:
    """As with `server_side_binding`, which is how the queries of Django are asked."""

    def ask(cursor: Any) -> Any:
        real = cursor.cursor
        if hasattr(real, "is_typed"):
            real.is_typed = True
        else:
            from psycopg import Cursor

            real = Cursor(real.connection)
        real.execute("select %s, pg_typeof(%s)::text", (value, value))
        return real.fetchall()

    await same(ask)


@pytest.mark.parametrize("expression", READ)
async def test_a_value_read(expression: str) -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute(f"select {expression} as found")
        [column] = cursor.description
        return column.name, column.type_code, cursor.fetchall()

    await same(ask)


COLUMNS = {
    "smallint": 5,
    "integer": 5,
    "bigint": 5,
    "numeric(5,2)": Decimal("1.5"),
    "double precision": 1.5,
    "real": 1.5,
    "text": "5",
    "varchar(5)": "5",
    "char(5)": "5",
    "boolean": True,
    "date": DAY,
    "time": datetime.time(9),
    "timestamp": WHEN.replace(tzinfo=None),
    "timestamptz": WHEN,
    "interval": datetime.timedelta(1),
    "uuid": uuid.UUID(int=5),
    "bytea": b"a",
    "inet": Inet("10.0.0.1"),
    "jsonb": Jsonb([1]),
    "json": Jsonb([1]),
    "integer[]": [1],
    "text[]": ["a"],
    "int4range": NumericRange(1, 2),
}
TEXTS = [
    "5",
    "2026-12-26",
    "true",
    "1 day",
    "09:00",
    "{1,2}",
    "[1]",
    "[1,2)",
    "10.0.0.1",
    str(uuid.UUID(int=5)),
    "\\x61",
]


@pytest.mark.parametrize("kind", COLUMNS)
@told_types
async def test_a_column_given_any_value(kind: str) -> None:
    """PostgreSQL accepts the same ones: a text is read by it, an integer becomes a number..."""
    for value in [None, COLUMNS[kind], *TEXTS, 3, 1.5, Decimal("2.5"), WHEN, DAY]:

        def ask(cursor: Any, value: Any = value) -> Any:
            cursor.execute("drop table if exists given")
            cursor.execute(f"create temp table given (it {kind})")
            real = cursor.cursor
            is_ours = hasattr(real, "is_typed")
            if is_ours:
                real.is_typed = True
            else:
                from psycopg import Cursor

                real = Cursor(real.connection)
            for _ in range(2):
                real.execute("insert into given values (%s)", (value,))
            real.execute("select it, (select count(*) from given where it::text = it::text) from given", ())
            return real.rowcount, real.fetchall()

        assert await run_sync(told, ask) == await asyncio.to_thread(told, ask), value


async def test_other_ways_to_ask() -> None:
    asked: list[tuple[Any, Any]] = [
        ("select %(b)s, %(a)s, %(b)s", {"a": 1, "b": "x"}),
        ("select '%%', %s", [1]),
        ("select '100%'", None),
        ("select '%%'", []),
        ("select interval %s", ["1 day"]),
        ("select 1 where 'a' like 'a%'", [1]),
        ("select %s, %s", [1]),
        ("select 1", [1]),
        ("select a + %s from generate_series(1, 2) a group by a + %s order by 1", [1, 1]),
        (b"select 1", None),
        (sql.SQL("select {}, {}").format(sql.Literal("a'b"), sql.Identifier("a")), None),
        ("  -- it\n /* is */ (select 1)", None),
        ("nothing", None),
        ("select nothing", None),
        ("select 1/0", None),
        ("select %s", ["\x00"]),
        ("select 1 as a, 2 as a", None),
        ("select", None),
        ("", None),
        ("select 1; select 2, 'a;b'; select ';' -- ;", None),
        ("select 1; select nothing; select 2", None),
        ("values (1), (2)", None),
        ("show server_encoding", None),
        ("do $$ begin perform 1; perform 2; end $$; select 3", None),
        ("explain select 1", None),
        ("set local statement_timeout = '1s'", None),
        (
            "drop table if exists a; create temp table a (b int); insert into a values (%s), (%s); select * from a",
            [1, 2],
        ),
        ("select 1 limit %s", [None]),
    ]
    for query, params in asked:

        def ask(cursor: Any, query: Any = query, params: Any = params) -> Any:
            cursor.execute(query, params)
            found = []
            while True:
                rows = cursor.fetchall() if cursor.description is not None else None
                found.append((cursor.rowcount, rows))
                if not cursor.nextset():
                    return found

        assert await run_sync(told, ask) == await asyncio.to_thread(told, ask), query


async def test_counts_and_reading() -> None:
    def ask(cursor: Any) -> Any:
        seen: list[Any] = [cursor.rowcount, cursor.description]
        cursor.execute("drop table if exists a")
        cursor.execute("create temp table a (b int unique, c text)")
        seen.append(cursor.rowcount)
        cursor.executemany("insert into a values (%s, %s)", [(1, "x"), (2, None), (3, "%")])
        seen.append(cursor.rowcount)
        for query in ("update a set b = b + 10", "delete from a where b = 11", "select * from a order by b"):
            cursor.execute(query)
            seen.append(cursor.rowcount)
        seen += [cursor.fetchone(), cursor.fetchmany(5), cursor.fetchone(), cursor.fetchall()]
        cursor.execute("insert into a values (20, 'z') on conflict do nothing returning b, c")
        seen += [cursor.rowcount, [*cursor]]
        cursor.execute("delete from a")
        if DRIVER == "asyncpg":  # nothing with SQLAlchemy's cursor for psycopg
            with pytest.raises(DatabaseError):
                cursor.fetchone()
        return seen

    await same(ask)


async def test_the_details_of_an_error() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("drop table if exists a")
        cursor.execute("create temp table a (b int constraint only_one unique, c int not null)")
        cursor.execute("insert into a values (1, 1)")
        found = []
        for query in ("insert into a values (1, 1)", "insert into a values (2, null)", "selec", "select a.x from a"):
            try:
                cursor.execute(query)
            except DatabaseError as error:
                cause: Any = error.__cause__
                diag = cause.diag
                found.append(
                    (
                        type(cause),
                        cause.sqlstate,
                        diag.sqlstate,
                        diag.constraint_name,
                        diag.table_name,
                        diag.column_name,
                        diag.message_primary,
                        diag.message_detail,
                        diag.message_hint,
                        diag.severity,
                        diag.statement_position,
                        diag.source_function,
                        [line for line in str(error).split("\n") if line[:4] != "LINE" and line.strip(" ^")],
                    )
                )
        return found

    assert "only_one" in await same(ask)


async def test_the_connection_tells_the_same() -> None:
    def ask(_: Any) -> Any:
        wrapper: Any = connection
        info = wrapper.connection.info
        return (
            info.server_version,
            info.backend_pid > 0,
            info.parameter_status("TimeZone"),
            info.parameter_status("nothing"),
            info.transaction_status,
            wrapper.is_usable(),
            wrapper.pg_version,
            wrapper.get_autocommit(),
        )

    await same(ask)


@pytest.mark.parametrize("zone", ["Europe/Paris", "America/New_York"])
async def test_another_time_zone(zone: str, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = connections["other"].settings_dict
    monkeypatch.setitem(settings, "TIME_ZONE", zone)

    def ask(cursor: Any) -> Any:
        when = "'2020-06-01 12:00+00'::timestamptz"
        cursor.execute(f"select {when}, array[{when}], tstzrange({when}, null), %s", [WHEN])
        return cursor.fetchall()

    def fresh() -> Any:
        used = connections["other"]
        used.close()
        used.close_pool()  # type: ignore[attr-defined]  # that of Django
        for name in ("timezone", "timezone_name"):
            vars(used).pop(name, None)
        try:
            return told(ask, "other")
        finally:
            for name in ("timezone", "timezone_name"):
                vars(used).pop(name, None)
            used.close()
            used.close_pool()  # type: ignore[attr-defined]

    options = settings["OPTIONS"]
    monkeypatch.setitem(settings, "OPTIONS", {**options, "application_name": zone})  # another pool
    from unchained.asyncdb.pools import close_pools

    await close_pools()
    ours, django = await run_sync(fresh), await asyncio.to_thread(fresh)
    await close_pools()
    assert ours == django
    assert zone in ours


# Django's own queries


async def test_a_text_for_another_type() -> None:
    found = await User.objects.acreate(username="ann", date_joined=WHEN)
    same_day = User.objects.extra(where=["date_joined::date = %s"], params=["2026-12-26"])
    assert [user.pk async for user in same_day] == [found.pk]
    value: Any = Cast(Value("12"), models.IntegerField())
    annotated: Any = User.objects.annotate(it=value)
    assert (await annotated.aget()).it == 12


async def test_the_same_parameter_in_two_places() -> None:
    await Group.objects.abulk_create([Group(name=name) for name in ("a", "b")])
    query: Any = Group.objects.annotate(it=Concat("name", Value("!"))).values("it").annotate(count=Count("pk"))
    assert [row["it"] async for row in query.order_by("it")] == ["a!", "b!"]
    distinct: Any = Group.objects.annotate(it=Concat("name", Value("!"))).values_list("it", flat=True).distinct()
    assert [it async for it in distinct.order_by(Concat("name", Value("!")))] == ["a!", "b!"]


async def test_postgres_lookups() -> None:
    from django.contrib.postgres.aggregates import ArrayAgg, StringAgg
    from django.contrib.postgres.search import SearchQuery, SearchVector

    await Group.objects.abulk_create([Group(name=name) for name in ("big cat", "dog")])
    assert (await Group.objects.aaggregate(names=ArrayAgg("name", order_by="name")))["names"] == ["big cat", "dog"]
    joined: Any = StringAgg("name", ", ", order_by="name")
    assert (await Group.objects.aaggregate(names=joined))["names"] == "big cat, dog"
    found: Any = Group.objects.annotate(search=SearchVector("name")).filter(search=SearchQuery("cat"))
    assert [group.name async for group in found] == ["big cat"]
    assert [group.name async for group in Group.objects.filter(name__in=["dog", None])] == ["dog"]


def change(query: str) -> None:
    """By another connection."""
    with connection.cursor() as cursor:
        cursor.execute(query)
    connection.close()


async def test_a_schema_that_changes() -> None:
    async def names() -> list[Any]:
        return [name async for name in Group.objects.filter(name__gte="0").values_list("name", flat=True)]

    await Group.objects.acreate(name="1")
    assert await names() == ["1"]
    await asyncio.to_thread(change, "alter table auth_group alter column name type text")
    try:
        assert await names() == ["1"]
        assert await names() == ["1"]
    finally:
        await asyncio.to_thread(change, "alter table auth_group alter column name type varchar(150)")
    assert await names() == ["1"]


async def test_copy_rows() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("drop table if exists a")
        cursor.execute("create temp table a (b int, c text, d timestamptz)")
        with cursor.copy("copy a from stdin") as copy:
            copy.write_row((1, "é\t\n\\", WHEN))
            copy.write_row((None, None, None))
            copy.write("3\tx\t\\N\n")
        with cursor.copy("copy a to stdout") as copy:
            copy.set_types(["int4", "text", "timestamptz"])
            rows = [*copy.rows()]
        with cursor.copy("copy a to stdout") as copy:
            return rows, [bytes(line) for line in copy]

    await same(ask)


async def test_the_sizes_of_columns() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("drop table if exists sized")
        cursor.execute(
            "create temp table sized (a varchar(7), b numeric(6,1), c int not null, d text, e char(3), f inet)"
        )
        return connection.introspection.get_table_description(cursor, "sized")

    await same(ask)


async def test_the_types_of_columns() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("select 1 as a, 'x'::text, array[1], now(), '{}'::jsonb, null::pg_lsn, null::pg_class")
        return [(column.name, column.type_display, len(column)) for column in cursor.description]

    await same(ask)


async def test_queries_are_logged() -> None:
    def ask(cursor: Any) -> Any:
        connection.force_debug_cursor = True
        try:
            with connection.cursor() as logged:
                logged.execute("select %s", ["a'b"])
            return [query["sql"] for query in connection.queries]
        finally:
            connection.force_debug_cursor = False
            connection.queries_log.clear()

    assert "a''b" in await same(ask)


async def test_expressions_on_the_server() -> None:
    await Group.objects.abulk_create([Group(name=f"g{number}") for number in range(5)])
    await Group.objects.filter(name="g1").aupdate(name=Concat(F("name"), Value("!")))
    assert await Group.objects.filter(name__endswith="!").acount() == 1
    assert json.loads(await run_sync(lambda: Group.objects.filter(name="g2").explain(format="json")))


async def test_a_literal_of_django_itself() -> None:
    from psycopg.sql import quote

    def ask(cursor: Any) -> Any:
        values = [b"\x00 text'\\", "a\\b'", 5, WHEN, [1, 2]]
        cursor.execute(f"select {', '.join(quote(value, connection.connection) for value in values)}")
        found = [*cursor.fetchone()]
        return bytes(found[0]), found[1:3]

    await same(ask)


@pytest.fixture
def table() -> Iterator[None]:
    change("drop table if exists moved; create table moved (code varchar(9), other int)")
    yield
    change("drop table moved")


READ_IT = "select * from moved where code = %s"


async def read(param: str = "5") -> list[Any]:
    """As Django does what it compiles."""

    def ask() -> list[Any]:
        with connection.cursor() as cursor:
            real: Any = cursor.cursor
            if DRIVER == "asyncpg":
                real.is_typed = True
            cursor.execute(READ_IT, [param])
            return [*cursor.fetchall()]

    return await run_sync(ask)


CHANGED = [
    ("alter table moved add column more int", [("5", 1, None)]),
    ("alter table moved drop column other", [("5",)]),
    # the parameter was a text, and an integer has no operator for it
    ("alter table moved alter column code type int using code::int", [(5, 1)]),
    ("drop table moved; create table moved (code int, other int); insert into moved values (5, 1)", [(5, 1)]),
]


@pytest.mark.parametrize(("query", "after"), CHANGED)
async def test_a_table_changed_by_another_connection(query: str, after: list[Any], table: None) -> None:
    await asyncio.to_thread(change, "insert into moved values ('5', 1)")
    assert await read() == [("5", 1)]
    await asyncio.to_thread(change, query)
    assert await read() == after


@pytest.mark.parametrize(("query", "after"), CHANGED)
async def test_a_table_changed_before_a_transaction(query: str, after: list[Any], table: None) -> None:
    await asyncio.to_thread(change, "insert into moved values ('5', 1)")
    assert await read() == [("5", 1)]
    await asyncio.to_thread(change, query)
    async with atomic():
        assert await read() == after
        await Group.objects.acreate(name="kept")
    assert await Group.objects.acount() == 1


@told_types
async def test_a_table_changed_during_a_transaction(table: None) -> None:
    """It fails, and only once for all connections: what the transaction has done cannot be done again."""

    async def use(*, is_first: bool) -> list[Any]:
        async with atomic():
            if not is_first:
                await Group.objects.acreate(name="lost")
            return await read()

    await asyncio.to_thread(change, "insert into moved values ('5', 1)")
    await asyncio.gather(*[use(is_first=False) for _ in range(4)], return_exceptions=True)
    await Group.objects.all().adelete()
    await asyncio.gather(*[use(is_first=True) for _ in range(4)])
    await asyncio.to_thread(change, "alter table moved add column more int")
    with pytest.raises(DatabaseError, match="cached statement plan is invalid"):
        await use(is_first=False)
    assert not await Group.objects.aexists()
    assert await asyncio.gather(*[read() for _ in range(4)]) == [[("5", 1, None)]] * 4


async def test_a_table_changed_by_the_same_transaction(table: None) -> None:
    async with atomic():
        assert await read() == []
        await run_sync(lambda: connection.cursor().execute("alter table moved add column more int"))
        await run_sync(lambda: connection.cursor().execute("insert into moved values ('5', 1, 2)"))
        assert await read() == [("5", 1, 2)]


@pytest.mark.parametrize("query", ["deallocate all", "discard all"])
async def test_statements_that_the_server_no_longer_has(query: str) -> None:
    async def names() -> list[Any]:
        return [name async for name in Group.objects.filter(name="1").values_list("name", flat=True)]

    await Group.objects.acreate(name="1")
    assert await names() == ["1"]
    await run_sync(lambda: connection.cursor().execute(query))
    assert await names() == ["1"]
    # without a word to us
    await run_sync(lambda: connection.cursor().execute("do $$ begin execute 'deallocate all'; end $$"))
    assert await names() == ["1"]


async def test_errors_have_the_class_of_their_code() -> None:
    codes = [
        "P0001",
        "P1234",
        "ZZ123",
        "0A000",
        "21000",
        "22012",
        "22P02",
        "23000",
        "23001",
        "23502",
        "23503",
        "23505",
        "23514",
        "23P01",
        "24000",
        "25006",
        "25P01",
        "26000",
        "27000",
        "28000",
        "28P01",
        "2B000",
        "2D000",
        "2F000",
        "34000",
        "38000",
        "39000",
        "3B001",
        "3D000",
        "3F000",
        "40001",
        "40P01",
        "42501",
        "42601",
        "42703",
        "42P01",
        "44000",
        "53000",
        "53300",
        "54000",
        "55000",
        "55P03",
        "57000",
        "57014",
        "58000",
        "F0000",
        "HV000",
        "P0002",
        "XX000",
        "XX001",
    ]
    for code in codes:
        query = f"do $$ begin raise exception 'no' using errcode = '{code}', detail = 'more', hint = 'try'; end $$"

        def ask(cursor: Any, query: str = query) -> Any:
            cursor.execute(query)

        assert await run_sync(told, ask) == await asyncio.to_thread(told, ask), code


# What a cursor tells


@only_asyncpg
async def test_what_a_cursor_tells() -> None:
    def ask(cursor: Any) -> Any:
        told: list[Any] = []
        for query, params in (
            ("select n from generate_series(1, 5) n where n > %s", [1]),
            ("select 1 where false", None),
        ):
            cursor.execute(query, params)
            told.append((cursor.rownumber, cursor.rowcount, cursor.statusmessage, cursor.fetchone(), cursor.rownumber))
            told.append((cursor.fetchmany(2), cursor.rownumber, cursor.fetchall(), cursor.fetchone()))
        cursor.execute("select %s::text", ["it's"])
        return told, cursor._query.query.decode()

    assert "SELECT 4" in str(await same(ask))


async def test_a_cursor_that_is_closed() -> None:
    def ask(cursor: Any) -> Any:
        cursor.close()
        with pytest.raises(InterfaceError, match="the cursor is closed"):
            cursor.execute("select 1")

    await same(ask)


@pytest.mark.parametrize("params", [[1], [1, 2, 3], []])
async def test_as_many_parameters_as_places(params: list[int]) -> None:
    def ask(cursor: Any) -> None:
        with pytest.raises(ProgrammingError, match=f"has 2 placeholders but {len(params)} parameters"):
            cursor.execute("select %s, %s", params)

    await same(ask)


@only_asyncpg
async def test_a_statement_with_no_rows_and_several_at_once() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("create temp table several (n int); insert into several values (1), (2); select n from several")
        return cursor.fetchall()

    await same(ask)


@pytest.mark.parametrize("day", ["infinity", "-infinity", "20000-01-01 00:00+00"])
async def test_a_date_that_python_does_not_have(day: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def ask(cursor: Any) -> Any:
        used: Any = cursor.db
        vars(used).update(timezone=PARIS, timezone_name="Europe/Paris")
        used.ensure_timezone()
        try:
            with used.cursor() as other:
                other.execute("select %s::timestamptz", [WHEN])
                assert other.fetchone()[0].tzinfo is not UTC
                other.execute(f"select '{day}'::timestamptz")
                return other.fetchall()
        finally:
            vars(used).update(timezone=UTC, timezone_name="UTC")

    with monkeypatch.context() as patched:  # not for what comes next: a thread may be new, with its own connection
        patched.setitem(connections["default"].settings_dict, "TIME_ZONE", "Europe/Paris")
        await same(ask)
    assert "datetime.timezone.utc" in await same(  # it is back
        lambda cursor: [cursor.execute("select %s::timestamptz", [WHEN]), cursor.fetchall()][1]
    )


@told_types
async def test_a_text_with_a_zero_byte() -> None:
    def ask(_: Any) -> Any:
        return User.objects.filter(username="a\x00b").exists()

    await same(ask)


async def test_a_transaction_written_by_hand() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("begin; create temp table by_hand (n int) on commit drop; insert into by_hand values (1)")
        cursor.execute("select n from by_hand")
        found = cursor.fetchall()
        cursor.execute("rollback")
        return found

    await same(ask)


async def test_a_copy_that_fails() -> None:
    def ask(cursor: Any) -> Any:
        cursor.execute("create temp table numbers (n int)")
        with cursor.copy("copy numbers from stdin") as copy:
            copy.write_row(("not a number",))

    assert "InvalidTextRepresentation" in str(await same(ask))


@only_asyncpg
async def test_a_reading_by_parts_of_a_cursor() -> None:
    def ask(_: Any) -> Any:
        used: Any = connection
        with used.chunked_cursor() as cursor:
            cursor.execute("select n from generate_series(1, 250) n")
            first = cursor.fetchone(), cursor.fetchmany(3)
            return first, sum(n for (n,) in cursor), cursor.fetchall()

    assert "((1,), [(2,), (3,), (4,)])" in await same(ask)


@told_types
async def test_as_many_parameters_as_places_with_types() -> None:
    def ask(cursor: Any) -> None:
        cursor.cursor.is_typed = True
        with pytest.raises(ProgrammingError, match="has 2 placeholders but 1 parameters"):
            cursor.execute("select %s, %s", [1])

    await run_sync(told, ask)


@only_asyncpg
def test_the_errors_are_those_of_psycopg() -> None:
    asyncpg = pytest.importorskip("asyncpg")
    from unchained.asyncdb.postgresql.asyncpg_driver import _error

    for error, kind in (
        (asyncpg.InterfaceError("connection is closed"), psycopg.OperationalError),
        (asyncpg.InterfaceError("cannot do that"), psycopg.InterfaceError),
        (asyncpg.InternalClientError("got lost"), psycopg.InternalError),
        (asyncpg.UniqueViolationError("twice"), psycopg.errors.UniqueViolation),
        (TimeoutError(), psycopg.errors.ConnectionTimeout),
        (ValueError("not a number"), psycopg.DataError),
        (OSError("no route"), psycopg.OperationalError),
    ):
        assert type(_error(error)) is kind
