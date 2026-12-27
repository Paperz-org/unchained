"""The text of an `INSERT`, written once: the same rows, and what a field does on saving is done once."""

import datetime
import json
import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth.models import Group, User
from django.db import connection, models
from django.db.backends.postgresql.base import DatabaseWrapper as PostgreSQL
from django.db.backends.postgresql.psycopg_any import Jsonb
from django.db.models import Value
from django.db.models.fields.files import FileField
from django.db.models.functions import Lower, Now
from django.db.models.sql.subqueries import InsertQuery
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.safestring import SafeString
from django.utils.translation import gettext_lazy

from tests.shelf.models import Author, Book, Tag
from unchained._patches.django import queries as queries_patch

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def inserted(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[Any, Any]]:
    found: dict[Any, Any] = {}
    monkeypatch.setattr(queries_patch, "_prepared", found)
    yield found


def statement(
    how: Any, *objects: Any, returning: Any = None, raw: bool = False, fields: Any = None, on: Any = None
) -> Any:
    model = type(objects[0])
    query: Any = InsertQuery(model)
    query.insert_values(fields or model._meta.local_concrete_fields, objects, raw=raw)
    compiler = query.get_compiler(connection=on or connection)
    compiler.returning_fields = returning
    try:
        made = how(compiler)
    except Exception as error:  # noqa: BLE001 - the same error is expected
        return type(error), str(error)
    return [(sql, [*map(told, params)]) for sql, params in made], compiler.returning_params


def told(value: Any) -> Any:
    """A parameter as a value that can be compared: the lists of psycopg have their own types, two JSON never are equal."""
    if isinstance(value, list):
        return [*map(told, value)]
    if isinstance(value, Jsonb):
        return Jsonb, (value.dumps or json.dumps)(value.obj)
    return type(value), repr(value)


def same(*objects: Any, **options: Any) -> None:
    assert statement(queries_patch._insert, *objects, **options) == statement(
        queries_patch._django_insert, *objects, **options
    )


def test_kept(inserted: Any) -> None:
    for name in ("a", "%s", "'; drop", "", None, 3):
        same(Tag(id=1, name=name))
        same(User(id=1, username=name, date_joined=None))
    assert [bool(one) for one in inserted.values()] == [True, True]


def test_what_is_returned_and_the_fields_have_their_own(inserted: Any) -> None:
    fields = Tag._meta.local_concrete_fields
    for _ in range(2):
        same(Tag(id=1, name="a"))
        same(Tag(id=1, name="a"), returning=fields[:1])
        same(Tag(id=1, name="a"), returning=fields)
        same(Tag(id=1, name="a"), fields=fields[1:])
        same(Group(id=1, name="a"))
    assert len(inserted) == 5 and all(inserted.values())


def test_left_to_django(inserted: Any) -> None:
    for _ in range(2):
        same(Tag(id=1, name=Lower(Value("A"))))
        same(Tag(id=1, name="a"), Tag(id=2, name="b"))
    assert not any(inserted.values())


def test_a_value_then_an_expression(inserted: Any) -> None:
    same(Tag(id=1, name="a"))
    same(Tag(id=1, name=Lower(Value("A"))))
    same(Tag(id=1, name=models.F("id")))
    same(Tag(id=1, name="b"))
    assert all(inserted.values())


def test_a_value_the_field_refuses() -> None:
    for number in (1, "x", 2, "x"):
        same(Tag(id=number, name="a"))


def test_the_rows_are_the_same() -> None:
    author = Author.objects.create(name="Ann")
    for number in range(3):
        book = Book.objects.create(title=f"{number}", author=author, extra={"n": [number, None]})
        found: Any = Book.objects.get(id=book.id)
        assert (found.title, found.author_id, found.extra) == (f"{number}", author.pk, {"n": [number, None]})
        assert found.added == book.added
    assert len({Tag.objects.create(name="same").pk for _ in range(3)}) == 3


