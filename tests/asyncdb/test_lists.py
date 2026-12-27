"""`IN` with asyncpg: what it finds is what Django finds with psycopg, and one text does for any values."""

import asyncio
import datetime
import os
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from functools import partial
from typing import Any

import psycopg
import pytest
from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, models
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Value, When
from django.db.models.functions import Lower
from django.db.models.lookups import In

from unchained.asyncdb import atomic, run_sync

DRIVER = settings.DATABASES["default"].get("OPTIONS", {}).get("driver")
if os.environ["DATABASE"] != "postgresql" or DRIVER != "asyncpg":
    pytest.skip("asks asyncpg", allow_module_level=True)

from django.contrib.postgres.fields import ArrayField, IntegerRangeField

from unchained.asyncdb.postgresql import asyncpg_driver

pytestmark = pytest.mark.asyncio

UTC = datetime.UTC
WHEN = datetime.datetime(2026, 12, 26, 23, 30, 1, 123456, tzinfo=UTC)
DAY = datetime.date(2026, 12, 26)
PARIS = datetime.timezone(datetime.timedelta(hours=1))
MANY = 2**31 + 5


class Colour(models.TextChoices):
    RED = "red"
    BLUE = 'b"l\\ue'


class Size(models.IntegerChoices):
    SMALL = 1
    LARGE = 40_000


class Folded(models.TextField):
    """As those of `django.contrib.postgres` before Django 5.1: its extension compares without the case."""

    def db_type(self, connection: Any) -> str:
        return "citext"


class Padded(models.CharField):
    def db_type(self, connection: Any) -> str:
        return "char(8)"


