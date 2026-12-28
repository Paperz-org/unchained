"""The text of a query, written once: the same as Django's for each value and each shape."""

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from django.contrib.auth.models import Group, Permission, User
from django.db import connection, models
from django.db.models import Count, F, FilteredRelation, Q, Value
from django.db.models.functions import Lower
from django.test.utils import isolate_apps

from tests.shelf.models import Author, Book, Tag
from unchained._keeping import UpToSize
from unchained._patches.django import queries as queries_patch

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def nothing_written(monkeypatch: pytest.MonkeyPatch) -> Iterator[UpToSize]:
    written = UpToSize(1_000_000)
    monkeypatch.setattr(queries_patch, "_prepared", written)
    yield written


def texts(prepared: dict[Any, Any]) -> list[Any]:
    return [kept for key, kept in prepared.items() if key[0] == "text"]


def left(query: Any) -> Any:
    """What the query holds after it was written: Django adds the tables it met."""
    held = {
        name: value for name, value in vars(query).items() if name not in ("where", "alias_map", "combined_queries")
    }
    return held, [(alias, type(table), table.table_name) for alias, table in query.alias_map.items()]


def text(asked: Any, how: Any = None) -> Any:
    query = asked.all()  # `asked` stays as it is
    compiler = query.query.get_compiler("default")
    try:
        sql, params = (how or queries_patch._write)(compiler)
    except Exception as error:  # noqa: BLE001 - the same error is expected
        return type(error), str(error)
    made = [(repr(column), written, alias) for column, written, alias in compiler.select]
    held = left(query.query)
    return sql, params, [type(one) for one in params], made, compiler.col_count, compiler.has_extra_select, held


BOOK = Book(id=uuid.UUID(int=1))
#: a query, for values that share a text
KEPT: dict[str, tuple[Callable[[Any], Any], list[Any]]] = {
    "equal": (lambda value: User.objects.filter(id=value), [1, 2, "3"]),
    "text": (lambda value: User.objects.filter(username=value), ["a", "%s", "'; drop"]),
    "pattern": (lambda value: User.objects.filter(username__icontains=value), ["a", "50%", "_\\"]),
    "in": (lambda value: User.objects.filter(id__in=value), [[1, 2], [3, 4], (5, 6), {7, 8}, [9, 10, None]]),
    "range": (lambda value: User.objects.filter(id__range=value), [(1, 2), (3, 4)]),
    "or, not": (lambda value: User.objects.filter(Q(id=value) | ~Q(username="a", email=value)), [1, 2]),
    "relation": (lambda value: Book.objects.filter(author=value), [1, Author(id=2)]),
    "through a relation": (lambda value: Book.objects.filter(author__name=value, tags__name="a"), ["a", "b"]),
    "reverse": (lambda value: Tag.objects.filter(book=value).order_by("-name"), [BOOK, uuid.UUID(int=2)]),
    "twice the same table": (
        lambda value: Book.objects.filter(tags__name=value).filter(tags__name="b"),
        ["a", "b"],
    ),
    "related": (lambda value: Book.objects.select_related("author").filter(title=value)[:20], ["a", "b"]),
    "columns": (lambda value: Book.objects.filter(title=value).values_list("title", "author__name"), ["a", "b"]),
    "some columns": (lambda value: Book.objects.filter(title=value).only("title"), ["a", "b"]),
    "distinct": (lambda value: Book.objects.filter(tags__name=value).distinct(), ["a", "b"]),
    "order of the model": (lambda value: Permission.objects.filter(codename=value), ["a", "b"]),
    "null": (lambda value: User.objects.filter(last_login=None, id=value), [1, 2]),
    "of a prefetch": (
        lambda value: Tag.objects.filter(book=value).extra(select={"one": '"shelf_book_tags"."book_id"'}),
        [BOOK, uuid.UUID(int=2)],
    ),
}


@pytest.mark.parametrize(("query", "values"), KEPT.values(), ids=KEPT)
def test_kept(nothing_written: Any, query: Callable[[Any], Any], values: list[Any]) -> None:
    for value in values:
        for _ in range(2):
            assert text(query(value)) == text(query(value), queries_patch._django_text)
    assert [bool(one) for one in texts(nothing_written)] == [True]


