"""
What is kept of a query says nothing of its values, and gives what Django gives for any other ones.

Each test asks the same thing with several values, one after the other: the first is where all is kept from.
"""

import gc
import itertools
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from functools import partial
from types import ModuleType
from typing import Any

import pytest
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import connection, models
from django.db.models import Q
from django.test.utils import CaptureQueriesContext, isolate_apps, override_settings

from tests.shelf.models import Author, Book, Tag
from unchained._patches.django import queries as patch

pytestmark = pytest.mark.django_db

OURS = [
    (patch._compiler, "as_sql", patch._django_text),
    (patch._inserter, "as_sql", patch._django_insert),
    (patch._query, "add_q", patch._django_filter),
    (patch._queryset, "get", patch._django_get),
    (patch._queryset, "first", patch._django_first),
]


@pytest.fixture(autouse=True)
def nothing_kept() -> Iterator[None]:
    patch._prepared.clear()
    yield
    patch._prepared.clear()


def asked(ask: Callable[[], Any]) -> Any:
    """The error, if any, and what the database was asked: the tables of these models are not made."""
    with CaptureQueriesContext(connection) as queries:
        try:
            ask()
        except Exception as error:  # noqa: BLE001 - the same error is expected
            return type(error), str(error), [query["sql"] for query in queries]
    return [query["sql"] for query in queries]


def same(*asks: Callable[[], Any]) -> None:
    with ExitStack() as stack:
        patched = stack.enter_context(pytest.MonkeyPatch.context())
        for owner, name, django in OURS:
            patched.setattr(owner, name, django)
        expected = [*map(asked, asks)]
    assert [*map(asked, asks)] == expected


# What a value means is decided by Django, for each value


class NoneField(models.CharField):
    """Its column has NULL for what is not known, as many fields of packages do."""

    def get_prep_value(self, value: Any) -> Any:
        return None if value == "n/a" else super().get_prep_value(value)


METHODS: list[Callable[[Any, Any], Any]] = [
    lambda model, q: list(model.objects.filter(q)),
    lambda model, q: list(model.objects.exclude(q)),
    lambda model, q: list(model.objects.filter(Q(id=1) | ~q)),
    lambda model, q: model.objects.get(q),
    lambda model, q: model.objects.filter(q).first(),
    lambda model, q: model.objects.filter(id=1).get(q),
]


@pytest.mark.parametrize("ask", METHODS)
@pytest.mark.parametrize("name", ["exact", "iexact", "lt", "gte", "in", "range", "contains", "startswith"])
@isolate_apps("tests.shelf")
def test_a_value_that_becomes_none(ask: Any, name: str) -> None:
    class Marked(models.Model):
        mark = NoneField(max_length=9, null=True)

        class Meta:
            app_label = "shelf"

    values: Any = ["a", "n/a", "b"]
    if name in ("in", "range"):
        values = [["a", "b"], ["a", "n/a"], ["n/a", "n/a"], ["b", "c"]]
    for order in (values, values[::-1]):
        patch._prepared.clear()
        same(*[lambda value=value: ask(Marked, Q(**{f"mark__{name}": value})) for value in order])


@pytest.mark.parametrize("ask", METHODS)
@isolate_apps("tests.shelf")
def test_an_object_without_the_value_of_its_relation(ask: Any) -> None:
    class Land(models.Model):
        code = models.CharField(max_length=2, unique=True, null=True)

        class Meta:
            app_label = "shelf"

    class Town(models.Model):
        land = models.ForeignKey(Land, models.CASCADE, to_field="code")

        class Meta:
            app_label = "shelf"

    lands = [Land(id=1, code="fr"), Land(id=2, code=None), Land(id=3, code="es")]
    for order in (lands, lands[::-1], lands[1:]):
        patch._prepared.clear()
        same(*[lambda land=land: ask(Town, Q(land=land)) for land in order])


@pytest.mark.parametrize("values", itertools.permutations([True, False, 1, 0, "True", None], 3))
@pytest.mark.parametrize("name", ["in_print", "author__isnull", "tags__isnull"])
def test_values_that_are_equal_and_mean_something_else(values: Any, name: str) -> None:
    conditions = [Q(**{name: value}) for value in values]
    same(*[lambda ask=ask, one=one: ask(Book, one) for ask in METHODS[:4] for one in conditions])


# The arguments are those of Django