@isolate_apps("tests.shelf")
def test_a_field_saves_its_file_once(inserted: Any) -> None:
    saved = []

    class Kept(FileField):
        def pre_save(self, model_instance: Any, add: Any) -> Any:
            saved.append(model_instance.name)
            return model_instance.name

    class Paper(models.Model):
        name = models.CharField(max_length=9)
        file = Kept()

        class Meta:
            app_label = "shelf"

    for name in ("first", "second", Lower(Value("THIRD"))):
        statement(queries_patch._insert, Paper(id=1, name=name))
    assert saved == ["first", "second", saved[2]] and any(inserted.values())


@isolate_apps("tests.shelf")
def test_a_field_with_its_own_text(inserted: Any) -> None:
    class Own(models.CharField):
        def get_placeholder(self, value: Any, compiler: Any, connection: Any) -> str:
            return "UPPER(%s)" if value == "a" else "%s"

        def get_placeholder_sql(self, value: Any, compiler: Any, connection: Any) -> Any:
            return self.get_placeholder(value, compiler, connection), (value,)

    class Marked(models.Model):
        name = Own(max_length=9)

        class Meta:
            app_label = "shelf"

    for name in ("b", "a", "b"):
        same(Marked(id=1, name=name))
    assert not any(inserted.values())


@isolate_apps("tests.shelf")
def test_a_default_of_the_database() -> None:
    class Dated(models.Model):
        name = models.CharField(max_length=9)
        at = models.DateTimeField(db_default=Now())

        class Meta:
            app_label = "shelf"

    from datetime import UTC, datetime

    for options in ({}, {"at": datetime(2026, 1, 1, tzinfo=UTC)}, {}, {"at": datetime(2026, 1, 2, tzinfo=UTC)}):
        same(Dated(id=1, name="a", **options))


def test_the_oldest_ones_leave(monkeypatch: pytest.MonkeyPatch, inserted: Any) -> None:
    monkeypatch.setattr(queries_patch, "MOST", 1)
    same(Tag(id=1, name="a"))
    same(Group(id=1, name="a"))
    assert [key[3] for key in inserted] == ["auth_group"]


def test_a_conflict_is_left_to_django(inserted: Any) -> None:
    Book.objects.bulk_create([], ignore_conflicts=True)
    Tag.objects.create(id=1, name="a")
    with CaptureQueriesContext(
        connection,
    ) as asked:
        Tag.objects.bulk_create([Tag(id=1, name="b")], ignore_conflicts=True)
    assert "IGNORE" in asked[0]["sql"] or "CONFLICT" in asked[0]["sql"]
    assert Tag.objects.get(id=1).name == "a"


@pytest.fixture
def postgresql() -> Any:
    """It writes the text of a query without a server."""
    return PostgreSQL({**connection.settings_dict, "ENGINE": "django.db.backends.postgresql"}, "default")


class Own(models.CharField):
    """Each method that a field can replace is asked."""

    def __init__(self, *args: Any, method: str = "", **options: Any) -> None:
        self.method = method
        super().__init__(*args, **options)

    def pre_save(self, model_instance: Any, add: Any) -> Any:
        value = super().pre_save(model_instance, add)
        return f"{value}-saved" if self.method == "pre_save" else value

    def get_prep_value(self, value: Any) -> Any:
        value = super().get_prep_value(value)
        return f"{value}-prepared" if self.method == "get_prep_value" else value


class Upper(models.CharField):
    def to_python(self, value: Any) -> Any:
        return value and value.upper()


class ForDatabase(models.IntegerField):
    def get_db_prep_value(self, value: Any, connection: Any, prepared: bool = False) -> Any:
        return super().get_db_prep_value(value, connection, prepared) and -value


class ForSaving(models.TextField):
    def get_db_prep_save(self, value: Any, connection: Any) -> Any:
        return Lower(Value(value)) if value == "Sometimes" else f"{value}!"


class Compact(json.JSONEncoder):
    def default(self, o: Any) -> Any:
        return f"{o}"


