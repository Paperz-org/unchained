"""`get`, `first` and chains of filters, prepared once by their shape: the same queries and objects as Django's."""

import random
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack
from functools import partial
from typing import Any, cast

import pytest
from django.contrib.auth.models import Permission
from django.db import connection, models
from django.db.models import Count, F, Prefetch, Q, QuerySet, Value
from django.db.models.expressions import Col
from django.db.models.functions import Lower
from django.test.utils import CaptureQueriesContext, isolate_apps

from tests.shelf.models import Author, Book, Tag
from unchained._keeping import UpToSize
from unchained._patches.django import queries as patch

pytestmark = pytest.mark.django_db

OURS = [
    (patch._compiler, "as_sql", patch._django_text),
    (patch._query, "add_q", patch._django_filter),
    (patch._queryset, "get", patch._django_get),
    (patch._queryset, "first", patch._django_first),
]


@pytest.fixture(autouse=True)
def prepared(monkeypatch: pytest.MonkeyPatch) -> Iterator[UpToSize]:
    found = UpToSize(1_000_000)
    monkeypatch.setattr(patch, "_prepared", found)
    yield found


@pytest.fixture(autouse=True)
def books() -> list[Book]:
    tags = [Tag.objects.create(name=name) for name in "abc"]
    made = []
    for number in range(6):
        author = Author.objects.create(name=f"Author {number % 3}")
        book = Book(id=uuid.UUID(int=number), title=f"Book {number}", author=author, in_print=bool(number % 2))
        book.save()
        book.tags.set(tags[: number % 4])
        made.append(book)
    return made


def held(value: Any) -> Any:
    """All that an object has, and those it was read with."""
    if isinstance(value, models.Model):
        state = {name: held(one) for name, one in vars(value._state).items() if name != "fetch_mode"}
        return type(value), state, {name: held(one) for name, one in vars(value).items() if name != "_state"}
    if isinstance(value, QuerySet):
        return [held(one) for one in value]
    if isinstance(value, dict):
        return {name: held(one) for name, one in value.items()}
    return value


def outcome(ask: Callable[[], Any]) -> Any:
    with CaptureQueriesContext(connection) as queries:
        try:
            found = held(ask())
        except Exception as error:  # noqa: BLE001 - the same error is expected
            found = type(error), str(error)
    return found, [query["sql"] for query in queries]


def same(ask: Callable[[], Any]) -> Any:
    with ExitStack() as stack:
        patched = stack.enter_context(pytest.MonkeyPatch.context())
        for owner, name, django in OURS:
            patched.setattr(owner, name, django)
        expected = outcome(ask)
    assert outcome(ask) == expected
    return expected


def read(prepared: Any, method: Any) -> list[bool]:
    return [bool(kept) for key, kept in prepared.items() if key[0] is method]


def each(ask: Callable[[Any], Any], values: Iterable[Any]) -> list[Callable[[], Any]]:
    return [partial(ask, value) for value in values]


GETS: dict[str, list[Callable[[], Any]]] = {
    "by key": each(lambda n: Book.objects.get(id=uuid.UUID(int=n)), (1, 2, 9)),
    "by the text of a key": each(lambda n: Book.objects.get(pk=str(uuid.UUID(int=n))), (1, 2, 9)),
    "by an object": each(lambda n: Book.objects.get(author=Author.objects.order_by("id")[n]), (1, 2)),
    "several": each(lambda n: Book.objects.get(title__startswith=n), ("Book 1", "Book", "x")),
    "a true value": each(lambda n: Book.objects.get(in_print=True, title=n), ("Book 1", "Book 2")),
    "a condition": each(lambda n: Book.objects.get(Q(title=n) | Q(author__name="x")), ("Book 1", "Book 2")),
    "not": each(lambda n: Book.objects.get(~Q(title=n), title__contains="k 1"), ("Book 1", "Book 2")),
    "after filters": each(
        lambda n: Book.objects.filter(in_print=True).filter(author__name=f"Author {n}").get(title=f"Book {n}"),
        (1, 2, 0),
    ),
    "with its author": each(lambda n: Book.objects.select_related("author").get(title=f"Book {n}"), (1, 2, 9)),
    "with its tags": each(
        lambda n: Book.objects.select_related("author").prefetch_related("tags").get(title=f"Book {n}"), (1, 3, 9)
    ),
    "some columns": each(lambda n: Book.objects.only("title").get(title=n), ("Book 1", "Book 2")),
    "a dictionary": each(lambda n: Book.objects.values("title", "author__name").get(title=n), ("Book 1", "x")),
    "a tuple": each(lambda n: Book.objects.values_list("title", named=True).get(title=n), ("Book 1", "x")),
    "a value": each(lambda n: Book.objects.values_list("id", flat=True).get(title=n), ("Book 1", "x")),
    "of a relation": each(
        lambda n: cast("Any", Author.objects.order_by("id")[n]).book_set.get(in_print=True), (1, 3, 2)
    ),
    "of many": each(lambda n: Book.objects.get(title="Book 3").tags.get(name=n), "abx"),
    "through a table": each(lambda n: Tag.objects.get(book__title=f"Book {n}"), (1, 2, 0)),
}


