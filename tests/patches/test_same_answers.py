"""An answer is that of ninja, whatever its schema has: code, options, relations, a schema used several times."""

import datetime
import gc
import json
import random
import weakref
from collections.abc import Callable, Iterator
from typing import Annotated, Any, ClassVar

import pytest
from django.contrib.auth.models import User
from django.db import connection, models
from django.test.utils import CaptureQueriesContext, isolate_apps
from ninja.operation import Operation
from ninja.streaming import JSONL, SSE
from pydantic import (
    Field,
    PlainSerializer,
    computed_field,
    create_model,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

from tests.shelf.models import Author, Book, Tag
from unchained import API, Schema
from unchained._answers import nodes, plans, schemas, views
from unchained._patches.ninja import input as input_patch
from unchained._patches.ninja import output as output_patch
from unchained.renderers import MsgspecRenderer
from unchained.testing import TestClient

pytestmark = pytest.mark.django_db

#: For the schemas made in a test
LIST: Any = list


@pytest.fixture
def books() -> list[Book]:
    tags = [Tag.objects.create(name=name) for name in "abc"]
    for number in range(4):
        book = Book.objects.create(title=f"Book {number}", author=Author.objects.create(name=f"Ann {number}"))
        book.tags.set(tags[: number % 3])
    return list(Book.objects.order_by("title"))


def both(response: Any, view: Callable[[], Any], **options: Any) -> list[Any]:
    """The answer, the one that ninja's own code reads and unchained writes, then the one of ninja alone."""
    api = API()
    api.get("/", response=response, **options)(lambda: view())
    found: list[Any] = []
    for way in range(3):
        with pytest.MonkeyPatch.context() as patched:
            if way:
                patched.setattr(output_patch, "_read", lambda *_: None)
                patched.setattr(views, "plan", lambda *_: None)
            if way == 2:
                patched.setattr(Operation, "_result_to_response", output_patch._ninja)
            try:
                answer = TestClient(api).get("/")
                found.append((answer.status_code, json.loads(answer.content)))
            except Exception as error:  # noqa: BLE001 - compared
                found.append((type(error).__name__, str(error)))
    return found


# what is understood


class Inner(Schema):
    name: Annotated[str, Field(max_length=20)]


class Outer(Schema):
    title: str
    in_print: bool = True
    extra: dict[str, Any] = Field({})
    author: Inner
    other: Inner | None = Field(None, validation_alias="author")
    tags: list[Inner] = Field([])


class Values(Schema):
    title: str = "none"
    extra: dict[str, Any] = Field({})
    author: Inner
    other: Inner | None = None
    tags: list[Inner] = Field([])


def understood_nodes(core: Any) -> list[Any]:
    return [node for node in nodes.every(core) if node["type"] in nodes.KEYS]


def test_an_unknown_option_is_left_to_ninja() -> None:
    """Whatever the kind of node it is on: a new version of pydantic may add one, that changes the value."""
    response = create_model("NinjaResponseSchema", __base__=Schema, response=(list[Values], ...))
    ways: list[tuple[Any, Callable[[], Any]]] = [
        (Outer, lambda: vars(schemas._of_model)["__wrapped__"](Outer, Book, True, False)),
        (response, lambda: vars(schemas.of_values)["__wrapped__"](response)),
        (Outer, lambda: vars(input_patch._direct)["__wrapped__"](Outer)),
    ]
    kinds = set()
    for number, (kind, prepared) in enumerate(ways):
        assert prepared() is not None
        for node in understood_nodes(kind.__pydantic_core_schema__):
            for holder in (node, node.get("config"), node.get("function")):
                if holder is None:
                    continue
                kinds.add(node["type"])
                holder["an_option_of_tomorrow"] = True
                try:
                    assert prepared() is None, (number, node["type"])
                finally:
                    del holder["an_option_of_tomorrow"]
    assert kinds >= {"model", "model-fields", "model-field", "function-wrap", "default", "nullable", "list", "str"}
    assert kinds >= {"definition-ref", "definitions", "dict", "any", "bool"}


@pytest.mark.parametrize("kind", sorted(nodes.KEYS))
def test_each_kind_says_what_it_understands(kind: str) -> None:
    known = dict.fromkeys(nodes.KEYS[kind] - {"config", "function"})
    nodes.understood({"type": kind, "metadata": {}, **known})
    unknown: list[dict[str, Any]] = [{"tomorrow": 1}, {"config": {"tomorrow": 1}}, {"serialization": {}}]
    for more in unknown:
        with pytest.raises(nodes.Left):
            nodes.understood({"type": kind, **more})
    with pytest.raises(nodes.Left):
        nodes.understood({"type": f"new-{kind}"})


# code sees objects


def seen(value: Any) -> str:
    """All that code could tell of a value."""
    if isinstance(value, list):
        return f"[{', '.join(map(seen, value))}]"
    return f"{type(value).__name__}({getattr(value, 'name', None)}, {callable(getattr(value, 'items', None))})"


class Plain(Schema):
    name: str


CODE: dict[str, dict[str, Any]] = {
    "computed": {"told": computed_field(return_type=str)(lambda self: seen(self.author) + seen(self.tags))},
    "field serializer": {"hide": field_serializer("author", "tags")(lambda self, value: seen(value))},
    "serializer that wraps": {
        "hide": field_serializer("author", "tags", mode="wrap")(lambda self, value, go: [seen(value), go(value)])
    },
    "model serializer": {"whole": model_serializer(lambda self: {"a": seen(self.author), "t": seen(self.tags)})},
    "validator with info": {
        "look": field_validator("tags")(classmethod(lambda cls, value, info: [Plain(name=seen(info.data["author"]))]))
    },
}


@pytest.mark.parametrize("nullable", [False, True], ids=["required", "optional"])
@pytest.mark.parametrize("depth", [0, 1], ids=["on it", "inside"])
@pytest.mark.parametrize("name", CODE)
def test_code_gets_objects_of_the_schemas(books: list[Book], name: str, depth: int, nullable: bool) -> None:
    code = CODE[name]
    author: Any = (Plain | None, None) if nullable else (Plain, ...)
    holder = type(
        "Holder",
        (Schema,),
        {
            "__module__": __name__,
            "__annotations__": {"title": str, "author": author[0], "tags": list[Plain]},
            **({"author": None} if nullable else {}),
            **code,
        },
    )
    kind: Any = holder
    if depth:
        kind = create_model("Shelf", __base__=Schema, name=(str, ...), book_set=(LIST[holder], ...))
    model: Any = Author if depth else Book
    order = "name" if depth else "title"
    for response, view in (
        (LIST[kind], lambda: model.objects.order_by(order)),
        (LIST[kind], lambda: list(model.objects.order_by(order))),
        (kind, lambda: model.objects.order_by(order)[2]),
    ):
        direct, expected, _ = both(response, view)
        assert expected[0] == 200, expected
        assert direct == expected


def test_what_a_serializer_hides_is_never_sent(books: list[Book]) -> None:
    hidden = PlainSerializer(lambda value: "hidden" if isinstance(value, Plain) else value)
    many = PlainSerializer(lambda value: len(value))
    kinds: list[Any] = [Annotated[Plain, hidden], Annotated[Plain | None, hidden], Annotated[Plain, hidden] | None]
    for kind in kinds:
        for default in (..., None):
            schema = create_model(
                "Hiding",
                __base__=Schema,
                author=(kind, default),
                tags=(Annotated[list[Plain] | None, many], default),
            )
            direct, expected, _ = both(LIST[schema], lambda: Book.objects.order_by("title"))
            assert direct == expected
            assert "Ann" not in str(direct)
            assert direct[1][0]["author"] == "hidden"


# any schema


class Generator:
    """Schemas for the models of the shelf, with some of all that pydantic has."""

    FIELDS: ClassVar[dict[Any, dict[str, Any]]] = {
        Author: {"name": str, "id": int},
        Tag: {"name": str, "id": int},
        Book: {"title": str, "in_print": bool, "extra": dict[str, Any], "added": datetime.datetime, "author_id": int},
    }
    RELATIONS: ClassVar[dict[Any, dict[str, Any]]] = {
        Author: {"book_set": (Book, True)},
        Tag: {"book_set": (Book, True)},
        Book: {"author": (Author, False), "tags": (Tag, True)},
    }
    OPTIONS: ClassVar[list[dict[str, Any]]] = [
        {"ser_json_temporal": "seconds"},
        {"ser_json_inf_nan": "strings"},
        {"validate_by_alias": False, "validate_by_name": True},
        {"validate_by_name": True},
        {"serialize_by_alias": True},
        {"str_to_upper": True},
        {"str_max_length": 5},
        {"extra": "allow"},
        {"extra": "forbid"},
        {"validate_default": True},
        {"coerce_numbers_to_str": True},
        {"frozen": True},
        {"revalidate_instances": "always"},
        {"polymorphic_serialization": True},
        {"strict": True},
        {"use_enum_values": True},
    ]

    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)
        self.made: dict[Any, list[Any]] = {}
        #: whether a value is known to be written in another way than ninja's
        self.has_formats = False

    def code(self, names: list[str]) -> dict[str, Any]:
        name = self.random.choice(names)

        def told(self: Any) -> str:
            return "; ".join(f"{one}={seen(getattr(self, one))}" for one in names)

        def after(self: Any) -> Any:
            assert type(self).__name__ == "Made"
            return self

        kinds: list[dict[str, Any]] = [
            {"told": computed_field(property(told))},
            {"shown": field_serializer(name)(lambda self, value: [seen(value), type(self).__name__])},
            {"shown": field_serializer(name, when_used="json")(lambda self, value: seen(value))},
            {"shown": field_serializer(name, mode="wrap")(lambda self, value, go: [go(value)])},
            {"whole": model_serializer(mode="wrap")(lambda self, go: {**go(self), "told": told(self)})},
            {"checked": field_validator(name)(classmethod(lambda cls, value: value))},
            {"checked": model_validator(mode="after")(after)},
            {"resolve_" + name: staticmethod(lambda value: None)},
        ]
        chosen = self.random.choice(kinds)
        self.has_formats |= chosen is kinds[2]  # for JSON
        return chosen

    def schema(self, model: Any, depth: int = 0) -> Any:
        known = self.made.setdefault((model, depth), [])
        if known and self.random.random() < 0.4:
            return self.random.choice(known)
        columns = self.FIELDS[model]
        fields: dict[str, Any] = {name: columns[name] for name in self.random.sample([*columns], 2)}
        for name, (target, many) in self.RELATIONS[model].items():
            if depth < 2 and self.random.random() < 0.6:
                inside = self.schema(target, depth + 1)
                fields[name] = LIST[inside] if many else inside
        body: dict[str, Any] = {"__module__": __name__, "__qualname__": "Made", "__annotations__": {}}
        for name, kind in fields.items():
            way = self.random.randrange(5)
            body["__annotations__"][name] = kind | None if way in (1, 2) else kind
            if way == 2:
                body[name] = None
            if way == 3:
                body["__annotations__"].pop(name)
                body["__annotations__"][f"{name}_"] = kind
                body[f"{name}_"] = Field(alias=name)
        self.has_formats |= "added" in fields
        names = [*body["__annotations__"]]
        if self.random.random() < 0.4:
            body |= self.code(names)
        if self.random.random() < 0.4:
            body["model_config"] = self.random.choice(self.OPTIONS)
        made = type("Made", (Schema,), body)
        known.append(made)
        return made


