"""Answers written in one go, and objects made from rows without `__init__`: as ninja and Django do it."""

import datetime
import json
import pickle
from collections.abc import Callable, Iterator
from decimal import Decimal
from enum import IntEnum
from functools import partial
from types import MappingProxyType
from typing import Annotated, Any

import pytest
from django.db import models
from django.db.models.signals import post_init, pre_init
from django.http import HttpRequest, HttpResponse
from django.test.utils import isolate_apps
from ninja.renderers import JSONRenderer
from pydantic import (
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationError,
    computed_field,
    field_serializer,
    field_validator,
    model_serializer,
)

from tests.shelf.models import Author, Book, Tag
from unchained import API, Schema, Status
from unchained._answers import schemas, views
from unchained._patches.django import models as models_patch
from unchained._patches.ninja import output as output_patch
from unchained.routing import Encoder, Renderer
from unchained.testing import TestClient

pytestmark = [pytest.mark.django_db, pytest.mark.filterwarnings("error:Pydantic serializer warnings")]


class Native(Schema):
    title: str
    in_print: bool
    secret: str | None = None


class Dated(Schema):
    added: datetime.datetime
    title: str


class Loose(Schema):
    extra: dict[str, Any]
    id: Any


class Written(Schema):
    title: str

    @field_serializer("title")
    def louder(self, value: str) -> str:
        return value.upper()


class Whole(Schema):
    title: str

    @model_serializer
    def alone(self) -> str:
        return self.title


class Computed(Schema):
    title: str

    @computed_field
    def length(self) -> int:
        return len(self.title)


class Checked(Schema):
    title: Annotated[str, Field(max_length=12)]

    @field_validator("title")
    @classmethod
    def louder(cls, value: str) -> str:
        return value + "!"


class Renamed(Schema):
    model_config = ConfigDict(populate_by_name=True)
    writer: int = Field(alias="author_id")
    name: str = Field(validation_alias="title", serialization_alias="called")


WHEN = datetime.datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=datetime.UTC)


class WrittenDate(Schema):
    title: str

    @field_serializer("title")
    def when(self, _: str) -> datetime.datetime:
        return WHEN


class WholeDate(Schema):
    title: str

    @model_serializer
    def when(self) -> dict[str, Any]:
        return {"when": WHEN}


class ComputedDate(Schema):
    title: str

    @computed_field
    def when(self) -> datetime.datetime:
        return WHEN


class Author_(Schema):
    name: str


class Nested(Schema):
    author: Author_


class Tagged(Schema):
    title: str
    author: Author_
    tags: list[Author_]  # the same schema twice


class Shelf(Schema):
    name: str
    book_set: list[Native]


class Around(Schema):
    author: Shelf | None = None
    tags: list[Author_] | None = None


class Upper(Schema):
    name: str

    @staticmethod
    def resolve_name(author: Any) -> str:
        return str(author.name).upper()


class Deep(Schema):
    author: Upper
    title: str


class Text(Schema):
    pk: Any


class Written_(Schema):
    name: str

    @field_serializer("name")
    def louder(self, name: str) -> str:
        return name.upper()


class Family(Schema):
    """A tag has books that have tags..."""

    name: str
    book_set: "list[Member]"


class Member(Schema):
    tags: list[Family]


Family.model_rebuild()


class Several(Schema):
    title: str
    tags: tuple[Author_, ...]


class Inside(Schema):
    a: list[int | None]


class ColumnInside(Schema):
    extra: Inside  # a schema that is used twice, for a column
    again: Inside = Field(validation_alias="extra")


class NestedWritten(Schema):
    author: Written_


SHORT: list[Any] = [
    Native,
    Dated,
    Loose,
    Written,
    Whole,
    Computed,
    Checked,
    Renamed,
    WrittenDate,
    WholeDate,
    ComputedDate,
]
SHORT += [Nested, Tagged, Around, NestedWritten]
LONG: list[Any] = [Deep, Text, Several, ColumnInside]
OPTIONS: list[dict[str, Any]] = [
    {},
    {"by_alias": False},
    {"exclude_unset": True},
    {"exclude_defaults": True},
    {"exclude_none": True},
]


