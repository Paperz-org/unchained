"""What is in the database, and in memory, after an insert: the same with and without what unchained changes in Django."""

import asyncio
import datetime
import os
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from django.db import DatabaseError, connection, connections, models, transaction
from django.db.models import F, Value
from django.db.models.functions import Lower, Upper
from django.db.models.signals import post_save, pre_save

from unchained._patches.django import models as models_patch
from unchained._patches.django import queries as queries_patch
from unchained.asyncdb import run_sync

pytestmark = pytest.mark.asyncio

WHEN = datetime.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=datetime.UTC)
FIXED = uuid.UUID(int=9)


class Reversed(models.CharField):
    """Stored in another way than it is read."""

    def get_prep_value(self, value: Any) -> Any:
        return value and value[::-1]

    def from_db_value(self, value: Any, *_: Any) -> Any:
        return value and value[::-1]


class Shouted(models.CharField):
    def pre_save(self, model_instance: Any, add: Any) -> Any:
        value = f"{super().pre_save(model_instance, add)}!"
        setattr(model_instance, self.attname, value)
        return value


class Shelf(models.Model):
    code = models.CharField(max_length=20, unique=True)

    class Meta:
        app_label = "inserts"


class Item(models.Model):
    text = models.CharField(max_length=200, default="a, \"b\" 'c' \\ {} null")
    blank = models.TextField(blank=True)
    maybe = models.CharField(max_length=20, null=True)
    whole = models.IntegerField(default=-5)
    big = models.BigIntegerField(default=2**62)
    real = models.FloatField(default=1.25)
    yes = models.BooleanField(default=True)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("12.50"))
    key = models.UUIDField(default=FIXED)
    day = models.DateField(null=True)
    hour = models.TimeField(default=datetime.time(3, 4))
    during = models.DurationField(default=datetime.timedelta(days=2, microseconds=5))
    at = models.DateTimeField(default=WHEN)
    data = models.JSONField(default=dict)
    nothing = models.JSONField(null=True)
    file = models.FileField(default="a.txt")
    turned = Reversed(max_length=20, default="abc")
    loud = Shouted(max_length=20, default="abc")
    shelf = models.ForeignKey(Shelf, models.CASCADE)
    by_code = models.ForeignKey(Shelf, models.CASCADE, to_field="code", related_name="+", null=True)

    class Meta:
        app_label = "inserts"


class Child(Item):
    more = models.IntegerField(default=1)

    class Meta:
        app_label = "inserts"


class Told(models.Model):
    """The database has the defaults."""

    name = models.CharField(max_length=20, db_default="A")
    number = models.IntegerField(default=1)
    low = models.GeneratedField(expression=Lower("name"), output_field=models.CharField(max_length=20), db_persist=True)

    class Meta:
        app_label = "inserts"


class Pair(models.Model):
    pk = models.CompositePrimaryKey("one", "two")
    one = models.IntegerField()
    two = models.IntegerField(default=2)
    name = models.CharField(max_length=20, default="a")

    class Meta:
        app_label = "inserts"


KINDS: list[Any] = [Shelf, Item, Child, Told, Pair]


@pytest.fixture(autouse=True)
def tables(databases: None) -> Iterator[None]:
    with connection.schema_editor() as editor:
        for kind in KINDS:
            editor.create_model(kind)
    connection.close()
    yield
    with connection.schema_editor() as editor:
        for kind in reversed(KINDS):
            editor.delete_model(kind)
    connection.close()


def shown(one: Any) -> Any:
    """Its attributes; the keys change each time, as those of the shelves do."""
    values = {
        name: value for name, value in vars(one).items() if name not in ("_state", "id", "item_ptr_id", "shelf_id")
    }
    return (
        [(name, type(value), repr(value).partition(" at 0x")[0]) for name, value in values.items()],
        one._state.adding,
        one._state.db,
    )


def stored(kind: Any) -> Any:
    names = [
        field.column for field in kind._meta.concrete_fields if field.column not in ("id", "item_ptr_id", "shelf_id")
    ]
    if kind is Child:
        names = ["more"]
    with connection.cursor() as cursor:
        quoted = ", ".join(map(connection.ops.quote_name, names))
        cursor.execute(
            f"select {quoted} from {kind._meta.db_table} order by 1, 2"
            if len(names) > 1
            else f"select {quoted} from {kind._meta.db_table}"
        )
        return cursor.fetchall()


def attempt(make: Any) -> Any:
    """What is made and stored, or the error, in a transaction that ends with nothing."""
    try:
        with transaction.atomic():
            shelf = Shelf.objects.create(code="s")
            made = make(shelf)
            rows = made if isinstance(made, list) else [made]
            found = [shown(one) for one in rows], [stored(kind) for kind in KINDS]
            again = [shown(type(one).objects.get(pk=one.pk)) for one in rows if one.pk is not None]
            transaction.set_rollback(True)
            return found, again
    except (DatabaseError, ValueError, TypeError, AttributeError) as error:
        return type(error), str(error).split("\n")[0]
    finally:
        connection.close()


def many(kind: Any, **values: Any) -> list[Any]:
    return [kind(**values, text=text, data=data) for text, data in (("x", [1]), ("", {}), ("é\n", {"a": 'b"'}))]