@pytest.mark.parametrize("seed", range(150))
def test_any_schema_has_the_answer_of_ninja(books: list[Book], seed: int) -> None:
    makes = Generator(seed)
    model = makes.random.choice([Author, Tag, Book])
    kind = makes.schema(model)
    options = makes.random.choice([{}, {}, {"by_alias": True}, {"exclude_none": True}, {"exclude_defaults": True}])
    page = create_model("Page", __base__=Schema, rows=(LIST[kind], ...), count=(int, 1))
    for response, view in (
        (LIST[kind], lambda: model.objects.order_by("pk")),
        (LIST[kind], lambda: list(model.objects.order_by("pk"))),
        (kind, lambda: model.objects.order_by("pk")[1]),
        (page, lambda: {"rows": model.objects.order_by("pk")}),
    ):
        direct, expected, alone = both(response, view, **options)
        assert direct[0] == expected[0] == alone[0]
        if direct[0] == 200:
            assert direct == expected
            assert makes.has_formats or direct == alone


# code runs once


@pytest.mark.parametrize("error", [AttributeError, ValueError, KeyError, RuntimeError])
@pytest.mark.parametrize("where", ["one", "list", "query", "dictionary", "stream"])
def test_what_fails_while_writing_is_not_written_again(books: list[Book], where: str, error: Any) -> None:
    ran: list[Any] = []

    class Failing(Schema):
        title: str

        @field_serializer("title")
        def fail(self, value: str) -> str:
            ran.append(value)
            raise error("no")

    ways: dict[str, tuple[Any, Callable[[], Any]]] = {
        "one": (Failing, lambda: books[0]),
        "list": (list[Failing], lambda: books),
        "query": (list[Failing], lambda: Book.objects.order_by("title")),
        "dictionary": (Failing, lambda: {"title": "Book 0"}),
        "stream": (JSONL[Failing], lambda: iter(books)),
    }
    response, view = ways[where]
    api = API()
    api.get("/", response=response)(lambda: view())
    with pytest.raises(Exception, match="no"):
        _ = TestClient(api).get("/").content
    assert ran == ["Book 0"]