@pytest.fixture(scope="module")
def made() -> Iterator[Any]:
    with isolate_apps("tests.shelf"):

        class Team(models.Model):
            code = models.CharField(max_length=9, unique=True)

            class Meta:
                app_label = "shelf"

        class Single(models.Model):
            team = models.OneToOneField(Team, models.CASCADE, primary_key=True)

            class Meta:
                app_label = "shelf"

        class All(models.Model):
            text = models.CharField(max_length=9, null=True)
            slug = models.SlugField()
            long = models.TextField()
            yes = models.BooleanField(null=True)
            real = models.FloatField(null=True)
            whole = models.IntegerField(null=True)
            small = models.PositiveSmallIntegerField(null=True)
            big = models.BigIntegerField(null=True)
            key = models.UUIDField(null=True)
            day = models.DateField(null=True)
            hour = models.TimeField(null=True)
            during = models.DurationField(null=True)
            at = models.DateTimeField(null=True)
            price = models.DecimalField(max_digits=9, decimal_places=2, null=True)
            data = models.JSONField(null=True)
            encoded = models.JSONField(null=True, encoder=Compact)
            address = models.GenericIPAddressField(null=True)
            team = models.ForeignKey(Team, models.CASCADE, null=True)
            by_code = models.ForeignKey(Team, models.CASCADE, null=True, to_field="code", related_name="+")

            class Meta:
                app_label = "shelf"

        class Key(models.Model):
            """Its key is another key, which some versions of Django write in as many places as rows."""

            single = models.ForeignKey(Single, models.CASCADE, null=True)

            class Meta:
                app_label = "shelf"

        class Changed(models.Model):
            saved = Own(max_length=9, method="pre_save")
            prepared = Own(max_length=9, method="get_prep_value")
            python = Upper(max_length=9)
            database = ForDatabase(null=True)
            saving = ForSaving()

            class Meta:
                app_label = "shelf"

        yield SimpleNamespace(Team=Team, All=All, Key=Key, Changed=Changed)


DAY = datetime.date(2026, 1, 2)
NAIVE = datetime.datetime(2026, 1, 2, 3)
WHEN = NAIVE.replace(tzinfo=datetime.UTC)


class Choice(models.TextChoices):
    ONE = "one"


class Whole(int):
    pass


VALUES: dict[str, list[Any]] = {
    "text": ["a", "", None, 3, Choice.ONE, SafeString("a"), gettext_lazy("a"), "a\"\\{},'%s"],
    "slug": ["a", Choice.ONE],
    "long": ["a", 3.5],
    "yes": [True, False, None, 1, "True", "no"],
    "real": [1.5, float("nan"), float("inf"), None, 3, "2.5", "x"],
    "whole": [3, -1, 0, None, "4", 2.7, True, Whole(3), "x", [1]],
    "small": [3, None, "4"],
    "big": [2**62, None, "4"],
    "key": [uuid.UUID(int=5), None, str(uuid.UUID(int=5)), 7, "x"],
    "day": [DAY, None, NAIVE, WHEN, "2026-01-02", "x"],
    "hour": [datetime.time(3), None, "03:00", datetime.time(3, tzinfo=datetime.UTC)],
    "during": [datetime.timedelta(3), None],
    "at": [WHEN, None, "2026-01-02T03:00:00Z"],
    "price": [Decimal("1.50"), Decimal("1.555"), None, "3", 2, 2.5, "x", Decimal("NaN")],
    "data": [{"a": [1, None]}, [], None, "text", 3, Value(None, models.JSONField())],
    "encoded": [{"a": Decimal(1)}, None],
    "address": ["10.0.0.1", None, "::1"],
    "team_id": [3, None, "4", "", "x", 0],
    "by_code_id": ["a", None, "", 3],
}


@pytest.mark.parametrize("name", VALUES)
@pytest.mark.parametrize("engine", ["default", "postgresql"])
def test_each_kind_of_value(made: Any, inserted: Any, postgresql: Any, name: str, engine: str) -> None:
    """Alone, then in a list with usual values."""
    fields = made.All._meta.local_concrete_fields[1:]
    on = postgresql if engine == "postgresql" else connection
    usual = made.All(id=1, **{name: VALUES[name][0]})
    for value in (VALUES[name][0], *VALUES[name], VALUES[name][0]):
        one = made.All(id=2, **{name: value})
        same(one, on=on)
        same(one, on=on, raw=True)
        if on is postgresql:
            returning = made.All._meta.local_concrete_fields[:1]
            for rows in ([usual, one], [one, usual, one], [usual, usual]):
                same(*rows, on=on, fields=fields, returning=returning)
    assert inserted and all(inserted.values())