@pytest.fixture
def books() -> list[Book]:
    author = Author.objects.create(name="Ann")
    for title in ("One", 'é "2" \u2028 <b>', "日本 🎉"):
        book = Book.objects.create(title=title, author=author, extra={"a": [1, None, 2]})
        book.tags.set([Tag.objects.create(name=name) for name in ("a", "b")])
    return list(Book.objects.order_by("title"))


@pytest.fixture
def by_ninja(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """The answers left to ninja."""
    left: list[Any] = []
    ninja = output_patch._by_ninja

    def counted(*args: Any) -> Any:
        left.append(args)
        return ninja(*args)

    monkeypatch.setattr(output_patch, "_by_ninja", counted)
    yield left


def answers(response: Any, view: Callable[[], Any], api: API | None = None, **options: Any) -> list[Any]:
    """The answer, then ninja's."""
    api = api or API()
    api.get("/", response=response, **options)(view)
    found = []
    for direct in (True, False):
        with pytest.MonkeyPatch.context() as patched:
            if not direct:
                patched.setattr(output_patch, "_read", lambda *_: None)
                patched.setattr(views, "plan", lambda *_: None)
            answer = TestClient(api).get("/")
            found.append((answer.status_code, json.loads(answer.content), answer["Content-Type"]))
    return found


@pytest.mark.parametrize("options", OPTIONS, ids=str)
@pytest.mark.parametrize("schema", [*SHORT, *LONG])
def test_the_same_as_ninja(books: list[Book], by_ninja: list[Any], schema: Any, options: dict[str, Any]) -> None:
    for response, view in (
        (schema, lambda: books[0]),
        (list[schema], lambda: books),
        (list[schema], lambda: Book.objects.order_by("title")),
        ({201: list[schema]}, lambda: books),
    ):
        by_ninja.clear()
        direct, expected = answers(response, view, **options)
        assert direct == expected
        assert len(by_ninja) == (1 if schema in SHORT else 2)


def test_what_is_left_to_ninja(books: list[Book], by_ninja: list[Any]) -> None:
    for response, view, left in (
        (list[Native], lambda: books[:0], 1),
        (list[Native], lambda: [books[0], {"title": "a", "in_print": True}], 2),
        (list[Native], lambda: Book.objects.values("title", "in_print"), 1),
        (Native | None, lambda: None, 2),
        (Native | None, lambda: books[0], 2),
        (Annotated[list[Native], Field(max_length=9)], lambda: books, 2),
        ({200: Native, 201: list[Native]}, lambda: Status(201, books), 1),
        ({200: Native, ...: list[Native]}, lambda: Status(404, books), 1),
    ):
        by_ninja.clear()
        direct, expected = answers(response, view)
        assert direct == expected
        assert len(by_ninja) == left


class PageOf(Schema):
    """What `paginate` answers."""

    items: list[Whole]
    count: int
    more: str | None = "no"


class TwoLists(Schema):
    books: list[Native]
    people: list[Author_] = Field(alias="authors")


class Counted(Schema):
    items: list[Native]
    count: int

    @field_validator("count")
    @classmethod
    def one_more(cls, count: int) -> int:
        return count + 1


class Resolved(Schema):
    items: list[Native]
    count: int

    @staticmethod
    def resolve_count(page: Any) -> int:
        return 7


@pytest.mark.parametrize("options", [{}, {"by_alias": True}, {"exclude_defaults": True}, {"exclude_unset": True}])
def test_pages(books: list[Book], by_ninja: list[Any], options: dict[str, Any]) -> None:
    people = Author.objects.order_by("name")
    for response, view, left in (
        (PageOf, lambda: {"items": Book.objects.order_by("title"), "count": 3}, 1),
        (PageOf, lambda: {"items": [*books], "count": 3, "more": None, "other": 1}, 1),
        (PageOf, lambda: {"items": Book.objects.none(), "count": 0}, 2),
        (TwoLists, lambda: {"books": books, "authors": people}, 1),
        (Counted, lambda: {"items": books, "count": 1}, 2),
        (Resolved, lambda: {"items": books, "count": 1}, 2),
    ):
        by_ninja.clear()
        direct, expected = answers(response, view, **options)
        assert direct == expected
        assert len(by_ninja) == left, response
    wrong: Any
    for wrong in ({"items": books, "count": "x"}, {"items": [books[0], books[0].author], "count": 1}):
        with pytest.raises(ValidationError, match="NinjaResponseSchema"):
            answers(PageOf, partial(lambda value: value, wrong))


@isolate_apps("tests.shelf")
def test_a_manager_that_does_more_is_asked(by_ninja: list[Any]) -> None:
    class Shown(models.Manager):  # type: ignore[type-arg]
        def all(self) -> Any:
            return [leaf for leaf in super().all() if leaf.name != "hidden"]

    class Tree(models.Model):
        class Meta:
            app_label = "shelf"

    class Leaf(models.Model):
        tree = models.ForeignKey(Tree, models.CASCADE, related_name="leaves")
        name = models.CharField(max_length=9)
        objects = Shown()

        class Meta:
            app_label = "shelf"

    class WithLeaves(Schema):
        leaves: list[Author_]

    tree: Any = Tree(id=1)
    found = tree.leaves.none()
    found._result_cache = [Leaf(name="hidden"), Leaf(name="seen")]
    tree._prefetched_objects_cache = {"leaves": found}
    direct, expected = answers(WithLeaves, lambda: tree)
    assert direct == expected
    assert direct[1] == {"leaves": [{"name": "seen"}]}


def test_a_state_is_emptied_for_the_garbage_collector() -> None:
    state: Any = models.base.ModelState()
    models_patch._empty(state)
    assert "fields_cache" not in vars(state)
    kept = state.fields_cache
    kept["author"] = Author()
    models_patch._empty(state)
    assert kept == {}


def test_a_schema_inside_itself(by_ninja: list[Any]) -> None:
    tag = Tag.objects.create(name="a")
    direct, expected = answers(Family, lambda: tag)
    assert direct == expected
    assert direct[1] == {"name": "a", "book_set": []}
    assert len(by_ninja) == 2


@isolate_apps("tests.shelf")
def test_every_relation(by_ninja: list[Any]) -> None:
    class Owner(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

    class Card(models.Model):
        owner = models.OneToOneField(Owner, models.CASCADE)
        friends = models.ManyToManyField(Owner, related_name="friend_cards")
        above = models.ForeignKey("self", models.CASCADE, null=True, related_name="below")
        scan = models.FileField()

        class Meta:
            app_label = "shelf"

        @property
        def text(self) -> str:
            return "text"

    class Name(Schema):
        name: str

    class Low(Schema):
        id: int
        owner: Name

    class WithCard(Schema):
        name: str
        card: Low | None = None
        friend_cards: list[Low]

    class Whole(Schema):
        owner: WithCard
        friends: list[Name]
        above: Low | None
        below: list[Low]

    class WithFile(Schema):
        scan: str

    class WithProperty(Schema):
        text: str

    ann, bob = Owner(id=1, name="Ann"), Owner(id=2, name="Bob")
    card = Card(id=1, owner=ann, above=None, scan="a.txt")
    low = Card(id=2, owner=bob, above=card, scan="")
    caches: Any = {
        ann: {"friend_cards": [low], "card": card},
        bob: {"friend_cards": [], "card": low},
        card: {"friends": [ann, bob], "below": [low]},
        low: {"friends": [], "below": []},
    }
    for one, cached in caches.items():
        for name, values in cached.items():
            if isinstance(values, list):
                found = getattr(one, name).none()
                found._result_cache = values
                vars(one).setdefault("_prefetched_objects_cache", {})[name] = found
            else:
                one._state.fields_cache[name] = values
    alone = Owner(id=3, name="Eve")
    vars(alone)["_prefetched_objects_cache"] = {"friend_cards": vars(bob)["_prefetched_objects_cache"]["friend_cards"]}
    alone._state.fields_cache["card"] = None  # as when it was looked for and is missing

    for schema, value, left in (
        (Whole, card, 1),
        (Whole, low, 1),
        (WithCard, alone, 1),
        (WithFile, card, 2),
        (WithProperty, card, 2),
    ):
        by_ninja.clear()
        direct, expected = answers(schema, partial(lambda value: value, value))
        assert direct == expected
        assert len(by_ninja) == left, schema


def test_relations_ask_the_database_as_often(books: list[Book], django_assert_num_queries: Any, settings: Any) -> None:
    settings.LOAD_RELATIONS = False
    api = API()
    api.get("/", response=list[Tagged])(
        lambda: Book.objects.select_related("author").prefetch_related("tags").order_by("title")
    )
    api.get("/lazy", response=list[Tagged])(lambda: Book.objects.order_by("title"))
    client = TestClient(api)
    with django_assert_num_queries(2):
        found = client.get("/").json()
    assert [one["tags"] for one in found] == [[{"name": "a"}, {"name": "b"}]] * 3
    with django_assert_num_queries(7):
        assert client.get("/lazy").json() == found


class Number(IntEnum):
    ONE = 1


class Words(str):
    __slots__ = ()


PLAIN: list[tuple[Any, Any, int]] = [
    (dict, {"a": WHEN, 1: None, "b": [Decimal("1.50"), {"c": float("inf")}]}, 1),
    (dict, {"a": [1, None, {"b": (True, 1.5)}], 2: float("nan"), None: "é"}, 1),
    (dict[str, Any], {"a": [1, None, {"b": (True, 1.5)}], "c": {None: float("inf")}}, 1),
    (dict[str, Any], {"a": {"b": Number.ONE, "c": Words("d")}}, 1),
    (list, [{"a": 1}, (2, [3]), WHEN], 1),
    (list[dict[str, Any]], [{"a": {"b": None}}, {}], 1),
    (Any, {"a": [Decimal("1.50"), 2]}, 1),
    (dict[str, int], {"é": 1, "b": 2}, 1),
    (dict[int, float], {1: 2, 3: float("nan")}, 1),
    (dict[str, Any], {"schema": Author_(name="Ann")}, 1),
    (list[str], ["a", '"\u2028<é>'], 1),
    (list[datetime.datetime], [WHEN], 1),
    (list[float | None], [1, None, float("-inf")], 1),
    (str, "text", 1),
    (int, "12", 1),
    (float, 1, 1),
    (bool, True, 1),
    (Any, [WHEN], 1),
    (list[int | str], [1, "a"], 2),
    (dict[str, Author_], {"a": {"name": "Ann"}}, 2),
    (Annotated[int, Field(lt=9)], 3, 2),
    ({200: int, 400: str}, 3, 1),
    (dict[str, Annotated[int, PlainSerializer(str)]], {"a": 3}, 2),
]


@pytest.mark.parametrize(("response", "value", "left"), PLAIN, ids=lambda one: str(one)[:40])
def test_plain_answers(by_ninja: list[Any], response: Any, value: Any, left: int) -> None:
    direct, expected = answers(response, lambda: value)
    assert str(direct) == str(expected)  # nan is not equal to itself
    assert len(by_ninja) == left


@pytest.mark.parametrize("many", [True, False])
def test_the_same_errors(books: list[Book], many: bool) -> None:
    books[0].title = "x" * 13
    api = API()
    api.get("/", response=list[Checked] if many else Checked)(lambda: books if many else books[0])
    found = []
    for direct in (True, False):
        with pytest.MonkeyPatch.context() as patched:
            if not direct:
                patched.setattr(output_patch, "_read", lambda *_: None)
            with pytest.raises(Exception) as error:
                TestClient(api).get("/")
        found.append((type(error.value), str(error.value)))
    assert found[0] == found[1]
    assert "max_length" in found[0][1] or "at most 12" in found[0][1]


def test_an_own_renderer_is_used(books: list[Book]) -> None:
    class Wrapped(JSONRenderer):
        def render(self, request: Any, data: Any, *, response_status: int) -> Any:
            return json.dumps({"data": data})

    class Sorted(JSONRenderer):
        def __init__(self) -> None:
            self.json_dumps_params = {"indent": 2}

    direct, expected = answers(list[Native], lambda: books, API(renderer=Wrapped()))
    assert direct == expected
    assert [*direct[1]] == ["data"]
    api = API(renderer=Sorted())
    api.get("/", response=Native)(lambda: books[0])
    assert TestClient(api).get("/").content.startswith(b'{\n  "title"')


@isolate_apps("tests.shelf")
def test_numbers() -> None:
    class Measure(models.Model):
        value = models.FloatField()
        big = models.BigIntegerField()
        exact = models.DecimalField(max_digits=9, decimal_places=2)

        class Meta:
            app_label = "shelf"

    class Out(Schema):
        value: float
        big: int

    class Exact(Schema):
        exact: Decimal

    for value in (1e16, 0.1 + 0.2, -0.0, float("inf"), float("-inf"), 5e-324, 3.0):
        row = Measure(value=value, big=2**63 - 1, exact=Decimal("1.10"))
        for response in (list[Out], list[Exact]):
            direct, expected = answers(response, partial(list, [row]))
            assert repr(direct) == repr(expected)
    direct, expected = answers(Out, lambda: Measure(value=float("nan"), big=1))
    assert direct == expected
    assert direct[1] == {"value": None, "big": 1}  # JSON has no such number


# objects made from rows


def state(made: Any) -> Any:
    kept = {**vars(made)}
    names = [*kept]
    # Django makes `fields_cache` when it is first read
    return type(made), names, {"fields_cache": {}, **vars(kept.pop("_state"))}, kept


def both(kind: Any, values: tuple[Any, ...], names: list[str] | None = None) -> tuple[Any, Any]:
    names = names or [field.attname for field in kind._meta.concrete_fields]
    return kind.from_db("default", names, values), models_patch._from_db(kind, "default", names, values)


def test_an_object_is_the_one_django_makes(books: list[Book]) -> None:
    row = Book.objects.values_list().first()
    assert row
    made, expected = both(Book, row)
    assert state(made) == state(expected)
    copies = [state(pickle.loads(pickle.dumps(one))) for one in (made, expected)]
    assert copies[0] == copies[1]
    assert made.author.name == "Ann"
    made.title = "Changed"
    made.save()
    assert Book.objects.get(pk=made.pk).title == "Changed"
    partial, expected = both(Author, (1,), ["id"])
    assert state(partial) == state(expected)
    assert partial.get_deferred_fields() == {"name"}


@pytest.mark.parametrize("signal", [pre_init, post_init])
def test_signals_are_sent(signal: Any) -> None:
    seen: list[Any] = []

    def receiver(sender: Any, **_: Any) -> None:
        seen.append(sender)

    signal.connect(receiver, sender=Tag)
    try:
        both(Tag, (1, "a"))
        both(Author, (1, "a"))
    finally:
        signal.disconnect(receiver, sender=Tag)
    assert seen == [Tag, Tag]
    both(Tag, (1, "a"))
    assert len(seen) == 2


@isolate_apps("tests.shelf")
def test_models_that_do_more_keep_it() -> None:
    class Upper:
        def __set__(self, instance: Any, value: Any) -> None:
            vars(instance)["name"] = value.upper()

        def __get__(self, instance: Any, owner: Any = None) -> Any:
            return vars(instance)["name"] if instance else self

    class UpperField(models.CharField):
        def contribute_to_class(self, cls: Any, name: str, private_only: bool = False) -> None:
            super().contribute_to_class(cls, name, private_only)
            setattr(cls, name, Upper())

    class Meta:
        app_label = "shelf"

    class Base:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.seen = True

    class Last:
        def __init__(self) -> None:
            self.last = True

    name: Any = models.CharField(max_length=9)

    def model(title: str, *bases: Any, **attrs: Any) -> Any:
        return type(title, bases, {"__module__": __name__, "Meta": Meta, "name": name.clone(), **attrs})

    def setter(self: Any, key: str, value: Any) -> None:
        object.__setattr__(self, key, value * 2 if key == "name" else value)

    def new(cls: Any, *args: Any) -> Any:
        made = object.__new__(cls)
        made.made = True
        return made

    kinds = [
        model("WithInit", Base, models.Model),
        model("WithLast", models.Model, Last),
        model("WithDescriptor", models.Model, name=UpperField(max_length=9)),
        model("WithSetattr", models.Model, __setattr__=setter),
        model("WithNew", models.Model, __new__=new),
    ]
    plain = state(both(model("Usual", models.Model), (1, "a"))[0])
    for kind in kinds:
        assert models_patch.columns(kind) is None
        made, expected = both(kind, (1, "a"))
        assert state(made) == state(expected)
        assert state(made)[1:] != plain[1:], kind


@isolate_apps("tests.shelf")
def test_an_own_from_db_can_give_deferred_values() -> None:
    class Late(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

        @classmethod
        def from_db(cls, db: Any, field_names: Any, values: Any, **options: Any) -> Any:
            return super().from_db(db, field_names, (values[0], models.DEFERRED), **options)

    assert Late.from_db("default", ["id", "name"], (1, "a")).get_deferred_fields() == {"name"}


@isolate_apps("tests.shelf")
def test_inherited_columns() -> None:
    class Place(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

    class Bar(Place):
        beers = models.IntegerField()

        class Meta:
            app_label = "shelf"

    assert models_patch.columns(Bar) == ["id", "name", "place_ptr_id", "beers"]
    made, expected = both(Bar, (1, "a", 1, 3))
    assert state(made) == state(expected)


def test_a_charset_that_changes_is_followed() -> None:
    """Django searches it in the content type each time; it is kept for each text of it."""
    response = HttpResponse("", content_type="application/json; charset=utf-8")
    for charset in ("utf-8", "latin-1", "utf-8", '"latin-1"'):
        response["Content-Type"] = f"application/json; charset={charset}"
        response.content = "é"
        assert response.content == "é".encode(charset.strip('"'))
    response["Content-Type"] = "application/json"
    assert response.charset == "utf-8"


def test_an_encoder_of_ones_own_is_made_for_each_answer() -> None:
    class Own(Encoder):
        def encode(self, o: Any) -> str:
            vars(self)["asked"] = vars(self).get("asked", 0) + 1
            return f"{vars(self)['asked']}"

    class OwnRenderer(Renderer):
        encoder_class = Own

    class Indented(Renderer):
        json_dumps_params = MappingProxyType({"indent": 1})

    request = HttpRequest()
    assert [OwnRenderer().render(request, {}, response_status=200) for _ in range(2)] == ["1", "1"]
    assert Indented().render(request, {"a": 1}, response_status=200) == '{\n "a": 1\n}'
    assert json.loads(Renderer().render(request, {"a": "é"}, response_status=200)) == {"a": "é"}


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Whether each answer made an object of its schema."""
    ways: list[str] = []
    usual: Any = output_patch._read

    def found(*asked: Any) -> Any:
        if known := usual(*asked):
            ways.append("object" if "ModelValidator" in repr(known[1].validate.__self__) else "row")
        return known

    monkeypatch.setattr(output_patch, "_read", found)
    return ways


def asked(schema: Any, value: Any, **options: Any) -> Any:
    api = API(urls_namespace="read")
    api.get("/", response=schema, **options)(lambda request: value)
    return TestClient(api).get("/").json()


def test_columns_alone_are_read_without_an_object(books: list[Book], read: list[str]) -> None:
    first = Book.objects.order_by("id")[0]
    for schema in (Native, Dated, Checked, Renamed):
        one, [other, *_] = asked(schema, first), asked(list.__class_getitem__(schema), Book.objects.order_by("id"))
        assert one == other
    assert {*read} == {"row"}


@pytest.mark.parametrize("schema", [Written, Computed, NestedWritten])
def test_what_needs_an_object_has_one(books: list[Book], read: list[str], schema: Any) -> None:
    asked(schema, books[0])
    assert read == ["object"]


def test_a_default_is_only_left_out_of_an_object(books: list[Book], read: list[str]) -> None:
    class Known(Schema):
        in_print: bool = books[0].in_print
        title: str

    assert asked(Known, books[0], exclude_defaults=True) == {"title": books[0].title}
    assert read == ["object"]


def test_a_column_that_is_not_loaded_is_not_its_default(books: list[Book], read: list[str]) -> None:
    class Defaults(Schema):
        title: str = "a default"

    found = asked(list[Defaults], Book.objects.defer("title").order_by("id"))
    assert [one["title"] for one in found] == [*Book.objects.order_by("id").values_list("title", flat=True)]
    assert read == ["row"]


@isolate_apps("tests.shelf")
def test_a_model_or_a_schema_that_does_more_has_its_object() -> None:
    class Asked(Author):
        def __getattribute__(self, name: str) -> Any:
            return super().__getattribute__(name)

        class Meta:
            app_label, proxy = "shelf", True

    class Late(Schema):
        name: str

        def model_post_init(self, context: Any) -> None:
            self.name += " late"

    of_model: Any = schemas._of_model
    assert "ModelValidator" not in repr(of_model(Author_, Author, False, False).validate.__self__)
    assert "ModelValidator" in repr(of_model(Late, Author, False, False).validate.__self__)
    assert asked(Author_, Asked.objects.create(name="bob")) == {"name": "bob"}
    ada = Author.objects.create(name="ada")
    assert asked(Late, ada) == {"name": "ada late"}