@pytest.mark.parametrize("response", [dict, dict[str, Any], dict[str, list[int]], Any])
def test_a_generator_that_fails_is_not_an_empty_list(response: Any) -> None:
    def numbers() -> Iterator[int]:
        yield 1
        raise ValueError("the end")

    api = API()
    api.get("/", response=response)(lambda: {"a": numbers()})
    with pytest.raises(Exception, match="the end|valid list|list_type"):
        TestClient(api).get("/")


def test_a_generator_is_not_emptied_by_a_first_try() -> None:
    api = API()
    api.get("/", response=dict[str, list[int]])(lambda: {"a": (one for one in (1, 2))})
    assert TestClient(api).get("/").json() == {"a": [1, 2]}


# one meaning of JSON


class Told(Schema):
    title: str

    @field_serializer("title", when_used="json")
    def tell(self, value: str) -> str:
        return "json"


def _renamed(api: Any) -> None:
    """An API that puts something around each answer, on the instance."""
    usual = api.create_response
    api.create_response = lambda request, data, **more: usual(request, {"data": data}, **more)


@pytest.mark.parametrize("renderer", [None, MsgspecRenderer], ids=["pydantic", "msgspec"])
@pytest.mark.parametrize("where", ["one", "list", "query", "dictionary", "stream", "events"])
def test_a_serializer_for_json_runs_for_each_answer(books: list[Book], renderer: Any, where: str) -> None:
    ways: dict[str, tuple[Any, Callable[[], Any]]] = {
        "one": (Told, lambda: books[0]),
        "list": (list[Told], lambda: books),
        "query": (list[Told], lambda: Book.objects.order_by("title")),
        "dictionary": (Told, lambda: {"title": "a"}),
        "stream": (JSONL[Told], lambda: iter(books)),
        "events": (SSE[Told], lambda: iter(books)),
    }
    response, view = ways[where]
    for change in (None, _renamed):
        api = API(renderer=renderer()) if renderer else API()
        api.get("/", response=response)(lambda: view())
        if change:
            change(api)
        text = TestClient(api).get("/").content.decode()
        assert '"json"' in text
        assert "Book" not in text


