"""Values that pydantic writes by itself: as `json` and Django's encoder do, or left to them."""

import datetime
import enum
import ipaddress
import random
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from functools import partial
from typing import Annotated, Any, Generic, Literal, TypeVar

import pytest
from django.db import connection, models
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils.translation import gettext_lazy
from ninja.renderers import JSONRenderer
from pydantic import (
    AfterValidator,
    AnyUrl,
    BaseModel,
    ConfigDict,
    Field,
    IPvAnyAddress,
    PlainSerializer,
    RootModel,
    computed_field,
    field_serializer,
    model_serializer,
)

from tests.patches.test_output import answers
from tests.shelf.models import Author, Book, Tag
from unchained import API, ModelSchema, Schema
from unchained._answers import views
from unchained._patches.ninja import output as output_patch
from unchained.renderers import MsgspecRenderer
from unchained.routing import Encoder, Renderer
from unchained.testing import TestClient

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.filterwarnings("ignore:Pydantic serializer warnings", "ignore:`json_encoders` is deprecated"),
]

INF, NAN = float("inf"), float("nan")
OPTIONS: list[dict[str, Any]] = [
    {},
    {"by_alias": False},
    {"exclude_unset": True},
    {"exclude_defaults": True},
    {"exclude_none": True},
]


@pytest.fixture(autouse=True)
def written(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each answer was written without the encoder."""
    found: list[bool] = []
    usual: Any = output_patch._written

    def spy(*args: Any) -> Any:
        content = usual(*args)
        found.append(content is not None)
        return content

    monkeypatch.setattr(output_patch, "_written", spy)
    return found


def same(response: Any, value: Any, api: API | None = None, **options: Any) -> Any:
    """The answer, once it is known to be ninja's, with the types of its values."""
    direct, expected = answers(response, lambda: value, api, **options)
    assert repr(direct) == repr(expected)
    return direct[1]


def many(schema: Any) -> Any:
    return list.__class_getitem__(schema)


def zone(**offset: int) -> datetime.timezone:
    return datetime.timezone(datetime.timedelta(**offset))


class Word(enum.StrEnum):
    A = "x"


class Text(str, enum.Enum):  # noqa: UP042
    """`str()` gives its name, and `json` its value."""

    A = "x"


class Number(enum.IntEnum):
    ONE = 1


class Choice(models.TextChoices):
    ONE = "1", "One"


class Plain(enum.Enum):
    A = "x"


class Half(float, enum.Enum):
    A = 0.5


class Pair(tuple[int, int], enum.Enum):
    A = (1, 2)


DAY = datetime.datetime(2026, 1, 2, 3, 4, 5)
VALUES: list[tuple[Any, list[Any]]] = [
    (
        datetime.datetime,
        [
            DAY,
            *(DAY.replace(microsecond=micro) for micro in (1, 999, 1000, 123456, 999999)),
            *(DAY.replace(microsecond=micro, tzinfo=datetime.UTC) for micro in (0, 1, 123456)),
            *(DAY.replace(microsecond=5, tzinfo=zone(hours=hours, minutes=30)) for hours in (-3, 0, 5)),
            DAY.replace(microsecond=5, tzinfo=zone(hours=1, minutes=2, seconds=3)),
            DAY.replace(tzinfo=zone(seconds=3, microseconds=4)),
            *(datetime.datetime.min, datetime.datetime.max, DAY.replace(year=33)),
        ],
    ),
    (datetime.date, [datetime.date(2026, 1, 2), datetime.date.min, datetime.date.max]),
    (datetime.time, [datetime.time(1, 2), datetime.time(1, 2, 3, 4), datetime.time(1, 2, 3, 456789)]),
    (
        datetime.timedelta,
        [
            datetime.timedelta(),
            datetime.timedelta(days=1),
            datetime.timedelta(days=-1, seconds=3, microseconds=4),
            datetime.timedelta(hours=30, microseconds=120000),
            datetime.timedelta.max,
        ],
    ),
    (
        Decimal,
        [Decimal(one) for one in ("1.10", "1E+5", "0E-10", "-0", "0.000000001", "12345678901234567890.123456789")],
    ),
    (Annotated[Decimal, Field(allow_inf_nan=True)], [Decimal(one) for one in ("NaN", "Infinity", "-Infinity")]),
    (uuid.UUID, [uuid.UUID(int=5), uuid.uuid4()]),
    (bytes, [b"", b"abc", "é\u2028".encode()]),
    (float, [INF, -INF, NAN, 1e16, 1e22, -0.0, 5e-324, 0.1 + 0.2, 1.0]),
    (int, [0, -1, 2**70]),
    (bool, [True, False]),
    (str, ["", "None", 'None":', "\x00\x1f\x7f", '"\\/', "\u2028é🎉"]),
    (Word, [*Word]),
    (Text, [*Text]),
    (Number, [*Number]),
    (Choice, [*Choice]),
    (Plain, [*Plain]),
    (Half, [*Half]),
    (Literal["a", 1, True] | None, ["a", 1, True, None]),
    (IPvAnyAddress, [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")]),
    (Annotated[str, AfterValidator(str.upper)], ["a"]),
    (Annotated[datetime.datetime, PlainSerializer(lambda _: 1, when_used="json")], [DAY]),  # ninja never uses it
    (Any, [None, 1, INF, "a", [1, {"a": [None, NAN]}], uuid.UUID(int=5), [DAY, Decimal("1.0")], (1, 2)]),
]


class Tree(models.Model):
    """In no database: its attributes may be anything."""

    value = models.JSONField()
    maybe = models.JSONField()
    many = models.JSONField()
    named = models.JSONField()

    class Meta:
        app_label = "values"
        managed = False


def trees(values: list[Any]) -> list[Tree]:
    return [Tree(id=1, value=one, maybe=None, many=values, named={"a": one, "é": one}) for one in values]


def flat(kind: Any, **config: Any) -> Any:
    names: dict[str, Any] = {"value": kind, "maybe": kind | None, "many": list[kind], "named": dict[str, kind]}
    return type("Flat", (Schema,), {"__annotations__": names, "model_config": config})


def alone(kind: Any) -> Any:
    return type("Alone", (Schema,), {"__annotations__": {"value": kind}})


@pytest.mark.parametrize("options", OPTIONS, ids=str)
@pytest.mark.parametrize(("kind", "values"), VALUES, ids=range(len(VALUES)))
def test_each_type(written: list[bool], kind: Any, values: list[Any], options: dict[str, Any]) -> None:
    same(many(flat(kind)), trees(values), **options)
    assert written == [True]


@pytest.mark.parametrize(
    "config",
    [
        {"ser_json_temporal": "seconds", "ser_json_inf_nan": "strings"},
        {"ser_json_timedelta": "float", "ser_json_bytes": "base64", "ser_json_inf_nan": "null"},
        {"json_encoders": {datetime.datetime: lambda _: "x", Decimal: float, str: len, uuid.UUID: lambda _: 1}},
        {"use_enum_values": True},
    ],
    ids=["numbers", "texts", "encoders", "enums"],
)
@pytest.mark.parametrize(("kind", "values"), VALUES, ids=range(len(VALUES)))
def test_options_for_the_json_of_pydantic_are_not_used_by_ninja(kind: Any, values: list[Any], config: Any) -> None:
    same(many(flat(kind, **config)), trees(values))


LEFT: list[tuple[Any, Any]] = [
    (Any, {"a": DAY}),
    (Any, {None: 1}),
    (Any, {"a": [{INF: 1}]}),
    (Any, {NAN: 1}),
    (Any, Text.A),
    (Any, [Number.ONE, Plain.A]),
    (Any, gettext_lazy("Yes")),
    (Any, [gettext_lazy("Yes")]),
    (Any, "\ud800"),
    (Pair, Pair.A),
    (str | int, 3),
    (datetime.date | str, datetime.date(2026, 1, 2)),
    (tuple[datetime.datetime, ...], (DAY,)),
    (dict[int, datetime.datetime], {1: DAY}),
    (dict[bool, int], {True: 1}),
    (Annotated[datetime.datetime, PlainSerializer(lambda one: one.replace(microsecond=9))], DAY),
    (Annotated[Decimal, PlainSerializer(float)], Decimal("1.5")),
    (Annotated[str, AfterValidator(lambda _: DAY.replace(microsecond=1))], "a"),
    (AnyUrl, AnyUrl("https://a.b/é")),
]


@pytest.mark.parametrize(("kind", "value"), LEFT, ids=range(len(LEFT)))
def test_what_is_left_to_json(kind: Any, value: Any) -> None:
    same(alone(kind), Tree(value=value))
    same(many(alone(kind)), [Tree(value=value), Tree(value=value)])


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        (datetime.time, datetime.time(1, 2, tzinfo=datetime.UTC)),  # Django refuses it
        (bytes, b"\xff"),
        (dict[uuid.UUID, int], {uuid.UUID(int=1): 1}),
    ],
)
def test_the_same_errors(kind: Any, value: Any) -> None:
    found = []
    for direct in (True, False):
        with pytest.MonkeyPatch.context() as patched:
            if not direct:
                patched.setattr(output_patch, "_read", lambda *_: None)
            api = API()
            api.get("/", response=alone(kind))(lambda: Tree(value=value))
            with pytest.raises((ValueError, TypeError)) as error:
                TestClient(api).get("/")
        found.append((type(error.value), str(error.value)))
    assert found[0] == found[1]


class Inner(BaseModel):
    at: datetime.datetime
    price: Decimal


class Open(BaseModel):
    model_config = ConfigDict(extra="allow")
    at: datetime.datetime


class More(Inner):
    more: datetime.datetime


class Polymorphic(BaseModel):
    model_config = ConfigDict(polymorphic_serialization=True)
    at: datetime.datetime


class MorePolymorphic(Polymorphic):
    more: datetime.datetime


class Dates(RootModel[list[datetime.datetime]]):
    pass


T = TypeVar("T")


class Box(BaseModel, Generic[T]):
    held: T = Field(serialization_alias="kept")


class Shown(Schema):
    at: datetime.datetime = Field(alias="value")

    @computed_field
    def later(self) -> datetime.datetime:
        return self.at + datetime.timedelta(microseconds=1)

    @computed_field(alias="any")
    def anything(self) -> Any:
        return [self.at]


class ShownAsIs(Schema):
    value: datetime.datetime

    @field_serializer("value")
    def later(self, value: datetime.datetime) -> Any:
        return {"at": value, "more": [Decimal("1.0")]}


class ShownInJson(Schema):
    value: datetime.datetime

    @model_serializer(when_used="json")
    def never(self) -> str:
        return "never"


class Hidden(Schema):
    value: datetime.datetime = Field(exclude=True)
    many: Any


WHEN = DAY.replace(microsecond=123456, tzinfo=datetime.UTC)
INNER: dict[str, Any] = {"at": WHEN, "price": Decimal("1.0")}


@pytest.mark.parametrize("options", OPTIONS, ids=str)
@pytest.mark.parametrize(
    ("schema", "value", "is_written"),
    [
        (alone(Inner), INNER, True),
        (alone(Inner), More(**INNER, more=WHEN), True),
        (alone(Open), {"at": WHEN, "more": WHEN}, False),
        (alone(Polymorphic), MorePolymorphic(at=WHEN, more=WHEN), False),
        (alone(Dates), [WHEN], True),
        (alone(Box[datetime.datetime]), {"held": WHEN}, True),
        (alone(Box[Inner]), {"held": INNER}, True),
        (alone(Box[Any]), {"held": {"a": WHEN}}, False),
        (Shown, WHEN, True),
        (ShownAsIs, WHEN, False),
        (ShownInJson, WHEN, None),
        (Hidden, WHEN, True),
    ],
)
def test_schemas(written: list[bool], schema: Any, value: Any, is_written: bool | None, options: Any) -> None:
    same(many(schema), trees([value]), **options)
    assert is_written is None or written == [is_written]


@pytest.mark.parametrize(
    ("kind", "default"),
    [(datetime.date, DAY), (Decimal, 1.5), (str, gettext_lazy("Yes")), (str, DAY), (uuid.UUID, "a")],
)
def test_a_default_that_is_not_of_its_type(written: list[bool], kind: Any, default: Any) -> None:
    """pydantic does not check it."""
    names = {"items": many(alone(datetime.datetime)), "other": kind}
    schema = type("Page", (Schema,), {"__annotations__": names, "other": default})
    same(schema, {"items": trees([WHEN])})
    assert written == [False]


def test_a_page(written: list[bool]) -> None:
    class Item(Schema):
        value: datetime.datetime

    class Page(Schema):
        items: list[Item]
        at: datetime.datetime
        more: dict[str, Any]
        rate: float | None = INF

    same(Page, {"items": trees([WHEN]), "at": WHEN, "more": {"a": 1}})
    assert written == [True]
    same(Page, {"items": trees([WHEN]), "at": WHEN, "more": {"a": WHEN}})


@pytest.mark.parametrize(
    ("response", "value", "is_written"),
    [
        (list[datetime.datetime], [WHEN, WHEN], True),
        (dict[str, datetime.date | None], {"a": WHEN.date(), "b": None}, True),
        (dict[str, Decimal], {"None": Decimal("1.0")}, False),
        (list[float | None], [1.5, None, INF, NAN], True),
        (dict[int, datetime.datetime], {1: WHEN}, False),
        (dict[str, Any], {"a": WHEN}, False),
    ],
)
def test_data_without_a_schema(written: list[bool], response: Any, value: Any, is_written: bool) -> None:
    same(response, value)
    assert written == [is_written]


def test_an_encoder_of_ones_own_writes_what_it_knows(written: list[bool]) -> None:
    class Own(Encoder):
        def default(self, o: Any) -> Any:
            return sorted(o) if isinstance(o, set) else "own"

    class OwnRenderer(Renderer):
        encoder_class = Own

    class Two(Schema):
        value: datetime.datetime

    api = partial(API, renderer=OwnRenderer())
    assert same(Two, Tree(value=WHEN), api()) == {"value": "own"}
    assert same(dict, {"a": {"c", "b", "a"}}, api()) == {"a": ["a", "b", "c"]}
    assert written == [False, False]
    assert same(flat(float), trees([INF])[0], api())["value"] == INF  # it is not asked for these
    assert written[2:] == [True]


def test_a_renderer_with_its_own_way_keeps_it(written: list[bool]) -> None:
    class Two(Schema):
        value: datetime.datetime
        maybe: float

    api = API(renderer=MsgspecRenderer())
    api.get("/", response=Two)(lambda: Tree(value=WHEN, maybe=INF))
    assert TestClient(api).get("/").json() == {"value": "2026-01-02T03:04:05.123456Z", "maybe": None}
    written.clear()
    api = API(renderer=JSONRenderer())
    assert same(Two, Tree(value=WHEN, maybe=INF), api) == {"value": "2026-01-02T03:04:05.123Z", "maybe": INF}
    assert written == [True]


def test_random_schemas(written: list[bool]) -> None:
    chosen = random.Random(3)
    leaves = [(kind, values) for kind, values in VALUES if values]

    def one(depth: int) -> tuple[Any, Callable[[], Any]]:
        way = chosen.random()
        if depth == 0 or way < 0.4:
            kind, values = chosen.choice(leaves)
            return kind, lambda: chosen.choice(values)
        kind, make = one(depth - 1)
        if way < 0.55:
            return many(kind), lambda: [make() for _ in range(chosen.randrange(3))]
        if way < 0.7:
            return dict.__class_getitem__((str, kind)), lambda: {chosen.choice(["a", "é", ""]): make()}
        if way < 0.8:
            return kind | None, lambda: chosen.choice([None, make()])
        other, second = one(depth - 1)
        if way < 0.9:
            return kind | other, make
        inner = type("Inner", (BaseModel,), {"__annotations__": {"a": kind, "b": other}})
        return inner, lambda: {"a": make(), "b": second()}

    for _ in range(150):
        kinds = [one(3) for _ in range(3)]
        names = dict(zip(("value", "many", "named"), (kind for kind, _ in kinds), strict=True))
        schema = type("Any_", (Schema,), {"__annotations__": names})
        rows = [Tree(**{name: make() for name, (_, make) in zip(names, kinds, strict=True)}) for _ in range(2)]
        same(many(schema), rows)
    assert written.count(True) > 60


# the keys of many-to-many fields


class Keys(ModelSchema):
    class Meta:
        model = Book
        fields = ("id", "title", "author", "tags", "added", "extra")


@pytest.fixture
def books() -> list[Book]:
    tags = [Tag.objects.create(name=name) for name in "abc"]
    for number in range(4):
        book = Book.objects.create(title=f"Book {number}", author=Author.objects.create(name="a"), extra={"n": None})
        book.tags.set(tags[:number])
    return list(Book.objects.order_by("title"))


@pytest.fixture
def ways(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """How each answer was read: from rows, from objects or by ninja."""
    found: list[str] = []
    ninja, plan = output_patch._ninja, views.plan

    def by_ninja(*args: Any) -> Any:
        found.append("ninja")
        return ninja(*args)

    def by_plan(*args: Any) -> Any:
        if used := plan(*args):
            found.append("rows")
        return used

    monkeypatch.setattr(output_patch, "_ninja", by_ninja)
    monkeypatch.setattr(views, "plan", by_plan)
    yield found


def queries(response: Any, make: Callable[[], Any], ways: list[str], **options: Any) -> tuple[Any, str, int]:
    """The answer, how it was read and its queries, once they are known to be those of ninja."""
    found = []
    for direct in (True, False):
        with pytest.MonkeyPatch.context() as patched, CaptureQueriesContext(connection) as asked:
            if not direct:
                patched.setattr(output_patch, "_read", lambda *_: None)
                patched.setattr(views, "plan", lambda *_: None)
            api = API()
            api.get("/", response=response, **options)(lambda: make())
            ways.clear()
            answer = TestClient(api).get("/")
            found.append((answer.json(), (ways or ["objects"])[0], len(asked)))
    assert found[0][0] == found[1][0]
    assert found[0][2] == found[1][2]
    assert found[1][1] == "ninja"
    return found[0]


@pytest.mark.parametrize("loads", [True, False])
@pytest.mark.parametrize("options", OPTIONS, ids=str)
def test_keys_of_many_to_many(books: list[Book], ways: list[str], options: Any, loads: bool, settings: Any) -> None:
    settings.LOAD_RELATIONS = loads

    def ask(response: Any, make: Callable[[], Any]) -> tuple[Any, str, int]:
        return queries(response, make, ways, **options)

    rows, way, count = ask(list[Keys], lambda: Book.objects.order_by("title"))
    assert [len(one["tags"]) for one in rows] == [0, 1, 2, 3]
    assert (way, count) == (("rows", 2) if loads else ("objects", 5))
    assert ask(list[Keys], lambda: Book.objects.prefetch_related("tags").order_by("title"))[0] == rows
    assert ask(list[Keys], lambda: list(Book.objects.order_by("title")))[1] == "objects"
    assert ask(Keys, lambda: Book.objects.get(title="Book 2"))[0] == rows[2]
    assert ask(Keys, lambda: Book.objects.prefetch_related("tags").get(title="Book 2"))[0] == rows[2]
    # what the view chose
    chosen = models.Prefetch("tags", Tag.objects.filter(name="b").order_by("-name"))
    found = ask(list[Keys], lambda: Book.objects.prefetch_related(chosen).order_by("title"))[0]
    assert [len(one["tags"]) for one in found] == [0, 0, 1, 1]


def test_an_object_that_is_not_saved_has_the_error_of_ninja(books: list[Book]) -> None:
    found = []
    for direct in (True, False):
        with pytest.MonkeyPatch.context() as patched:
            if not direct:
                patched.setattr(output_patch, "_read", lambda *_: None)
            api = API()
            api.get("/", response=Keys)(lambda: Book(id=None, title="a", author=books[0].author, added=WHEN))
            with pytest.raises(Exception) as error:
                TestClient(api).get("/")
        found.append((type(error.value), str(error.value)))
    assert found[0] == found[1]


@pytest.mark.django_db(transaction=True)
@isolate_apps("tests.shelf")
def test_keys_of_every_kind(ways: list[str]) -> None:
    class Seen(models.Manager):  # type: ignore[type-arg]
        def get_queryset(self) -> Any:
            return super().get_queryset().filter(hidden=False)

    class Mark(models.Model):
        id = models.UUIDField(primary_key=True, default=uuid.uuid4)
        hidden = models.BooleanField(default=False)
        rank = models.IntegerField()
        objects = Seen()

        class Meta:
            app_label = "shelf"
            ordering = ("-rank",)

    class Slug(models.Model):
        code = models.CharField(primary_key=True, max_length=9)

        class Meta:
            app_label = "shelf"

    class Child(Slug):
        class Meta:
            app_label = "shelf"

    class Odd(models.Model):
        name = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

        @property
        def pk(self) -> Any:
            return f"odd {self.name}"

        @pk.setter
        def pk(self, value: Any) -> None:
            self.id = value

    class Page(models.Model):
        code = models.CharField(max_length=9, unique=True)
        labels = models.ManyToManyField(Mark, related_name="pages")
        slugs = models.ManyToManyField(Slug, related_name="slug_pages", through="Link")
        children = models.ManyToManyField(Child, related_name="child_pages")
        friends: Any = models.ManyToManyField("self")
        odds = models.ManyToManyField(Odd)
        coded = models.ManyToManyField(Slug, related_name="coded_pages", through="Coded")

        class Meta:
            app_label = "shelf"

    class Link(models.Model):
        page = models.ForeignKey(Page, models.CASCADE)
        slug = models.ForeignKey(Slug, models.CASCADE)
        note = models.CharField(max_length=9)

        class Meta:
            app_label = "shelf"

    class Coded(models.Model):
        page = models.ForeignKey(Page, models.CASCADE, to_field="code")
        slug = models.ForeignKey(Slug, models.CASCADE)

        class Meta:
            app_label = "shelf"

    def keys(of: Any, *names: str) -> Any:
        class Of(ModelSchema):
            class Meta:
                model = of
                fields = names

        return Of

    connection.disable_constraint_checking()
    with connection.schema_editor() as editor:
        for one in (Mark, Slug, Child, Odd, Page, Link, Coded):
            editor.create_model(one)
    labels = [Mark.objects.create(rank=rank, hidden=rank == 1) for rank in range(4)]
    slugs = [Slug.objects.create(code=code) for code in "ba"]
    children = [Child.objects.create(code=code) for code in "dc"]
    odd = Odd(name="a")
    odd.save()
    pages = [Page.objects.create(code=code) for code in "xyz"]
    for place, page in enumerate(pages):
        page.labels.set(labels[place:])
        page.children.set(children[place:])
        page.friends.add(*pages[place + 1 :])
        for slug in slugs[place:]:
            Link.objects.create(page=page, slug=slug, note="n")
            Coded.objects.create(page=page, slug=slug)

    ordered: Any = Page.objects.order_by("id")
    for name, way in (
        ("labels", "rows"),
        ("slugs", "rows"),
        ("children", "rows"),
        ("friends", "rows"),
        ("coded", "objects"),
        ("odds", "ninja"),
    ):
        schema = keys(Page, "id", name)
        for make in (lambda: ordered, lambda name=name: ordered.prefetch_related(name)):
            rows, used, _ = queries(many(schema), make, ways)
            assert (name, used) == (name, way)
        queries(schema, lambda: Page.objects.get(code="x"), ways)
        assert name == "odds" or len(rows[0][name]) >= 2

    class Code(Schema):
        code: str

    class WithCoded(Schema):
        coded: list[Code]

    assert queries(list[WithCoded], lambda: ordered, ways)[1] == "objects"
    first = queries(many(keys(Page, "labels")), lambda: ordered, ways)[0][0]
    assert first["labels"] == [str(labels[rank].pk) for rank in (3, 2, 0)]
    assert queries(many(keys(Page, "id", "labels", "slugs", "children")), lambda: ordered, ways)[1:] == ("rows", 4)