@pytest.mark.parametrize(
    "named",
    [{"_connector": "OR"}, {"_negated": True}, {"_connector": "OR", "name": "a", "id": 1}, {"self": 1}, {"other": 1}],
    ids=str,
)
def test_arguments_that_are_no_conditions(named: Any) -> None:
    same(*[lambda: Author.objects.get(**named)] * 2, *[lambda: Author.objects.filter(**named).get()] * 2)


def test_the_order_of_the_arguments() -> None:
    """The first values are the same: nothing but their place tells one from the other."""
    names = ["title", "secret", "author__name"]
    orders: Any = [*itertools.permutations(names)]
    for order in orders:
        patch._prepared.clear()
        for values in (["a", "a", "a"], ["a", "b", "c"], ["c", "b", "a"]):
            given = dict(zip(order, values, strict=True))
            (name, value), *others = given.items()
            asks: list[Callable[[], Any]] = [
                partial(Book.objects.get, **given),
                partial(lambda given: list(Book.objects.filter(**given)), given),
                partial(Book.objects.get, Q((name, value)), **dict(others)),
                partial(lambda given: list(Book.objects.exclude(**given).order_by("title")), given),
            ]
            same(*asks)


# The place of a value is known, never guessed


@isolate_apps("tests.shelf", "django.contrib.contenttypes")
def test_a_value_equal_to_one_that_django_adds() -> None:
    """The join of a generic relation has the number of a content type, which is not a value of the query."""

    class Note(models.Model):
        text = models.CharField(max_length=9)
        kind = models.ForeignKey(ContentType, models.CASCADE)
        number = models.IntegerField()
        target = GenericForeignKey("kind", "number")

        class Meta:
            app_label = "shelf"

    class Page(models.Model):
        size = models.IntegerField()
        notes = GenericRelation(Note, "number", "kind")

        class Meta:
            app_label = "shelf"

    number = ContentType.objects.get_for_model(Page).pk

    def ask(size: int) -> Any:
        noted = Page.objects.all() | Page.objects.filter(size=size)
        return lambda: list(noted.annotate(said=models.F("notes__text")).order_by("notes__text"))

    same(ask(number), ask(number + 1), ask(number))


# Nothing of a user stays


def held(root: Any) -> Iterator[Any]:
    """All that is reached from what is kept, but the classes, the modules and what belongs to them."""
    seen, left = set[int](), [root]
    while left:
        one = left.pop()
        if id(one) in seen or issubclass(type(one), (type, ModuleType)) or callable(one):
            continue
        seen.add(id(one))
        yield one
        left += gc.get_referents(one)


@pytest.mark.parametrize(
    "ask",
    [
        lambda secret: list(Author.objects.filter(name=secret)),
        lambda secret: list(Author.objects.exclude(Q(name__in=[secret, "a"]) | Q(id=1))),
        lambda secret: Author.objects.filter(name=secret).first(),
        lambda secret: Author.objects.filter(id=2).get(name__contains=secret),
        lambda secret: Author.objects.create(name=secret),
        lambda secret: list(Book.objects.filter(author=Author(id=1, name=secret))),
    ],
)
def test_no_value_is_kept(ask: Any) -> None:
    for number in (1, 2):
        secret = "".join(["to", "ken", str(number)])
        try:
            ask(secret)
        except Author.DoesNotExist:
            pass
    connection.queries_log.clear()
    assert len(patch._prepared)
    assert not [one for one in held(patch._prepared) if type(one) is str and one in ("token1", "token2")]


def test_long_lists_do_not_fill_the_memory() -> None:
    before = patch._prepared.most
    patch._prepared.most = 300_000
    try:
        for length in range(3000, 3100):
            str(Tag.objects.filter(id__in=range(length)).query)
            assert patch._prepared.size <= 300_000
        assert len(patch._prepared)
    finally:
        patch._prepared.most = before


# The database is chosen once


class EachInTurn:
    asked = 0

    def db_for_read(self, model: Any, **hints: Any) -> str:
        type(self).asked += 1
        return "default"


def test_the_router_is_asked_as_by_django() -> None:
    def times(ask: Callable[[], Any]) -> int:
        EachInTurn.asked = 0
        asked(ask)
        return EachInTurn.asked

    asks = [lambda: Tag.objects.get(id=1), lambda: Tag.objects.first(), lambda: list(Tag.objects.filter(id=1))]
    with override_settings(DATABASE_ROUTERS=[f"{__name__}.EachInTurn"]):
        for ask in asks:
            for _ in range(3):
                assert times(ask) == 1