class Halved(models.IntegerField):
    """One with its own values in the database."""

    def get_db_prep_value(self, value: Any, connection: Any, prepared: bool = False) -> Any:
        return super().get_db_prep_value(value and value // 2, connection, prepared)


class Even(In):
    """A lookup of a project, with its own text."""

    lookup_name = "even_in"

    def as_sql(self, compiler: Any, connection: Any) -> Any:
        sql, params = super().as_sql(compiler, connection)
        return f"({sql} AND MOD({compiler.compile(self.lhs)[0]}, 2) = 0)", params


class NotIn(In):
    lookup_name = "not_in"

    def get_rhs_op(self, connection: Any, rhs: Any) -> str:
        return f"NOT IN {rhs}"


models.IntegerField.register_lookup(Even)
models.IntegerField.register_lookup(NotIn)


class Owner(models.Model):
    id = models.AutoField(primary_key=True)
    name = models.CharField(max_length=20)

    class Meta:
        app_label = "auth"  # one that is installed, for the relations


class Thing(models.Model):
    id = models.BigAutoField(primary_key=True)
    owner = models.ForeignKey(Owner, models.CASCADE, null=True)
    small = models.SmallIntegerField(null=True)
    number = models.IntegerField(null=True)
    large = models.BigIntegerField(null=True)
    price = models.DecimalField(max_digits=30, decimal_places=2, null=True)
    ratio = models.FloatField(null=True)
    flag = models.BooleanField(null=True)
    day = models.DateField(null=True)
    hour = models.TimeField(null=True)
    when = models.DateTimeField(null=True)
    lasts = models.DurationField(null=True)
    key = models.UUIDField(null=True)
    data = models.BinaryField(null=True)
    code = models.CharField(max_length=20, null=True)
    text = models.TextField(null=True)
    folded = Folded(null=True)
    padded = Padded(max_length=8, null=True)
    halved = Halved(null=True)
    address = models.GenericIPAddressField(null=True)
    json = models.JSONField(null=True)
    numbers = ArrayField(models.IntegerField(), null=True)
    span = IntegerRangeField(null=True)

    class Meta:
        app_label = "auth"  # one that is installed, for the relations


class Pair(models.Model):
    pk = models.CompositePrimaryKey("left", "right")
    left = models.IntegerField()
    right = models.CharField(max_length=5)

    class Meta:
        app_label = "auth"  # one that is installed, for the relations


NAMES = ("small", "number", "large", "price", "ratio", "flag", "day", "hour", "when", "lasts", "key", "data", "code")
FULL = [
    dict(zip(NAMES, values, strict=True))
    for values in (
        (1, 1, 1, Decimal("1.50"), 1.5, True, DAY, datetime.time(9), WHEN, datetime.timedelta(1))
        + (uuid.UUID(int=1), b'\x00\\"', "red"),
        (2, 40_000, MANY, Decimal(-3), float("inf"), False, DAY - datetime.timedelta(1), datetime.time(10, 1, 2, 3))
        + (WHEN.replace(hour=1), datetime.timedelta(-1, 5), uuid.UUID(int=2), b"", 'b"l\\ue'),
    )
]
REST: list[dict[str, Any]] = [
    {"text": "a,b", "folded": "Ann", "padded": "x", "halved": 10, "address": "10.0.0.1", "json": {"a": 1}},
    {"text": "", "folded": "bob", "padded": "NULL", "halved": 20, "address": "::1", "json": [1]},
]
ROWS: list[dict[str, Any]] = [
    {**FULL[0], **REST[0], "numbers": [1, 2], "span": (1, 5)},
    {**FULL[1], **REST[1], "numbers": [], "span": (2, 3)},
    {},
    {"number": 3, "text": "NULL", "code": "é{} %s", "json": "x", "small": 300},
]

THINGS = Thing.objects.order_by("id")
Ask = Callable[[], Any]


@pytest.fixture(scope="module", autouse=True)
def tables(databases: None) -> Iterator[None]:
    kinds = [Owner, Thing, Pair]
    with connection.cursor() as cursor:
        cursor.execute("create extension if not exists citext")
    with connection.schema_editor() as editor:
        for kind in kinds:
            editor.create_model(kind)
    connection.close()
    yield
    with connection.schema_editor() as editor:
        for kind in reversed(kinds):
            editor.delete_model(kind)
    connection.close()


@pytest.fixture(autouse=True)
def rows(clean: None, tables: None) -> Iterator[None]:
    owners = Owner.objects.bulk_create([Owner(id=id, name=f"o{id}") for id in (1, 200, 70_000)])
    Thing.objects.bulk_create(
        [Thing(id=[1, 40_000, 3, MANY][at], owner=[*owners, None][at], **row) for at, row in enumerate(ROWS)]
    )
    Pair.objects.bulk_create([Pair(left=left, right=right) for left in (1, 2) for right in "ab"])
    connection.close()
    yield
    Pair.objects.all().delete()
    Thing.objects.all().delete()
    Owner.objects.all().delete()
    connection.close()


def told(ask: Ask) -> Any:
    try:
        found = ask()
        return repr([*found] if isinstance(found, models.QuerySet) else found)
    except (DatabaseError, psycopg.Error) as error:
        cause: Any = error.__cause__ if isinstance(error, DatabaseError) else error
        return type(error), cause.sqlstate
    except (TypeError, ValueError, ArithmeticError, ValidationError) as error:
        return type(error), str(error)
    finally:
        connection.close()


async def same(ask: Ask) -> Any:
    ours, django = await run_sync(told, ask), await asyncio.to_thread(told, ask)
    assert ours == django
    return ours


@pytest.fixture
def texts(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """What asyncpg prepares."""
    seen, real = set[str](), asyncpg_driver._Real._get_statement

    async def get(self: Any, query: str, *args: Any, **options: Any) -> Any:
        seen.add(query)
        return await real(self, query, *args, **options)

    monkeypatch.setattr(asyncpg_driver._Real, "_get_statement", get)
    return seen


VALUES: dict[str, list[list[Any]]] = {
    "id": [[1, 40_000], [1, MANY], [1, 2**70], [1, 2**63], [-1, 1], [1, 1], [1, None], ["1", 3], [None, None], []],
    "owner": [[1, 200], [1, 70_000], [1, MANY], [1, 2**70], [1, None], ["1", "200"]],
    "small": [[1, 2], [1, 40_000], [Size.SMALL, Size.LARGE], [1, 300]],
    "number": [[1, 3], [1, 40_000], [Size.SMALL, Size.LARGE], [1, MANY], [1.0, 3.7], [True, 3], ["1", "3"], ["a", 1]],
    "large": [[1, 2], [1, MANY], [1, 2**63], [1, 2**70]],
    "halved": [[10, 20], [11, 3]],
    "price": [[Decimal("1.5"), Decimal(-3)], [1.5, "-3.00"], [Decimal("NaN"), Decimal("1.504")], [1, 2]],
    "ratio": [[1.5, 2], [float("inf"), float("nan")], [1e300, -0.0]],
    "flag": [[True, False], [True, None], [1, 0], ["t", "f"]],
    "day": [[DAY, DAY], [DAY, datetime.date(1, 1, 1)], ["2026-12-26", DAY], [WHEN, DAY], ["x", DAY]],
    "hour": [[datetime.time(9), datetime.time(10, 1, 2, 3)], ["09:00", datetime.time(1)]],
    "when": [[WHEN, WHEN.replace(hour=1)], [WHEN.astimezone(PARIS), WHEN], ["2026-12-26 23:30:01.123456+00:00", WHEN]],
    "when__date": [[DAY, datetime.date(1, 1, 1)]],
    "when__year": [[2026, 2027]],
    "lasts": [[datetime.timedelta(1), datetime.timedelta(-1, 5)]],
    "key": [[uuid.UUID(int=1), uuid.UUID(int=2)], [str(uuid.UUID(int=1)), uuid.UUID(int=3)], ["x", uuid.UUID(int=1)]],
    "data": [[b'\x00\\"', b""], [memoryview(b""), b"a"]],
    "code": [["red", "é{} %s"], [Colour.RED, Colour.BLUE], [Colour.RED, 'b"l\\ue'], [1, "red"], ["a\x00", "red"]],
    "text": [["a,b", ""], ["NULL", "null"], ["", "x" * 10_000], [" a,b", "a,b "]],
    "folded": [["ANN", "BOB"], ["ann", Colour.RED]],
    "padded": [["x", "NULL    "], ["x  ", "y"]],
    "address": [["10.0.0.1", "::1"], ["10.0.0.1", "10.0.0.2"]],
    "json": [[{"a": 1}, [1]], ["x", 1]],
    "json__a": [[1, 2], [1, "1"]],
    "numbers": [[[1, 2], []], [[1], [2, 1]]],
    "numbers__0": [[1, 2]],
    "span": [[(1, 5), (2, 3)]],
}


def _ids(method: Any, asked: dict[str, Any]) -> list[Any]:
    return [*method(**asked).values_list("id")]


@pytest.mark.parametrize("name", VALUES)
async def test_the_same_rows(name: str) -> None:
    found = 0
    for values in VALUES[name]:
        for given in (values, tuple(values)):
            for _ in range(2):
                asked = {f"{name}__in": given}
                found += str(await same(partial(_ids, THINGS.filter, asked))).count("(")
                await same(partial(_ids, THINGS.exclude, asked))
    assert found


@pytest.mark.parametrize("zone", ["Europe/Paris", "America/New_York"])
async def test_dates_in_another_time_zone(zone: str) -> None:
    from django.utils import timezone

    def ask() -> Any:
        with timezone.override(zone):
            return [
                [*THINGS.filter(when__in=[WHEN, WHEN.replace(hour=1)]).values_list("when")],
                [*THINGS.filter(when__date__in=[DAY, DAY + datetime.timedelta(1)]).values_list("when__date")],
            ]

    assert "2026" in await same(ask)


def _delete() -> Any:
    with_owner = Owner.objects.filter(id__in=[1, 200, 9]).delete()
    left = [*Thing.objects.values_list("id")]
    return with_owner, left


def _update() -> Any:
    changed = THINGS.filter(id__in=[1, 40_000, MANY]).update(number=F("number") + 1)
    things: list[Any] = [*THINGS]
    for thing in things:
        thing.owner_id, thing.small = 200, None if thing.id == 1 else 7
    Thing.objects.bulk_update(things, ["owner", "small", "code"])
    return changed, [*THINGS.values_list("number", "owner", "small", "code")]


def _logged() -> Any:
    connection.force_debug_cursor = True
    connection.queries_log.clear()
    try:
        [*THINGS.filter(id__in=[1, 40_000], code__in=["it's", "red"])]
        return connection.queries[-1]["sql"]
    finally:
        connection.force_debug_cursor = False


def _pairs(**filters: Any) -> Any:
    return Pair.objects.filter(**filters).order_by("left", "right").values_list("pk")


def _unhashable() -> Any:
    return THINGS.filter(json__in=[{"a": 1}, {"b": []}]).values_list("id")


ASKED: dict[str, Ask] = {
    "expressions": lambda: THINGS.filter(number__in=[F("small"), 3, Value(40_000)]).values_list("id"),
    "values": lambda: THINGS.filter(number__in=[Value(1), Value(3)]).values_list("id"),
    "a subquery": lambda: THINGS.filter(owner__in=Owner.objects.filter(id__in=[1, 200])).values_list("id"),
    "a sliced subquery": lambda: THINGS.filter(owner__in=Owner.objects.filter(id__in=[1, 200])[:1]).values_list("id"),
    "exists": lambda: THINGS.filter(Exists(Owner.objects.filter(id=OuterRef("owner"), id__in=[1, 9]))).count(),
    "objects": lambda: THINGS.filter(owner__in=[*Owner.objects.order_by("id")]).values_list("id"),
    "a set": lambda: THINGS.filter(id__in={1, 3}).values_list("id"),
    "a generator": lambda: THINGS.filter(id__in=(one for one in (1, 3))).values_list("id"),
    "a join": lambda: THINGS.filter(owner__name__in=["o1", "o200"], number__in=[1, 40_000]).values_list("id"),
    "or, not": lambda: THINGS.filter(Q(id__in=[1, 3]) | ~Q(number__in=[1, 3]) & Q(small__in=[2, 9])).values_list("id"),
    "both": lambda: THINGS.filter(id__in=[1, 3]).exclude(code__in=["red", "x"]).values_list("id"),
    "a condition": lambda: THINGS.annotate(is_in=Case(When(id__in=[1, 3], then=1), default=2)).values_list("is_in"),
    "a selected condition": lambda: THINGS.annotate(is_in=Q(id__in=[1, 3])).values_list("is_in"),
    "the order": lambda: THINGS.order_by(Case(When(id__in=[3, MANY], then=1), default=2), "id").values_list("id"),
    "a function": lambda: THINGS.annotate(low=Lower("folded")).filter(low__in=["ann", "bob"]).values_list("id"),
    "an operation": lambda: THINGS.annotate(sum=F("number") + F("small")).filter(sum__in=[2, 40_002]).values_list("id"),
    "a count": lambda: Owner.objects.annotate(n=Count("thing")).filter(n__in=[1, 2]).order_by("id").values_list("n"),
    "a filtered count": lambda: Owner.objects.aggregate(n=Count("thing", filter=Q(thing__id__in=[1, 3, 3]))),
    "a group by the same list": lambda: (
        THINGS.annotate(is_in=Q(small__in=[1, 2])).values("is_in").annotate(n=Count("id")).order_by("is_in")
    ),
    "a union": lambda: Thing.objects.filter(id__in=[1, 2]).union(Thing.objects.filter(id__in=[3, 4])).count(),
    "a lookup of a project": lambda: THINGS.filter(number__even_in=[1, 3, 40_000]).values_list("id"),
    "a lookup with another text": lambda: THINGS.filter(number__not_in=[1, 3]).values_list("id"),
    "a combination": lambda: (THINGS.filter(id__in=[1, 2]) | THINGS.filter(id__in=[3, 4])).values_list("id"),
    "pairs": lambda: _pairs(pk__in=[(1, "a"), (2, "b"), (3, "c")]),
    "half a pair": lambda: _pairs(left__in=[2, 3], right__in=["a", "b"]),
    "in_bulk": lambda: sorted(Thing.objects.in_bulk([1, 3, MANY])),
    "in_bulk of texts": lambda: sorted(Group.objects.in_bulk(["a", "b"], field_name="name")),
    "first": lambda: [THINGS.filter(id__in=[n, 3, 40_000]).first() for n in (1, 2, 1)],
    "get": lambda: [Thing.objects.get(id__in=[n, 5]) for n in (1, 3, 1)],
    "get none": lambda: Thing.objects.filter(id=2**40).first(),
    "a large key": lambda: [*Owner.objects.filter(id=MANY)] + [*THINGS.filter(owner=MANY)],
    "exists()": lambda: THINGS.filter(id__in=[9, 3]).exists(),
    "pages": lambda: [[*THINGS.filter(id__in=[1, 3, MANY])[at : at + 1].values_list("id")] for at in range(9)],
    "iterator": lambda: [thing.id for thing in THINGS.filter(id__in=[1, 3], code__in=["red", "x"]).iterator()],
    "delete": _delete,
    "update": _update,
    "logged": _logged,
    "dictionaries": _unhashable,
    "the text": lambda: str(THINGS.filter(id__in=[1, 3], code__in=["a", "b"]).query),
    "the text and its values": lambda: THINGS.filter(id__in=[1, 3], owner=1).query.sql_with_params(),
    "extra": lambda: THINGS.filter(id__in=[1, 3]).extra(where=["code IN (%s, %s)"], params=["red", "x"]).count(),
    "a raw query": lambda: [
        one.id for one in Thing.objects.raw("select id from auth_thing where id = any(%s) order by id", [[1, 3]])
    ],
}


@pytest.mark.parametrize("name", ASKED)
async def test_the_same_answers(name: str) -> None:
    def ask() -> Any:
        from django.db import transaction

        found = told_inside(ASKED[name])
        transaction.set_rollback(True)
        return found

    def told_inside(ask: Ask) -> Any:
        found = ask()
        return [*found] if isinstance(found, models.QuerySet) else found

    from django.db.transaction import atomic as sync_atomic

    for _ in range(2):
        assert "Error" not in str(await same(sync_atomic(ask)))


async def test_prefetched() -> None:
    def ask() -> Any:
        owners: Any = Owner.objects.order_by("id").prefetch_related("thing_set")
        user = User.objects.create(username="ann")
        user.user_permissions.set(Permission.objects.order_by("id")[:3])
        users = User.objects.prefetch_related("user_permissions", "groups")
        found = [[thing.id for thing in owner.thing_set.all()] for owner in owners]
        found += [[one.codename for one in user.user_permissions.order_by("id")] for user in users]
        user.delete()
        return found

    assert "add_" in await same(ask)


async def test_explain() -> None:
    def ask() -> str:
        return THINGS.filter(id__in=[1, 3], code__in=["red", "x"]).explain()

    assert "ANY" in await run_sync(ask)


async def test_more_values_than_postgresql_has_parameters() -> None:
    def ask() -> int:
        return THINGS.filter(id__in=range(100_000)).count()

    assert await run_sync(ask) == 3


async def test_behind_a_pooler(monkeypatch: pytest.MonkeyPatch) -> None:
    def ask() -> Any:
        from unchained.asyncdb.postgresql.base import DatabaseWrapper

        given = {**connection.settings_dict, "OPTIONS": {"driver": "asyncpg"}, "DISABLE_SERVER_SIDE_CURSORS": True}
        used: Any = DatabaseWrapper(given, "default")
        try:
            queries = [THINGS.filter(id__in=[1, *range(3, 3 + size)]) for size in range(1, 9)]
            return [query.query.get_compiler(connection=used).execute_sql("single")[0] for query in queries]
        finally:
            used.close()

    assert await run_sync(ask) == [1] * 8


# One text

#: what is not read as it was written
CHANGED = {"data", "halved", "padded"}


async def asked(texts: set[str], *queries: Any) -> int:
    """How many texts, with one connection."""
    texts.clear()

    def ask() -> None:
        for query in queries:
            query()

    async with atomic():
        await run_sync(ask)
    return len(texts)


async def test_one_text_for_any_list(texts: set[str]) -> None:
    lists = [[1, 2], [1, 2, 3], [40_000, 2], [1, MANY], [*range(50)]]
    assert await asked(texts, *[lambda given=given: [*Thing.objects.filter(id__in=given)] for given in lists]) == 1
    assert (
        await asked(texts, *[lambda given=given: [*Thing.objects.filter(owner__in=given)] for given in lists[:3]]) == 1
    )
    words = [["a", "b"], ["a", "b", "c"], [Colour.RED, "c"]]
    assert await asked(texts, *[lambda given=given: [*Thing.objects.filter(code__in=given)] for given in words]) == 1
    firsts = [lambda given=given: Thing.objects.filter(id__in=given).order_by("id").first() for given in lists]
    assert await asked(texts, *firsts) == 1


async def test_a_list_too_large_for_its_column(texts: set[str]) -> None:
    """The type is that of the column, or a larger one: PostgreSQL refuses a number that a type does not have."""
    lists = [[1, 200], [1, MANY], [1, 70_000], [2, MANY]]
    assert await asked(texts, *[lambda given=given: [*Owner.objects.filter(id__in=given)] for given in lists]) == 2


async def test_one_text_for_any_key(texts: set[str]) -> None:
    ids = [1, 40_000, MANY]
    assert await asked(texts, *[lambda id=id: [*Thing.objects.filter(id=id)] for id in ids]) == 1
    assert await asked(texts, *[lambda id=id: [*Thing.objects.filter(owner=id)] for id in [1, 200, 70_000]]) == 1


async def test_one_text_with_and_without_nulls(texts: set[str]) -> None:
    whole = [{**ROWS[at], "owner_id": owner, "numbers": None, "span": None} for at, owner in ((0, 1), (1, 70_000))]
    parts = [{name: value for at, (name, value) in enumerate(whole[0].items()) if at % 7 != out} for out in range(7)]
    given = [{}, *parts, *whole, {"number": 3, "code": "x"}, *parts]
    made = [lambda at=at, row=row: Thing.objects.create(id=100 + at, **row) for at, row in enumerate(given)]
    # one with the types, and three that ask for them until each column has had a value
    assert await asked(texts, *made) == 4
    found = [thing async for thing in Thing.objects.filter(id__gte=100, id__lt=MANY).order_by("id")]
    assert len(found) == len(given) + 1
    for row, thing in zip(given, found, strict=False):
        assert {name: getattr(thing, name) for name in row if name not in CHANGED} == {
            name: value for name, value in row.items() if name not in CHANGED
        }


# What PostgreSQL plans


async def test_a_list_is_planned_for_its_values_when_it_matters() -> None:
    """PostgreSQL keeps a plan for any values after five runs, where it counts ten in a list."""

    def ask() -> Any:
        for size in range(2, 32):
            [*THINGS.filter(number__in=[*range(size)])[:20]]
            [*Thing.objects.filter(number__in=[*range(8 + size)])]  # without an index
            [*Thing.objects.filter(id__in=[*range(1000 + size)])]
        with connection.cursor() as cursor:
            cursor.execute(
                "select count(*), sum(generic_plans) from pg_prepared_statements where statement like 'SELECT % = ANY%'"
            )
            return cursor.fetchall()

    async with atomic():
        assert await run_sync(ask) == [(3, 0)]


async def test_what_is_remembered_is_bounded() -> None:
    def ask() -> Any:
        for number in range(300):
            [*Thing.objects.filter(id__in=[1, 2]).annotate(**{f"n{number}": F("id")}).values_list(f"n{number}")]
            [*Thing.objects.filter(id__in=[1, 2]).annotate(**{f"n{number}": F("id")})[: number + 1]]
        used: Any = connection
        real = used.connection
        return [len(known) for known in (real._typed, real._known, real._described, real._runs)]

    async with atomic():
        assert max(await run_sync(ask)) == 100
