"""The text of an `INSERT`, written once: the same rows, and what a field does on saving is done once."""

from collections.abc import Iterator
from typing import Any

import pytest
from django.contrib.auth.models import Group, User
from django.db import connection, models
from django.db.backends.postgresql.base import DatabaseWrapper as PostgreSQL
from django.db.models import Value
from django.db.models.fields.files import FileField
from django.db.models.functions import Lower, Now
from django.db.models.sql.subqueries import InsertQuery
from django.test.utils import CaptureQueriesContext, isolate_apps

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
    return [(sql, tuple(params), [*map(type, params)]) for sql, params in made], compiler.returning_params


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


def test_several_rows_for_postgresql(inserted: Any) -> None:
    """They have a list for each column: the text is the same for two rows and for a thousand. Nothing is sent."""
    on: Any = PostgreSQL({**connection.settings_dict, "ENGINE": "django.db.backends.postgresql"}, "default")
    options = {
        "on": on,
        "returning": Tag._meta.local_concrete_fields[:1],
        "fields": Tag._meta.local_concrete_fields[1:],
    }
    for names in ("ab", "cde", "f", "gh", ["i", Lower(Value("J"))], "kl"):
        same(*[Tag(name=name) for name in names], **options)
    assert [(key[4], bool(kept)) for key, kept in inserted.items()] == [(True, True), (False, True)]