def test_the_key_of_a_key(made: Any, inserted: Any, postgresql: Any) -> None:
    rows = [made.Key(id=1, single_id=value) for value in (3, None, "4", 5)]
    fields = made.Key._meta.local_concrete_fields
    for on in (connection, postgresql):
        for one in rows:
            same(one, on=on)
    for many in (rows, rows[1:], rows):
        same(*many, on=postgresql, fields=fields[1:], returning=fields[:1])


def test_the_timezone_is_asked_each_time(made: Any, postgresql: Any, settings: Any) -> None:
    for use_tz in (True, False, True):
        settings.USE_TZ = use_tz
        for on in (connection, postgresql):
            for value in (WHEN, None):
                same(made.All(id=1, at=value), on=on)
            with pytest.warns(RuntimeWarning) if use_tz else nullcontext():
                same(made.All(id=1, at=NAIVE), on=on)


def test_a_field_with_code_of_its_own(made: Any, inserted: Any, postgresql: Any) -> None:
    fields = made.Changed._meta.local_concrete_fields
    rows = [
        made.Changed(id=1, saved=text, prepared=text, python=text, database=3, saving=text)
        for text in ("a", "b", "Sometimes", "c")
    ]
    for on in (connection, postgresql):
        for one in rows:
            same(one, on=on)
    for many in (rows[:2], rows, rows[2:], rows[:2]):
        same(*many, on=postgresql, fields=fields[1:], returning=fields[:1])
    assert inserted and all(inserted.values())
    ((_, params),), _ = statement(queries_patch._insert, rows[0])
    assert [value for _, value in params][1:] == ["'a-saved'", "'a-prepared'", "'A'", "-3", "'a!'"]


def test_a_field_changed_after_its_first_use(made: Any, inserted: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    with isolate_apps("tests.shelf"):

        class Dated(models.Model):
            at = models.DateTimeField(auto_now_add=True)
            name = models.CharField(max_length=9)

            class Meta:
                app_label = "shelf"

        def saved(**options: Any) -> Any:
            one = Dated(id=1, name="a", **options)
            return statement(queries_patch._insert, one)[0][0][1][1], one.at

        assert all(saved(at=None)[1] for _ in range(2))
        monkeypatch.setattr(Dated._meta.get_field("at"), "auto_now_add", False)
        assert saved(at=WHEN) == ((str, repr(str(NAIVE))), WHEN)
        Dated.add_to_class("name", Upper(max_length=9))
        same(Dated(id=1, name="a", at=WHEN))


def test_a_compiler_with_code_of_its_own(inserted: Any) -> None:
    class Loud(type(InsertQuery(Tag).get_compiler(connection=connection))):  # type: ignore[misc]
        def prepare_value(self, field: Any, value: Any) -> Any:
            return f"{super().prepare_value(field, value)}!"

    query: Any = InsertQuery(Tag)
    query.insert_values(Tag._meta.local_concrete_fields[1:], [Tag(name="a")])
    for _ in range(2):
        [(_, params)] = queries_patch._insert(Loud(query, connection, "default"))
        assert [*params] == ["a!"]
    assert not inserted


def test_several_rows_for_postgresql(inserted: Any, postgresql: Any) -> None:
    """They have a list for each column: the text is the same for two rows and for a thousand."""
    options = {
        "on": postgresql,
        "returning": Tag._meta.local_concrete_fields[:1],
        "fields": Tag._meta.local_concrete_fields[1:],
    }
    for names in ("ab", "cde", "f", "gh", ["i", Lower(Value("J"))], "kl"):
        same(*[Tag(name=name) for name in names], **options)
    assert [(key[4], bool(kept)) for key, kept in inserted.items()] == [(True, True), (False, True)]