@pytest.mark.parametrize("asked", GETS.values(), ids=GETS)
def test_get(prepared: Any, asked: Any) -> None:
    for _ in range(2):
        for ask in asked:
            same(ask)
    assert all(read(prepared, patch._django_get)) and read(prepared, patch._django_get)


FIRSTS: dict[str, Callable[[], Any]] = {
    "all": lambda: Book.objects.first(),
    "in an order": lambda: Book.objects.order_by("-title").first(),
    "in no order": lambda: Book.objects.order_by().first(),
    "in the order of the model": lambda: Permission.objects.first(),
    "after a filter": lambda: Book.objects.filter(title="Book 2").first(),
    "none": lambda: Book.objects.filter(title="x").first(),
    "with relations": lambda: Book.objects.select_related("author").prefetch_related("tags").order_by("-title").first(),
    "a dictionary": lambda: Book.objects.order_by("title").values("title").first(),
    "of a relation": lambda: cast("Any", Author.objects.order_by("id")[1]).book_set.first(),
}


@pytest.mark.parametrize("ask", FIRSTS.values(), ids=FIRSTS)
def test_first(prepared: Any, ask: Any) -> None:
    for _ in range(3):
        same(ask)
    assert all(read(prepared, patch._django_first)) and read(prepared, patch._django_first)


class Loud(QuerySet[Any]):
    def filter(self, *args: Any, **values: Any) -> Any:
        return super().filter(*args, **values).exclude(title="Book 1")


class Early(QuerySet[Any]):
    def _fetch_all(self) -> None:
        super()._fetch_all()
        self._result_cache = (self._result_cache or [])[:1]


def loaded() -> Any:
    books = Book.objects.order_by("title")
    len(books)
    return books.first()


LEFT: dict[str, Callable[[], Any]] = {
    "nothing asked": lambda: Book.objects.filter(title="Book 1").get(),
    "a page": lambda: Book.objects.all()[:3].get(title="Book 1"),
    "first of a page": lambda: Book.objects.order_by("title")[2:4].first(),
    "no value": lambda: Book.objects.get(title=None),
    "no choice": lambda: Book.objects.get(id__in=[]),
    "a wrong value": lambda: Book.objects.get(id="x"),
    "a wrong name": lambda: Book.objects.get(nothing=1),
    "an expression": lambda: Book.objects.get(title=F("title"), id=uuid.UUID(int=1)),
    "a function": lambda: Book.objects.get(title__iexact=Lower(Value("BOOK 1"))),
    "a count": lambda: Book.objects.annotate(many=Count("tags")).get(title="Book 1"),
    "a count first": lambda: Book.objects.annotate(many=Count("tags")).order_by("title").first(),
    "a union": lambda: Book.objects.filter(title="Book 1").union(Book.objects.none()).get(),
    "none": lambda: Book.objects.none().get(title="Book 1"),
    "none first": lambda: Book.objects.none().first(),
    "the same twice": lambda: Book.objects.filter(title="Book 1").get(title="Book 1"),
    "another way to filter": lambda: Loud(Book).get(title="Book 1"),
    "another way to read": lambda: Early(Book).get(title__startswith="Book"),
    "read already": loaded,
    "distinct on": lambda: Book.objects.filter(title="Book 1").distinct().get(id__in=[uuid.UUID(int=1)]),
}


@pytest.mark.parametrize("ask", LEFT.values(), ids=LEFT)
def test_others_are_the_same(ask: Any) -> None:
    for _ in range(3):
        same(ask)


def test_a_condition_that_is_there_already() -> None:
    for one, two in ((1, 2), (1, 1), (2, 2), (2, 1)):
        same(partial(lambda a, b: Book.objects.filter(title=f"Book {a}").get(title=f"Book {b}"), one, two))


def test_a_list_has_a_text_for_each_length() -> None:
    for numbers in ([1], [1, 2], [2], [9, 8, 7], [1, 1], [3]):
        keys = [uuid.UUID(int=number) for number in numbers]
        same(partial(lambda keys: Book.objects.get(id__in=keys), keys))


def test_a_prefetch_of_a_query() -> None:
    for name in "ab":
        asked = Prefetch("tags", Tag.objects.filter(name=name), to_attr="some")
        same(partial(lambda asked: Book.objects.prefetch_related(asked).get(title="Book 3"), asked))


def test_columns_added_as_a_prefetch_of_django_6_2_does(prepared: Any) -> None:
    through = Book.tags.through._meta
    column: Any = Col(through.db_table, through.get_field("book"))
    for number in range(1, 4):
        same(
            partial(
                lambda number: [
                    *Tag.objects.filter(book__in=[uuid.UUID(int=number)]).annotate(_of=column).order_by("name")
                ],
                number,
            )
        )
    texts = [bool(kept) for key, kept in prepared.items() if key[0] == "text"]
    assert texts == [True]