def told(count: int) -> list[Any]:
    return [Told(number=number) for number in range(count)]


CASES: dict[str, Any] = {
    "defaults": lambda shelf: Item.objects.create(shelf=shelf),
    "values": lambda shelf: Item.objects.create(
        shelf_id=shelf.pk, by_code=shelf, text="b", whole="7", price="1.5", day="2026-01-02", data=[1, None]
    ),
    "a date without a timezone": lambda shelf: Item.objects.create(shelf=shelf, at=WHEN.replace(tzinfo=None)),
    "null": lambda shelf: Item.objects.create(shelf=shelf, data=Value(None, models.JSONField()), nothing=None),
    "expressions": lambda shelf: Item.objects.create(shelf=shelf, text=Upper(Value("abc"))),
    "a column of the row": lambda shelf: Item.objects.create(shelf=shelf, text=F("blank")),
    "a wrong value": lambda shelf: Item.objects.create(shelf=shelf, whole="x"),
    "an unsaved relation": lambda _: Item.objects.create(shelf=Shelf(code="new")),
    "no relation": lambda _: Item.objects.create(),
    "a child": lambda shelf: Child.objects.create(shelf=shelf, more=3),
    "many": lambda shelf: Item.objects.bulk_create(many(Item, shelf=shelf, by_code=shelf)),
    "many by parts": lambda shelf: Item.objects.bulk_create(many(Item, shelf=shelf), batch_size=2),
    "many with keys": lambda shelf: Item.objects.bulk_create(
        [Item(shelf=shelf, pk=70), Item(shelf=shelf, pk=71), Item(shelf=shelf), Item(shelf=shelf)]
    ),
    "many with expressions": lambda shelf: (
        Item.objects.bulk_create(
            [Item(shelf=shelf), Item(shelf=shelf, text=Lower(Value("ABC")))], ignore_conflicts=False
        )
        and []
    ),
    "many children": lambda shelf: Child.objects.bulk_create([Child(shelf=shelf)]),
    "ignored": lambda _: Shelf.objects.bulk_create([Shelf(code=code) for code in "ast"], ignore_conflicts=True) and [],
    "updated": lambda _: (
        Pair.objects.bulk_create([Pair(one=1), Pair(one=1, two=3)])
        and Pair.objects.bulk_create(
            [Pair(one=1, name="b"), Pair(one=5, name="c")],
            update_conflicts=True,
            update_fields=["name"],
            unique_fields=["one", "two"] if os.environ["DATABASE"] != "mysql" else None,
        )
    ),
    "a default of the database": lambda _: [Told.objects.create(), Told.objects.create(name="B")],
    "many of them": lambda _: Told.objects.bulk_create(told(3)),
    "some of them": lambda _: Told.objects.bulk_create([*told(2), Told(name="B")]),
    "a pair": lambda _: [Pair.objects.create(one=1), Pair.objects.create(one=1, two=3)],
    "a pair again": lambda _: [Pair.objects.create(one=1), Pair.objects.create(one=1)],
}


#: Those that fail, for the same reason with both.
ERRORS = {"a column of the row", "a wrong value", "an unsaved relation", "no relation", "many children", "a pair again"}


def both(make: Any) -> tuple[Any, Any]:
    """Three times, since the first one prepares. The code of Django comes back for the last."""
    ours = [attempt(make) for _ in range(3)]
    assert ours[0] == ours[1] == ours[2]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(models.Model, "__init__", models_patch._init)
        patch.setattr(queries_patch._inserter, "as_sql", queries_patch._django_insert)
        return ours[0], attempt(make)


@pytest.mark.filterwarnings("ignore:DateTimeField")
@pytest.mark.parametrize("name", CASES)
async def test_the_same_rows_and_objects(name: str) -> None:
    for ours, django in (await run_sync(both, CASES[name]), await asyncio.to_thread(both, CASES[name])):
        assert ours == django
        assert isinstance(ours[0], type) == (name in ERRORS)


async def test_signals_see_the_same() -> None:
    seen: list[Any] = []

    def see(instance: Any, created: Any = None, **_: Any) -> None:
        seen.append((shown(instance), created, instance.pk is None))
        if created is None:
            instance.text = "changed"

    for signal in (pre_save, post_save):
        signal.connect(see, sender=Item)
    try:
        ours, django = await run_sync(both, CASES["defaults"])
    finally:
        for signal in (pre_save, post_save):
            signal.disconnect(see, sender=Item)
    assert ours == django and "changed" in repr(ours)
    assert seen[:2] * 4 == seen


async def test_another_database() -> None:
    def make() -> Any:
        with connections["other"].schema_editor() as editor:
            editor.create_model(Shelf)
        try:
            made = [Shelf.objects.using(name).create(code=name) for name in ("default", "other")]
            Shelf.objects.using("other").bulk_create([Shelf(code="b"), Shelf(code="c")])
            return [one._state.db for one in made], sorted(Shelf.objects.using("other").values_list("code", flat=True))
        finally:
            with connections["other"].schema_editor() as editor:
                editor.delete_model(Shelf)
            Shelf.objects.all().delete()
            connections["other"].close()
            connection.close()

    assert await run_sync(make) == (["default", "other"], ["b", "c", "other"])
