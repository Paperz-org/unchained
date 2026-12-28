"""What a filter means, worked out once: the same query as Django's for each value and each shape."""

import datetime
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from django.contrib.auth.models import Permission, User
from django.db.models import F, Field, Q
from django.db.models.lookups import Exact
from django.db.models.sql.where import WhereNode
from django.test.utils import register_lookup

from tests.shelf.models import Author, Book, Tag
from unchained._keeping import UpToSize
from unchained._patches.django import queries as queries_patch

ONE, TWO = Book(id=uuid.UUID(int=1)), Book(id=uuid.UUID(int=2))
DAY = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)


@pytest.fixture(autouse=True)
def described(monkeypatch: pytest.MonkeyPatch) -> Iterator[UpToSize]:
    found = UpToSize(1_000_000)
    monkeypatch.setattr(queries_patch, "_prepared", found)
    yield found


def tree(node: Any) -> Any:
    if type(node) is WhereNode:
        return node.connector, node.negated, [tree(child) for child in node.children]
    if not hasattr(node, "lhs") or hasattr(node.rhs, "resolve_expression"):
        return type(node), type(getattr(node, "rhs", None))
    return type(node), node.lhs, type(node.rhs), node.rhs, sorted(vars(node))


def result(queryset: Any, how: Any, asked: Any, reuse_all: bool) -> Any:
    """All that the query holds."""
    query = queryset.query.chain()
    try:
        how(query, asked, reuse_all)
    except Exception as error:  # noqa: BLE001 - the same error is expected
        return type(error), str(error)
    return {**vars(query), "where": tree(query.where), "tables in order": [*query.alias_map]}


def same(queryset: Any, asked: Any, reuse_all: bool = False) -> None:
    ours, django = (
        result(queryset, how, asked, reuse_all) for how in (queries_patch._add_q, queries_patch._django_filter)
    )
    assert ours == django


KEPT: list[tuple[Any, list[dict[str, Any]]]] = [
    (User, [{"id": 1}, {"id": 2}]),
    (User, [{"id": "1"}, {"id": "x"}, {"id": "3"}]),
    (User, [{"pk": 1}, {"pk": 2}]),
    (User, [{"username": "a"}, {"username": "%s'"}]),
    (User, [{"id__in": [1, 2]}, {"id__in": [3]}]),
    (User, [{"id__in": {1, 2}}, {"id__in": {3}}]),
    (User, [{"id__range": (1, 2)}, {"id__range": (3, 4)}]),
    (User, [{"date_joined__gte": DAY, "is_active": True}, {"date_joined__gte": DAY, "is_active": True}]),
    (User, [{"id__gt": 1.5}, {"id__gt": 2.5}]),
    (User, [{"groups__name": "a"}, {"groups__name": "b"}]),
    (User, [{"groups__name": "a", "groups__id": 1}, {"groups__name": "b", "groups__id": 2}]),
    (User, [{"last_login__isnull": True}] * 2),
    (User, [{"groups__isnull": True}] * 2),
    (Book, [{"id": uuid.UUID(int=1)}, {"id": uuid.UUID(int=2)}]),
    (Book, [{"id": str(uuid.UUID(int=1))}, {"id": "bad"}]),
    (Book, [{"author": 1}, {"author": 2}]),
    (Book, [{"author": Author(id=1)}, {"author": Author(id=2)}, {"author": Author()}]),
    (Book, [{"author__name__icontains": "a", "tags__name": "b"}, {"author__name__icontains": "c", "tags__name": "d"}]),
    (Tag, [{"book__in": [ONE]}, {"book__in": [TWO, ONE]}, {"book__in": [TWO]}]),
    (Tag, [{"book__in": {ONE}}, {"book__in": {TWO, ONE}}]),
    (Permission, [{"content_type__app_label": "a"}, {"content_type__app_label": "b"}]),
]


@pytest.mark.parametrize("reuse_all", [False, True])
@pytest.mark.parametrize(("model", "asked"), KEPT, ids=lambda one: str(one)[:60])
def test_kept(described: Any, model: Any, asked: Any, reuse_all: bool) -> None:
    for _ in range(2):
        for values in asked:
            same(model.objects.all(), Q(**values), reuse_all)
    assert [bool(one) for one in described.values()] == [True]


MORE = [
    lambda n: ~Q(id=n),
    lambda n: Q(id=n) | Q(username=str(n)),
    lambda n: Q(~Q(id=n), Q(username="a") | Q(email="b", groups__name="c"), is_active=True),
    lambda n: Q(id=n) ^ Q(username="a"),
]


@pytest.mark.parametrize("asked", MORE, ids=range(len(MORE)))
def test_other_conditions(described: Any, asked: Any) -> None:
    for number in range(3):
        same(User.objects.all(), asked(number))
    assert [bool(one) for one in described.values()] == [True]