def test_no_warning_from_what_leaves_django() -> None:
    """Django 6.2 has no `extra` in its queries, only properties that warn."""
    query: Any = Book.objects.filter(title="a").query.clone()
    for name in ("extra", "extra_select_mask", "extra_order_by"):
        vars(query).pop(name, None)

    class Later(patch._query):  # type: ignore[misc]
        @property
        def extra(self) -> Any:
            raise AssertionError

        extra_select_mask = extra_order_by = extra

    query.__class__ = Later
    assert patch._whole(patch._Reader(query.get_compiler("default")), query)


@isolate_apps("tests.shelf")
def test_models_are_not_mistaken() -> None:
    """One with the name and the table of another."""

    def make(field: Any) -> Any:
        class Meta:
            app_label = "shelf"
            db_table = "shelf_tag"

        return type("Twin", (models.Model,), {"__module__": __name__, "name": field, "Meta": Meta})

    one = make(models.CharField(max_length=9))
    same(lambda: one.objects.filter(name="1").values().first())
    Twin = make(models.IntegerField())
    for _ in range(2):
        same(lambda: Twin.objects.filter(name="1").values().first())
        same(lambda: one.objects.filter(name="1").values().first())


# at random

CONDITIONS: list[Callable[[random.Random], Any]] = [
    lambda r: Q(title=f"Book {r.randrange(7)}"),
    lambda r: Q(title__icontains=r.choice(["book", "%", "_", "1", ""])),
    lambda r: Q(title__in=r.sample([f"Book {n}" for n in range(7)], r.randrange(4))),
    lambda r: Q(title__in=[r.choice([None, "Book 1"]), "Book 2"]),
    lambda r: Q(id=uuid.UUID(int=r.randrange(7))),
    lambda r: Q(id__in={uuid.UUID(int=r.randrange(7)) for _ in range(3)}),
    lambda r: Q(in_print=r.choice([True, False])),
    lambda r: Q(author__name=f"Author {r.randrange(3)}"),
    lambda r: Q(author=r.choice([None, 1, "2"])),
    lambda r: Q(author__isnull=r.choice([True, False])),
    lambda r: Q(tags__name=r.choice("abcd")),
    lambda r: Q(tags__isnull=r.choice([True, False])),
    lambda r: Q(title__range=("Book 1", f"Book {r.randrange(7)}")),
    lambda r: Q(title__gt=r.choice(["Book 2", F("author__name")])),
]


class Dice(random.Random):
    """Chooses values; its `shape` chooses the rest, alike for queries of one shape."""

    def __init__(self, shape: Any, values: Any) -> None:
        super().__init__(repr(values))
        self.shape = random.Random(repr(shape))


def condition(r: Dice, depth: int = 0) -> Any:
    if depth > 1 or r.shape.random() < 0.6:
        return r.shape.choice(CONDITIONS)(r)
    one, two = condition(r, depth + 1), condition(r, depth + 1)
    made: Callable[[], Any] = r.shape.choice([lambda: one & two, lambda: one | two, lambda: ~one, lambda: Q(one, two)])
    return made()


STEPS: list[Callable[[Any, Dice], Any]] = [
    lambda rows, r: rows.filter(condition(r)),
    lambda rows, r: rows.filter(condition(r)),
    lambda rows, r: rows.exclude(condition(r)),
    lambda rows, r: rows.order_by(*r.shape.sample(["title", "-title", "author__name", "id"], r.shape.randrange(3))),
    lambda rows, r: rows.select_related("author"),
    lambda rows, r: rows.prefetch_related("tags"),
    lambda rows, r: rows.only("title", "author__name"),
    lambda rows, r: rows.defer("extra"),
    lambda rows, r: rows.values("title", "author__name"),
    lambda rows, r: rows.distinct(),
    lambda rows, r: rows.reverse(),
    lambda rows, r: rows.annotate(more=F("title")),
    lambda rows, r: rows[r.randrange(2) : r.choice([2, 4, None])],
]
ENDS: list[Callable[[Any, Dice], Any]] = [
    lambda rows, r: rows.get(condition(r)),
    lambda rows, r: rows.get(),
    lambda rows, r: rows.first(),
    lambda rows, r: rows.last(),
    lambda rows, r: rows.count(),
    lambda rows, r: rows.exists(),
    lambda rows, r: [*rows],
    lambda rows, r: [*rows],
]


@pytest.mark.parametrize("seed", range(8))
def test_any_query(prepared: Any, seed: int) -> None:
    """Few shapes with many values, so that most are asked again."""
    shapes = random.Random(seed)
    for _ in range(12):
        steps, end = shapes.choices(STEPS, k=shapes.randrange(5)), shapes.choice(ENDS)
        state = shapes.random()
        for number in range(5):

            def ask(steps: Any = steps, end: Any = end, values: Any = (state, number)) -> Any:
                r = Dice(state, values)  # noqa: B023 - it is called at once
                rows: Any = Book.objects.all()
                for step in steps:
                    rows = step(rows, r)
                return end(rows, r)

            same(ask)
    assert any(prepared.values())