def test_what_is_set_on_an_instance_counts(books: list[Book]) -> None:
    api = API()
    api.get("/", response=list[Plain])(lambda: Tag.objects.order_by("name"))
    assert TestClient(api).get("/").json()[0] == {"name": "a"}
    _renamed(api)
    assert TestClient(api).get("/").json()["data"][0] == {"name": "a"}
    for renderer in (API().renderer, MsgspecRenderer()):
        other = API(renderer=renderer)
        other.get("/", response=list[Plain])(lambda: Tag.objects.order_by("name"))
        renderer.render = lambda request, data, **more: "mine"  # type: ignore[method-assign]
        assert TestClient(other).get("/").content == b"mine"


# what is prepared


def test_a_schema_used_many_times_is_prepared_once(books: list[Book]) -> None:
    """Twice at each of 40 levels: writing it out at each use would never end."""
    kind: Any = create_model("Level", __base__=Schema, a=(int, 1))
    for _ in range(40):
        kind = create_model("Level", __base__=Schema, one=(kind | None, None), two=(kind | None, None))
    direct, expected, _ = both(kind, lambda: {"one": {"two": {}}})
    assert direct == expected

    class Named(Schema):
        name: str

    class Several(Schema):
        author: Named
        again: Named = Field(alias="author")
        tags: list[Named]

    planner = schemas._Planner(Several.__pydantic_core_schema__, False)
    planner.object(planner.top, Book, False)
    assert len(planner.made) == 2  # one for authors, one for tags
    assert both(list[Several], lambda: Book.objects.order_by("title"))[0][0] == 200


