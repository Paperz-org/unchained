"""Lists with their related objects, answered from rows: the same answers with as many queries, and no object."""

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import msgspec
import pytest
from django.db import connection, models
from django.db.models import Prefetch, QuerySet
from django.db.models.expressions import RawSQL
from django.db.models.signals import post_init
from django.test.utils import CaptureQueriesContext, isolate_apps
from pydantic import Field

from tests.shelf.models import Author, Book, Tag
from unchained import API, Schema
from unchained._answers import views
from unchained.testing import TestClient

pytestmark = [pytest.mark.django_db, pytest.mark.filterwarnings("error:Pydantic serializer warnings")]


class Named(Schema):
    name: str


class Listed(Schema):
    title: str
    author: Named
    tags: list[Named]


class Titled(Schema):
    title: str


class Shelf(Schema):
    called: str = Field(alias="name")
    book_set: list[Titled]


class Tagged(Schema):
    id: uuid.UUID
    tags: list[Named]


class Deep(Schema):
    name: str
    book_set: list[Tagged]


class NamedStruct(msgspec.Struct, rename={"name": "called"}):
    name: str


class ListedStruct(msgspec.Struct, rename="camel"):
    title: str
    author: NamedStruct
    tags: list[NamedStruct]
    in_print: bool


@pytest.fixture(autouse=True)
def only_what_is_asked(settings: Any) -> None:
    """These tests are about the relations that the view asks for."""
    settings.LOAD_RELATIONS = False


@pytest.fixture(autouse=True)
def books() -> list[Book]:
    tags = [Tag.objects.create(name=name) for name in "abc"]
    made = []
    for number in range(5):
        author = Author.objects.create(name=f"Author {number % 2}")
        made.append(Book.objects.create(title=f"Book {number}", author=author, extra={"n": None}))
        made[-1].tags.set(tags[: number % 4])
    return made


def both(kind: Any, make: Callable[[], Any], by_rows: bool = True) -> tuple[Any, list[str]]:
    """The answer and the queries of rows, once they are known to be the answer and the number of queries of objects."""
    api = API()
    api.get("/", response=list[kind])(lambda: make())
    client, plan, found, seen = TestClient(api), views.plan, [], []

    def spy(*asked: Any) -> Any:
        seen.append(plan(*asked))
        return seen[-1]

    for used in (spy, lambda *_: None):
        with pytest.MonkeyPatch.context() as patched, CaptureQueriesContext(connection) as queries:
            patched.setattr(views, "plan", used)
            found.append((client.get("/").json(), [query["sql"] for query in queries]))
    (rows, asked), (objects, expected) = found
    assert rows == objects
    assert len(asked) == len(expected)
    assert (seen[0] is not None) is by_rows
    return rows, asked


def everything() -> QuerySet[Book]:
    return Book.objects.select_related("author").prefetch_related("tags").order_by("title")


@pytest.mark.parametrize("kind", [Listed, ListedStruct])
@pytest.mark.parametrize(
    "make",
    [
        everything,
        lambda: everything()[1:4],
        lambda: everything().filter(tags__name="a", author__name__startswith="A"),
        lambda: everything().filter(title="none"),
        lambda: everything().filter(pk__in=[]),
        lambda: everything().reverse().using("default"),
        lambda: Book.objects.prefetch_related("author", "tags").order_by("title"),
        lambda: Book.objects.prefetch_related("author", "tags"),
    ],
)
def test_the_same_answers(kind: Any, make: Callable[[], Any]) -> None:
    both(kind, make)


def test_only_what_is_read_is_asked() -> None:
    rows, [books, _] = both(Listed, everything)
    assert rows[3] == {"title": "Book 3", "author": {"name": "Author 1"}, "tags": [{"name": name} for name in "abc"]}
    assert "secret" not in books
    assert "extra" not in books


def test_owners_as_annotations(monkeypatch: pytest.MonkeyPatch) -> None:
    """As Django 6.2 asks for them."""

    def extra(self: Any, select: dict[str, str]) -> Any:
        return self.annotate(**{name: RawSQL(text, ()) for name, text in select.items()})

    expected, _ = both(Listed, everything)
    monkeypatch.setattr(QuerySet, "extra", extra)
    assert both(Listed, everything)[0] == expected


def test_from_the_other_side() -> None:
    both(Shelf, lambda: Author.objects.prefetch_related("book_set").order_by("id"))
    both(Shelf, lambda: Author.objects.prefetch_related("book_set").filter(id=0))


def test_lists_in_lists() -> None:
    rows, queries = both(Deep, lambda: Author.objects.prefetch_related("book_set__tags").order_by("id"))
    assert [len(one["book_set"][0]["tags"]) for one in rows] == [0, 1, 2, 3, 0]
    assert len(queries) == 3
    both(Deep, lambda: Author.objects.prefetch_related("book_set", "book_set__tags").order_by("id"))