OTHERS = [
    ({"groups__isnull": True}, {"groups__isnull": False}),
    ({"id": 1}, {"id": "1"}),
    ({"id": 1}, {"id__gt": 1}),
    ({"id__in": [1]}, {"id__in": (1,)}),
    ({"id": 1, "username": "a"}, {"username": "a", "id": 1}),
    ({"groups__name": "a"}, {"groups__name": "a", "id": 1}),
]


@pytest.mark.parametrize(("one", "other"), OTHERS, ids=str)
def test_what_looks_alike(described: Any, one: Any, other: Any) -> None:
    for values in (one, other) * 2:
        same(User.objects.all(), Q(**values))
    assert all(described.values())


LEFT = [
    Q(id=None),
    Q(username=""),
    Q(id=F("id")),
    Q(id__in=[]),
    Q(id__in=[1, None]),
    Q(id__in=[F("id")]),
    Q(id__in=User.objects.all()),
    Q(date_joined__year=2026),
    Q(username__regex="a"),
    Q(id=1, pk=1),
    Q(id=1, pk=2),
    Q(nothing=1),
    Q(id__nothing=1),
    Q(groups=ONE),
    Q(id=1) | Q(id=2),
    Q(Q(id=1), Q(id=2)),
    ~Q(last_login=DAY),
    Q(Exact(F("id"), 1)),
    Q(),
]


@pytest.mark.parametrize("asked", LEFT, ids=range(len(LEFT)))
def test_left_to_django(described: Any, asked: Any) -> None:
    for _ in range(3):
        same(User.objects.all(), asked)
    assert not any(described.values())


def test_one_after_another(described: Any) -> None:
    """Django drops the condition that is there already."""
    for one in range(3):
        for two in range(3):
            found = User.objects.filter(id=one)
            same(found, Q(id=two))
            same(found.filter(id=two), Q(id=1))
            same(User.objects.filter(Q(id=one) | Q(username="a")), Q(id=two) | Q(username="a"))
    assert all(described.values())


@pytest.mark.parametrize(
    "queryset",
    [
        User.objects.filter(id=1),
        User.objects.exclude(id=1),
        User.objects.annotate(one=F("id")),
        User.objects.order_by("groups__name"),
        User.objects.values("groups__name"),
        User.objects.select_related(),
        User.objects.all()[:0],
    ],
    ids=range(7),
)
def test_on_a_query_that_has_something(queryset: Any) -> None:
    for number in range(3):
        same(queryset, Q(id=number, groups__name="a"))


def test_what_comes_after_changes_nothing_kept(described: Any) -> None:
    def text(add_q: Any) -> str:
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(queries_patch._query, "add_q", add_q)
            found = Book.objects.filter(tags__name="a").filter(tags__name="b").exclude(author__name="c")
            return str(found.order_by("author__name").query)

    texts = {
        text(add_q)
        for add_q in (queries_patch._add_q, queries_patch._add_q, queries_patch._add_q, queries_patch._django_filter)
    }
    assert len(texts) == 1


def test_a_list_that_changes_later() -> None:
    for _ in range(2):
        numbers = [1, 2]
        found = User.objects.filter(id__in=numbers)
        numbers.append(3)
        assert "IN (1, 2)" in str(found.query)


def test_a_new_comparison_is_seen(described: Any) -> None:
    class Special(Exact):
        pass

    same(User.objects.all(), Q(username="a"))
    assert described
    try:
        with register_lookup(Field, Special):
            assert not described
            same(User.objects.all(), Q(username="a"))
    finally:
        Field.register_lookup(Exact)  # the end of `register_lookup` leaves none
    same(User.objects.all(), Q(username="a"))
    assert len(described) == 1


def test_what_is_not_used_leaves(described: Any) -> None:
    same(User.objects.all(), Q(first_name="1"))
    described.most = 2.5 * described.size
    for name in ("id", "username", "email"):
        same(User.objects.all(), Q(**{name: "1"}))
    assert [key[-1][-1][-1][-1][0][0] for key in described] == ["username", "email"]


@pytest.mark.django_db
def test_related_objects_are_found_with_it(monkeypatch: pytest.MonkeyPatch, described: Any) -> None:
    books = [Book.objects.create(title=str(n), author=Author.objects.create(name=str(n))) for n in range(3)]
    for number, book in enumerate(books):
        book.tags.set([Tag.objects.create(name=f"{number} {n}") for n in range(number)])

    def names() -> Any:
        found: Any = Author.objects.prefetch_related("book_set__tags").order_by("id")
        return [[[tag.name for tag in book.tags.all()] for book in one.book_set.all()] for one in found]

    expected = [[[f"{number} {n}" for n in range(number)]] for number in range(3)]
    assert names() == expected
    asked = {key[-1][-1][-1][-1][0][0] for key, kept in described.items() if kept and key[0] == "filter"}
    assert {"author__in", "book__in"} <= asked
    monkeypatch.setattr(queries_patch, "_django_filter", None)  # all is known by now
    assert names() == expected