# A class with code of its own is Django's


@pytest.mark.parametrize(
    "name", ["_chain", "_clone", "_fetch_all", "filter", "_filter_or_exclude", "get", "order_by", "__iter__", "__len__"]
)
def test_the_code_of_a_queryset_runs(name: str) -> None:
    ran = list[str]()

    def own(self: Any, *args: Any, **values: Any) -> Any:
        ran.append(name)
        return getattr(models.QuerySet, name)(self, *args, **values)

    own_class: Any = type("Own", (models.QuerySet,), {name: own})
    counts = []
    for is_django in (True, False):
        ran.clear()
        with ExitStack() as stack:
            patched = stack.enter_context(pytest.MonkeyPatch.context())
            for owner, method, django in OURS if is_django else ():
                patched.setattr(owner, method, django)
            for _ in range(3):
                own_class(Author).filter(id=1).first()
                with pytest.raises(Author.DoesNotExist):
                    own_class(Author).get(id=1)
        counts.append(len(ran))
    assert counts[0] == counts[1]


# A model that changes is another one


@isolate_apps("tests.shelf")
def test_a_table_that_gets_another_name() -> None:
    class Page(models.Model):
        size = models.IntegerField()

        class Meta:
            app_label = "shelf"

    for name in ("one", "two"):
        Page._meta.db_table = name
        found = asked(lambda: Page.objects.get(size=1)), asked(lambda: list(Page.objects.filter(size=1)))
        assert all(f'FROM "{name}"' in queries[-1][-1] for queries in found)


@isolate_apps("tests.shelf")
def test_a_model_that_changes_after_its_first_use() -> None:
    class Page(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

    def made() -> list[Any]:
        return [Page(name="a"), Page.from_db("default", ["id", "name"], (1, "a"))]

    class Upper:
        """What trackers of changes and translations put in place of a column."""

        def __get__(self, instance: Any, owner: Any = None) -> Any:
            return self if instance is None else vars(instance)["name"].upper()

        def __set__(self, instance: Any, value: Any) -> None:
            vars(instance)["name"] = f"{value}!"

    assert [one.name for one in made()] == ["a", "a"]
    page: Any = Page
    usual = page.name
    page.name = Upper()
    assert [one.name for one in made()] == ["A!", "A!"]
    page.name = usual
    init = page.__init__

    def own(self: Any, *args: Any, **values: Any) -> None:
        init(self, *args, **values)
        self.seen = True

    page.__init__ = own
    assert [one.seen for one in made()] == [True, True]
    del page.__init__
    assert [hasattr(one, "seen") for one in made()] == [False, False]
    models.IntegerField(default=3).contribute_to_class(page, "size")
    assert Page(name="a").size == 3  # type: ignore[attr-defined]


@isolate_apps("tests.shelf")
def test_a_model_that_hides_a_column() -> None:
    from unchained._patches.django.models import columns

    class Hidden(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

        def __getattribute__(self, name: str) -> Any:
            return "***" if name == "name" else super().__getattribute__(name)

    assert columns(Hidden) is None  # it is never answered from its row


def test_ids_are_read_with_any_kind_of_key() -> None:
    keys: Any = [uuid.UUID(int=1), str(uuid.UUID(int=2)), uuid.UUID(int=3).hex, 4, "x", None]
    for order in (keys, keys[::-1]):
        patch._prepared.clear()
        same(*[lambda key=key: Book.objects.get(pk=key) for key in order])


@pytest.mark.parametrize(("owner", "name"), [(models.QuerySet, "filter"), (models.QuerySet, "_chain")])
def test_a_tool_that_wraps_a_method_sees_each_call(monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
    calls = list[str]()
    django = getattr(owner, name)

    def wrapper(self: Any, *args: Any, **values: Any) -> Any:
        calls.append(name)
        return django(self, *args, **values)

    monkeypatch.setattr(owner, name, wrapper)

    class Fresh(models.QuerySet[Any]):  # what is known of a class is worked out once
        pass

    counts = []
    for _ in range(3):
        calls.clear()
        with pytest.raises(Author.DoesNotExist):
            Fresh(Author).get(id=1)
        counts.append(len(calls))
    assert counts[0] and len({*counts}) == 1