@pytest.mark.parametrize("renderer", [None, MsgspecRenderer], ids=["pydantic", "msgspec"])
def test_schemas_leave_the_memory(books: list[Book], renderer: Any) -> None:
    def used() -> Any:
        kind: Any = create_model("Short", __base__=Schema, title=(str, ...))
        api = API(renderer=renderer()) if renderer else API()
        api.get("/query", response=LIST[kind])(lambda: Book.objects.order_by("title"))
        api.get("/list", response=LIST[kind])(lambda: books)
        api.get("/values", response=LIST[kind])(lambda: [{"title": "a"}])
        for path in ("query", "list", "values"):
            assert TestClient(api).get(f"/{path}").status_code == 200
        kind.model_validate(books[0])
        return weakref.ref(kind)

    left = [used() for _ in range(20)]
    gc.collect()
    assert not [one for one in left if one() is not None]


# relations


def test_a_relation_loaded_by_rows_keeps_each_row(books: list[Book]) -> None:
    class Listed(Schema):
        title: str
        author: Plain | None

    with connection.constraint_checks_disabled():
        Book.objects.filter(title="Book 1").update(author_id=999)
        api = API()
        api.get("/", response=list[Listed])(lambda: Book.objects.order_by("title"))
        with CaptureQueriesContext(connection) as queries:
            answer = TestClient(api).get("/").json()
        Book.objects.filter(title="Book 1").update(author_id=books[0].author.pk)
    assert [one["title"] for one in answer] == [one.title for one in books]
    assert answer[1]["author"] is None
    assert len(queries) == 1


@pytest.mark.parametrize("view", ["changed", "known"])
def test_an_object_that_the_view_has_is_not_read_again(books: list[Book], view: str) -> None:
    class Listed(Schema):
        title: str
        author: Plain

    def ask() -> Any:
        author: Any = Author.objects.get(pk=books[0].author.pk)
        author.name = view
        return author.book_set.order_by("title")

    api = API()
    api.get("/", response=list[Listed])(ask)
    assert TestClient(api).get("/").json() == [{"title": "Book 0", "author": {"name": view}}]


def test_a_query_without_an_order_has_the_rows_of_django() -> None:
    """An index that has all that is asked would be read in its own order, in place of the table."""

    class Known(Schema):
        username: str

    for name in "zyxab":
        User.objects.create(username=name)
    for view in (
        User.objects.all,
        lambda: User.objects.all()[:2],
        lambda: User.objects.filter(username__gt="a")[:2],
        lambda: User.objects.order_by("is_staff")[:2],
    ):
        expected = [one.username for one in view()]
        api = API()
        api.get("/", response=list[Known])(view)
        assert [one["username"] for one in TestClient(api).get("/").json()] == expected


def test_the_columns_that_an_index_may_have() -> None:
    assert plans._steadied(User, {"username"}) == {"username", "password"}
    assert plans._steadied(User, {"username", "email"}) == {"username", "email"}
    assert plans._steadied(Tag, {"id"}) == {"id", "name"}

    @isolate_apps("tests.shelf")
    def made(**options: Any) -> Any:
        class Meta:
            app_label = "shelf"

        for name, value in options.items():
            setattr(Meta, name, value)
        fields: dict[str, Any] = {name: models.IntegerField() for name in "abc"}
        return type("Indexed", (models.Model,), {"__module__": __name__, "Meta": Meta, **fields})

    known: list[tuple[dict[str, Any], set[str]]] = [
        ({}, {"a", "b", "c"}),
        ({"indexes": [models.Index(fields=["-a"], include=["b"], name="x")]}, {"c"}),
        ({"constraints": [models.UniqueConstraint(fields=["a", "b"], name="x")]}, {"c"}),
        ({"unique_together": [("a", "c")]}, {"b"}),
        ({"indexes": [models.Index(models.F("a").desc(), name="x")]}, set()),
    ]
    for options, free in known:
        assert plans._steady(made(**options)) == free
        if not free:
            assert plans._steadied(made(**options), {"a"}) == {"id", "a", "b", "c"}


@pytest.mark.parametrize(
    ("asked", "is_settled"),
    [
        (lambda: Book.objects.order_by("pk"), True),
        (lambda: Book.objects.order_by("in_print", "-title"), True),
        (lambda: Book.objects.order_by("author_id", "id"), True),
        (Book.objects.all, False),
        (lambda: Book.objects.order_by("in_print"), False),
        (lambda: Book.objects.order_by("?"), False),
        (lambda: Book.objects.order_by("author__id"), False),
        (lambda: Book.objects.order_by("pk").extra(order_by=["in_print"]), False),
    ],
)
def test_an_order_that_gives_each_row_its_place(asked: Callable[[], Any], is_settled: bool) -> None:
    assert plans._is_settled(asked().query) is is_settled