OTHER_TEXTS: list[tuple[Any, Any]] = [
    (User.objects.filter(is_active=True), User.objects.filter(is_active=False)),
    (User.objects.filter(id=1), User.objects.exclude(id=1)),
    (User.objects.filter(id__in=[1]), User.objects.filter(id__in=[1, 2])),
    (User.objects.filter(id=1), User.objects.filter(pk__gt=1)),
    (User.objects.filter(last_login=None), User.objects.exclude(last_login=None)),
    (User.objects.all()[1:], User.objects.all()),
    (User.objects.order_by("id"), User.objects.order_by("-id")),
    (User.objects.order_by("id"), User.objects.order_by("id").reverse()),
    (Permission.objects.all(), Permission.objects.order_by()),
    (Book.objects.all(), Book.objects.select_related("author")),
    (Book.objects.only("title"), Book.objects.defer("title")),
    (Book.objects.values("title"), Book.objects.values("author")),
    (Book.objects.values("title", "author"), Book.objects.values("author", "title")),
    (Book.objects.all(), Book.objects.distinct()),
    (Group.objects.filter(user=1), Group.objects.filter(user=1, id=1)),
    (Book.objects.filter(tags=1, tags__name="a"), Book.objects.filter(tags=1).filter(tags__name="a")),
    (User.objects.filter(Q(id=1) | Q(username="a")), User.objects.filter(Q(id=1) & Q(username="a"))),
]


@pytest.mark.parametrize(("one", "other"), OTHER_TEXTS, ids=lambda query: str(query.query)[-60:])
def test_what_looks_alike(nothing_written: Any, one: Any, other: Any) -> None:
    for query in (one, other) * 2:
        assert text(query) == text(query, queries_patch._django_text)
    assert len(texts(nothing_written)) == 2
    assert all(texts(nothing_written))


def test_pages_share_a_text(nothing_written: Any) -> None:
    for low, high in ((0, 1), (0, 20), (20, 40), (40, None), (0, 1)):
        query = User.objects.order_by("id")[low:high]
        assert text(query) == text(query, queries_patch._django_text)
    assert [bool(one) for one in texts(nothing_written)] == [True]


LEFT: list[Any] = [
    Book.objects.alias(a=FilteredRelation("tags", condition=Q(tags__name="a"))).filter(a__id=1),
    User.objects.annotate(many=Count("groups")),
    User.objects.filter(id=F("id")),
    User.objects.filter(id__in=Group.objects.all()),
    User.objects.filter(id__in=[1, F("id")]),
    User.objects.filter(username__in=[Lower(Value("A"))]),
    User.objects.filter(date_joined__year=2020),
    User.objects.filter(username__regex="a"),
    User.objects.order_by(Lower("username")),
    User.objects.order_by(F("last_login").desc(nulls_last=True)),
    User.objects.extra(where=["id = %s"], params=[1]),
    User.objects.extra(select={"a": "%s"}, select_params=[1]),
    User.objects.filter(id=1).union(User.objects.filter(id=2)),
    User.objects.exclude(groups__name="a"),
    User.objects.select_for_update(),
    User.objects.filter(id__in=[]),
    User.objects.none(),
    User.objects.filter(id=2**70),
]


@pytest.mark.parametrize("query", LEFT, ids=range(len(LEFT)))
def test_left_to_django(nothing_written: Any, query: Any) -> None:
    for _ in range(2):
        assert text(query) == text(query, queries_patch._django_text)
    assert not any(texts(nothing_written))


@isolate_apps("tests.shelf")
def test_a_column_with_its_own_text() -> None:
    """The parameters it adds are not those of a condition: Django writes it each time."""

    integer: Any = models.IntegerField

    class Plus(integer):  # type: ignore[misc]
        def select_format(self, compiler: Any, sql: str, params: Any) -> Any:
            return f"{sql} + %s", [*params, 1]

    class Counted(models.Model):
        number = Plus()

        class Meta:
            app_label = "shelf"

    for value in (1, 2, 1):
        query = Counted.objects.filter(number=value)
        assert text(query) == text(query, queries_patch._django_text)


def test_only_the_last_ones_are_kept(nothing_written: Any) -> None:
    nothing_written.most = 60_000
    for length in range(1000, 1009):
        query = User.objects.filter(id__in=[*range(length)])
        assert text(query) == text(query, queries_patch._django_text)
    assert 1 <= len(nothing_written) <= 5 and nothing_written.size <= 60_000


def test_objects(django_assert_num_queries: Any) -> None:
    ann, bob = (Author.objects.create(name=name) for name in ("Ann", "Bob"))
    tag = Tag.objects.create(name="t")
    for author in (ann, bob):
        Book.objects.create(title=author.name, author=author).tags.add(tag)
    for author in (ann, bob, ann):
        with django_assert_num_queries(2):
            [book] = Book.objects.select_related("author").prefetch_related("tags").filter(author=author)
            assert (book.title, book.author, [*book.tags.all()]) == (author.name, author, [tag])
        assert [*Book.objects.filter(author=author).values("author__name")] == [{"author__name": author.name}]
    # a query can go on from one that has been asked
    books = Book.objects.select_related("author").order_by("author__name")
    assert [*books] == [*books.filter(author__name__in=["Ann", "Bob"])]
    assert connection.queries_log is not None