@pytest.mark.parametrize(
    ("kind", "make"),
    [
        (Listed, lambda: Book.objects.order_by("title")),  # Django asks for each author, and for each list
        (Listed, lambda: Book.objects.select_related("author").order_by("title")),
        (Listed, lambda: everything().prefetch_related("author__book_set")),
        (Titled, lambda: Book.objects.prefetch_related("tags").order_by("title")),
        (Listed, lambda: Book.objects.select_related().prefetch_related("tags").order_by("title")),
        (
            Shelf,
            lambda: Author.objects.prefetch_related(
                Prefetch("book_set", Book.objects.filter(title__endswith="1"))
            ).order_by("id"),
        ),
        (Deep, lambda: Author.objects.prefetch_related("book_set").order_by("id")),
    ],
)
def test_other_queries_give_objects(kind: Any, make: Callable[[], Any]) -> None:
    both(kind, make, by_rows=False)


def test_signals_need_objects() -> None:
    def shout(instance: Any, **_: Any) -> None:
        instance.name = instance.name.upper()

    post_init.connect(shout, sender=Tag)
    try:
        rows, _ = both(Listed, everything, by_rows=False)
    finally:
        post_init.disconnect(shout, sender=Tag)
    assert rows[1]["tags"] == [{"name": "A"}]


@pytest.fixture
def made() -> Iterator[Callable[..., None]]:
    """Makes the tables of models, until the end of the test."""
    kinds: list[Any] = []

    def make(*models_: Any) -> None:
        with connection.schema_editor() as editor:
            for one in models_:
                editor.create_model(one)
                kinds.append(one)

    if connection.vendor == "sqlite":
        connection.disable_constraint_checking()
    yield make


@pytest.mark.django_db(transaction=True)
@isolate_apps("tests.shelf")
def test_relations_of_every_kind(made: Callable[..., None]) -> None:
    class Seen(models.Manager):  # type: ignore[type-arg]
        def get_queryset(self) -> Any:
            return super().get_queryset().filter(hidden=False)

    class Distinct(models.Manager):  # type: ignore[type-arg]
        def get_queryset(self) -> Any:
            return super().get_queryset().distinct()

    class Tree(models.Model):
        code = models.CharField(max_length=9, unique=True)
        above = models.ForeignKey("self", models.CASCADE, null=True, related_name="below")

        class Meta:
            app_label = "shelf"

    class Leaf(models.Model):
        tree = models.ForeignKey(Tree, models.CASCADE, related_name="leaves")
        hidden = models.BooleanField(default=False)
        objects = Seen()

        class Meta:
            app_label = "shelf"
            ordering = ("-id",)

    class Fruit(models.Model):
        tree = models.ForeignKey(Tree, models.CASCADE, related_name="fruits", to_field="code")

        class Meta:
            app_label = "shelf"

    class Nest(models.Model):
        tree = models.ForeignKey(Tree, models.CASCADE, related_name="nests")
        objects = Distinct()

        class Meta:
            app_label = "shelf"

    class Label(models.Model):
        tree = models.OneToOneField(Tree, models.CASCADE, related_name="label")

        class Meta:
            app_label = "shelf"

    class Id(Schema):
        id: int

    class Above(Schema):
        code: str
        above: Id | None = None

    class Higher(Schema):
        id: int
        above: Above | None

    class WithLeaves(Schema):
        leaves: list[Id]

    class WithFruits(Schema):
        fruits: list[Id]

    class WithNests(Schema):
        nests: list[Id]

    class WithLabel(Schema):
        label: Id | None = None

    class WithBelow(Schema):
        code: str
        below: list[Above]

    made(Tree, Leaf, Fruit, Nest, Label)
    root = Tree.objects.create(code="a")
    low = Tree.objects.create(code="b", above=root)
    Tree.objects.create(code="c", above=low)
    for tree in (root, low):
        for kind in (Leaf, Fruit, Nest):
            kind.objects.create(tree=tree)
            kind.objects.create(tree=tree)
        Leaf.objects.create(tree=tree, hidden=True)
    Label.objects.create(tree=low)
    trees: Any = Tree.objects.order_by("id")

    rows, _ = both(Higher, lambda: trees.select_related("above__above"))
    assert rows[2]["above"] == {"code": "b", "above": {"id": root.pk}}
    rows, _ = both(WithLeaves, lambda: trees.prefetch_related("leaves"))
    assert [len(one["leaves"]) for one in rows] == [2, 2, 0]
    both(WithFruits, lambda: trees.prefetch_related("fruits"), by_rows=False)
    both(WithNests, lambda: trees.prefetch_related("nests"), by_rows=False)
    rows, _ = both(WithLabel, lambda: trees.select_related("label"), by_rows=False)
    assert [one["label"] is None for one in rows] == [True, False, True]
    both(WithBelow, lambda: trees.prefetch_related("below"), by_rows=False)
