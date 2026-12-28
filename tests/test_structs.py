"""Views that use `msgspec.Struct`: what they answer is what the same views answer with a Schema."""

import datetime
import json
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Annotated, Any, cast

import msgspec
import pytest
from django.db.models import QuerySet
from ninja.errors import ConfigError
from ninja.streaming import JSONL
from pydantic import Field

from tests.shelf.models import Author, Book, Tag
from unchained import API, Body, Depends, Form, Header, Query, Schema, Status, _structs, paginate
from unchained.renderers import MsgspecRenderer
from unchained.testing import TestClient

pytestmark = pytest.mark.django_db


class Named(msgspec.Struct):
    id: int
    name: str


class BookOut(msgspec.Struct):
    title: str
    author: Named
    tags: list[Named]
    in_print: bool


class NamedSchema(Schema):
    id: int
    name: str


class BookSchema(Schema):
    title: str
    author: NamedSchema
    tags: list[NamedSchema]
    in_print: bool


class ItemIn(msgspec.Struct):
    name: str
    price: float
    added: datetime.date | None = None
    tags: list[str] = []


class Limited(msgspec.Struct, rename="camel"):
    how_many: Annotated[int, msgspec.Meta(ge=1)]


class Tree(msgspec.Struct):
    name: str
    children: "list[Tree]" = []


class AuthorName(msgspec.Struct):
    name: str


class Optional(msgspec.Struct):
    author: AuthorName | None = None


class InATuple(msgspec.Struct):
    tags: tuple[Named, ...]


class Upper(msgspec.Struct):
    """Read by msgspec with the help of Python code."""

    title: str
    tags: list[Named]

    def __post_init__(self) -> None:
        self.title = self.title.upper()


@pytest.fixture
def books() -> list[Book]:
    author = Author.objects.create(name="Ann")
    tags = [Tag.objects.create(name=name) for name in ("a", "b")]
    made = [Book.objects.create(title=f"Book {number}", author=author) for number in range(3)]
    made[0].tags.set(tags)
    made[1].tags.set(tags[:1])
    return made


@pytest.fixture
def direct(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each answer was written by msgspec alone."""
    from unchained._patches import ARE_ON
    from unchained._patches.ninja import output

    if not ARE_ON:
        pytest.skip("msgspec never writes an answer alone")

    seen: list[bool] = []

    def write(model: Any, result: Any) -> bytes | None:
        content = _structs.write(model, result)
        seen.append(content is not None)
        return content

    monkeypatch.setattr(output, "write", write)
    return seen


def test_objects_of_django(books: list[Book], direct: list[bool]) -> None:
    api = API()

    def all_books() -> QuerySet[Book]:
        return Book.objects.select_related("author").prefetch_related("tags").order_by("title")

    @api.get("/struct")
    def struct() -> list[BookOut]:
        return all_books()  # type: ignore[return-value]

    @api.get("/schema")
    def schema() -> list[BookSchema]:
        return all_books()  # type: ignore[return-value]

    @api.get("/struct/one")
    def struct_one() -> BookOut:
        return Book.objects.get(title="Book 0")  # type: ignore[return-value]

    @api.get("/schema/one")
    def schema_one() -> BookSchema:
        return Book.objects.get(title="Book 0")  # type: ignore[return-value]

    client = TestClient(api)
    assert client.get("/struct").json() == client.get("/schema").json()
    assert len(client.get("/struct").json()[0]["tags"]) == 2
    assert client.get("/struct/one").json() == client.get("/schema/one").json()
    assert direct == [True, False, True, True, False]


def test_related_from_the_other_side(books: list[Book], direct: list[bool]) -> None:
    api = API()

    class Title(msgspec.Struct):
        title: str

    class Shelf(msgspec.Struct):
        name: str
        book_set: list[Title]

    @api.get("/author")
    def author() -> Shelf:
        return Author.objects.get()  # type: ignore[return-value]

    @api.get("/tag")
    def tag() -> Shelf:
        return Tag.objects.get(name="b")  # type: ignore[return-value]

    client = TestClient(api)
    assert len(client.get("/author").json()["book_set"]) == 3
    assert client.get("/tag").json() == {"name": "b", "book_set": [{"title": "Book 0"}]}
    assert direct == [True, True]


def test_no_more_queries_than_a_schema(books: list[Book], django_assert_num_queries: Any) -> None:
    api = API()

    @api.get("/books")
    def view() -> list[BookOut]:
        return Book.objects.select_related("author").prefetch_related("tags")  # type: ignore[return-value]

    with django_assert_num_queries(2):
        TestClient(api).get("/books")


def test_the_types_of_columns(books: list[Book]) -> None:
    api = API()

    class Typed(msgspec.Struct):
        id: uuid.UUID
        added: datetime.datetime
        extra: dict[str, Any]
        author_id: int

    @api.get("/typed")
    def typed() -> Typed:
        return books[0]  # type: ignore[return-value]

    answer = TestClient(api).get("/typed").json()
    assert uuid.UUID(answer["id"]) == books[0].id
    assert datetime.datetime.fromisoformat(answer["added"]) == books[0].added
    assert answer["extra"] == {}


def test_a_struct_with_code_is_read_too(books: list[Book], direct: list[bool]) -> None:
    api = API()

    @api.get("/upper")
    def upper() -> Upper:
        return books[1]  # type: ignore[return-value]

    tag = Tag.objects.get(name="a").pk
    assert TestClient(api).get("/upper").json() == {"title": "BOOK 1", "tags": [{"id": tag, "name": "a"}]}
    assert direct == [True]


def test_what_msgspec_does_not_read_alone(books: list[Book], direct: list[bool]) -> None:
    """Python code opens the objects: the answer is the same, more slowly."""
    api = API()

    class Tagged(msgspec.Struct, tag=True):
        tags: list[Named]

    @api.get("/tagged")
    def tagged() -> Tagged:
        return books[2]  # type: ignore[return-value]

    @api.get("/optional")
    def optional() -> Optional:
        return books[2]  # type: ignore[return-value]

    @api.get("/tuple")
    def in_a_tuple() -> InATuple:
        return books[1]  # type: ignore[return-value]

    client = TestClient(api)
    assert client.get("/tagged").json() == {"type": "Tagged", "tags": []}
    assert client.get("/optional").json() == {"author": {"name": "Ann"}}
    assert [tag["name"] for tag in client.get("/tuple").json()["tags"]] == ["a"]
    assert direct == [False, True, False]


def test_other_answers(direct: list[bool]) -> None:
    api = API()

    @api.get("/{kind}")
    def view(kind: str) -> list[Named]:
        rows = {"id": 1, "name": "a"}
        given: Any = {"structs": [Named(1, "a")], "dicts": [rows], "none": [], "mixed": [rows, Named(1, "a")]}[kind]
        return given  # type: ignore[no-any-return]

    client = TestClient(api)
    for kind, expected in {"structs": 1, "dicts": 1, "none": 0, "mixed": 2}.items():
        assert client.get(f"/{kind}").json() == [{"id": 1, "name": "a"}] * expected
    assert direct == [True, True, True, False]


def test_a_wrong_answer_is_an_error() -> None:
    api = API()

    @api.get("/wrong")
    def wrong() -> Named:
        return {"id": "x", "name": 1}  # type: ignore[return-value]

    with pytest.raises(Exception, match="Expected `int`, got `str`"):
        TestClient(api).get("/wrong")


def test_status_codes(books: list[Book]) -> None:
    api = API()

    class Problem(msgspec.Struct):
        why: str

    @api.get("/books/{title}", response={200: BookOut, 404: Problem})
    def view(title: str) -> Any:
        found = Book.objects.filter(title=title).first()
        return found if found else Status(404, Problem("unknown"))

    @api.post("/books", status_code=201)
    def create(given: Named) -> Named:
        return given

    client = TestClient(api)
    assert client.get("/books/Book 0").json()["author"]["name"] == "Ann"
    missing = client.get("/books/other")
    assert (missing.status_code, missing.json()) == (404, {"why": "unknown"})
    assert client.post("/books", json={"id": 1, "name": "a"}).status_code == 201


def body_api() -> API:
    api = API()

    @api.post("/one")
    def one(item: ItemIn) -> ItemIn:
        assert type(item) is ItemIn
        return item

    @api.post("/many")
    def many(items: list[ItemIn]) -> list[ItemIn]:
        return items

    @api.post("/optional")
    def optional(item: ItemIn | None = None) -> dict[str, Any]:
        return {"name": item and item.name}

    @api.post("/two")
    def two(item: ItemIn, other: Named) -> dict[str, Any]:
        return {"item": item.name, "other": other.name}

    @api.post("/limited")
    def limited(item: Limited) -> Limited:
        return item

    @api.post("/tree")
    def tree(tree: Tree) -> Tree:
        return tree

    @api.post("/described")
    def described(item: Annotated[ItemIn, Body(description="An item")]) -> ItemIn:
        return item

    return api


def test_bodies() -> None:
    client = TestClient(body_api())
    item = {"name": "Tea", "price": 2, "added": "2026-01-02", "tags": ["x"]}
    whole = {**item, "price": 2.0}
    assert client.post("/one", json=item).json() == whole
    assert client.post("/described", json=item).json() == whole
    assert client.post("/many", json=[item, item]).json() == [whole, whole]
    assert client.post("/optional").json() == {"name": None}
    assert client.post("/optional", json=item).json() == {"name": "Tea"}
    assert client.post("/two", json={"item": item, "other": {"id": 1, "name": "b"}}).json() == {
        "item": "Tea",
        "other": "b",
    }
    assert client.post("/limited", json={"howMany": 2}).json() == {"howMany": 2}
    tree = {"name": "a", "children": [{"name": "b", "children": []}]}
    assert client.post("/tree", json=tree).json() == tree


@pytest.mark.parametrize(
    ("path", "body", "where", "message"),
    [
        ("/one", {"name": 1, "price": 1}, ["body", "item", "name"], "Expected `str`, got `int`"),
        ("/one", {"name": "a"}, ["body", "item"], "Object missing required field `price`"),
        ("/many", [{"name": "a", "price": "1"}], ["body", "items", 0, "price"], "Expected `float`, got `str`"),
        ("/two", {"item": {"name": "a", "price": 1}, "other": 1}, ["body", "other"], "Expected `object`, got `int`"),
        ("/limited", {"howMany": 0}, ["body", "item", "howMany"], "Expected `int` >= 1"),
        ("/tree", {"name": "a", "children": [{}]}, ["body", "tree", "children", 0], "missing required field `name`"),
    ],
)
def test_wrong_bodies(path: str, body: Any, where: list[Any], message: str) -> None:
    answer = TestClient(body_api()).post(path, json=body)
    assert answer.status_code == 422
    [error] = answer.json()["detail"]
    assert error["loc"] == where
    assert message in error["msg"]


def test_what_is_not_json() -> None:
    client = TestClient(body_api())
    answer = client.post("/one", data=cast(Any, "{"), content_type="application/json")
    assert (answer.status_code, answer.json()) == (400, {"detail": "Cannot parse request body"})
    assert client.post("/one").status_code == 422


def test_dependencies() -> None:
    api = API()

    def total(items: list[ItemIn]) -> float:
        return sum(item.price for item in items)

    @api.post("/total")
    def view(total: Annotated[float, Depends(total)], items: list[ItemIn]) -> dict[str, float]:
        return {"total": total / len(items)}

    items = [{"name": "a", "price": 1}, {"name": "b", "price": 2}]
    assert TestClient(api).post("/total", json=items).json() == {"total": 1.5}


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_async_views(direct: list[bool]) -> None:
    from unchained.testing import TestAsyncClient

    api = API()

    @api.post("/tags")
    async def tags(given: Named) -> list[Named]:
        await Tag.objects.acreate(name=given.name)
        return Tag.objects.all()  # type: ignore[return-value]

    answer = await TestAsyncClient(api).post("/tags", json={"id": 1, "name": "new"})
    assert [tag["name"] for tag in answer.json()] == ["new"]
    assert direct == [True]


def test_pages(books: list[Book]) -> None:
    api = API()

    @api.get("/tags")
    @paginate
    def tags() -> list[Named]:
        return Tag.objects.order_by("name")  # type: ignore[return-value]

    answer = TestClient(api).get("/tags?limit=1").json()
    assert (answer["count"], [item["name"] for item in answer["items"]]) == (2, ["a"])


def test_streams() -> None:
    api = API()

    @api.get("/stream", response=JSONL[Named])
    def stream() -> Iterator[Named]:
        yield Named(1, "a")

    lines = TestClient(api).get("/stream").content
    assert json.loads(lines) == {"id": 1, "name": "a"}


def test_the_documentation() -> None:
    api = body_api()

    class Mixed(Schema):
        name: str

    @api.get("/mixed", response={200: list[BookOut], 404: Mixed})
    def mixed() -> Any: ...

    schema = json.loads(json.dumps(api.get_openapi_schema(path_prefix="api/"), default=str))
    parts = schema["components"]["schemas"]
    assert set(parts) == {"ItemIn", "Named", "Limited", "Tree", "BookOut", "Mixed"}
    assert parts["ItemIn"]["required"] == ["name", "price"]
    assert parts["Limited"]["properties"]["howMany"] == {"type": "integer", "minimum": 1}
    assert parts["Tree"]["properties"]["children"]["items"] == {"$ref": "#/components/schemas/Tree"}
    assert parts["BookOut"]["properties"]["author"] == {"$ref": "#/components/schemas/Named"}

    def content(path: str, where: str) -> Any:
        [found] = schema["paths"][f"/api{path}"].values()
        inside = found["requestBody"] if where == "body" else found["responses"][where]
        return inside["content"]["application/json"]["schema"]

    assert content("/one", "body")["$ref"] == "#/components/schemas/ItemIn"
    assert content("/many", "body")["items"] == {"$ref": "#/components/schemas/ItemIn"}
    assert content("/mixed", "200")["items"] == {"$ref": "#/components/schemas/BookOut"}

    def refs(node: Any) -> Iterator[str]:
        if isinstance(node, dict):
            yield from [node["$ref"]] if "$ref" in node else []
            node = [*node.values()]
        if isinstance(node, list):
            for one in node:
                yield from refs(one)

    assert {ref.rpartition("/")[2] for ref in refs(schema)} <= set(parts)


@pytest.mark.parametrize("source", [Query(...), Form(...), Header()])
def test_only_json(source: Any) -> None:
    api = API()
    with pytest.raises(ConfigError, match="a msgspec struct is for JSON"):

        @api.post("/wrong")
        def wrong(item: Annotated[ItemIn, source]) -> None: ...


def test_options_of_a_schema() -> None:
    api = API()
    with pytest.raises(ConfigError, match="omit_defaults"):

        @api.get("/wrong", exclude_none=True)
        def wrong() -> ItemIn:
            return ItemIn("a", 1)


def test_a_struct_with_a_schema_inside_is_refused() -> None:
    class Odd(msgspec.Struct):
        inside: NamedSchema

    api = API()
    with pytest.raises(TypeError, match="NamedSchema"):

        @api.get("/wrong")
        def wrong() -> Odd:
            return Odd(NamedSchema(id=1, name="a"))


def test_the_renderer(books: list[Book]) -> None:
    api = API(renderer=MsgspecRenderer())
    moment = datetime.datetime(2026, 1, 1, 1, 1, 1, 123456, tzinfo=datetime.UTC)

    @api.get("/plain")
    def plain() -> Any:
        return {"at": moment, "price": Decimal("1.50"), "one": Named(1, "a"), "schema": NamedSchema(id=1, name="b")}

    @api.get("/books")
    def view() -> list[BookSchema]:
        return Book.objects.order_by("title")  # type: ignore[return-value]

    client = TestClient(api)
    assert client.get("/plain").json() == {
        "at": "2026-01-01T01:01:01.123456Z",
        "price": "1.50",
        "one": {"id": 1, "name": "a"},
        "schema": {"id": 1, "name": "b"},
    }
    assert client.get("/books").json()[2]["title"] == "Book 2"


@pytest.mark.patches
def test_msgspec_writes_everything_once_chosen() -> None:
    """Answers with a schema, without one, and streams: a duration tells who wrote it."""
    hour = datetime.timedelta(hours=1)

    class Lasting(Schema):
        lasts: datetime.timedelta
        more: dict[str, Any] | None = None

    def stream() -> Any:
        yield {"lasts": hour}

    kinds: list[tuple[Any, Callable[[], Any]]] = [
        (Any, lambda: {"lasts": hour, "more": None}),
        (dict[str, Any], lambda: {"lasts": hour, "more": None}),
        (Lasting, lambda: {"lasts": hour}),
        (Lasting, lambda: Lasting(lasts=hour)),
        (JSONL[Lasting], stream),
    ]
    for renderer, written in ((None, "PT1H"), (MsgspecRenderer(), "PT3600S")):
        api = API(renderer=renderer) if renderer else API()
        for number, (response, view) in enumerate(kinds):
            api.get(f"/{number}", response=response)(view)
        client = TestClient(api)
        for number in range(len(kinds)):
            assert json.loads(client.get(f"/{number}").content) == {"lasts": written, "more": None}, number


def test_the_options_of_a_route_with_msgspec() -> None:
    class Kept(Schema):
        name: str | None = Field(None, serialization_alias="called")
        more: dict[str, Any] = Field({})

    api = API(renderer=MsgspecRenderer())
    api.get("/schema", response=Kept, exclude_none=True)(lambda: {"more": {"a": 1}})
    api.get("/inside", response=dict[str, Any], by_alias=True)(lambda: {"one": Kept(name="a", more={})})
    client = TestClient(api)
    assert client.get("/schema").json() == {"more": {"a": 1}}
    assert client.get("/inside").json() == {"one": {"called": "a", "more": {}}}


def test_msgspec_is_optional() -> None:
    code = """
import sys
sys.modules["msgspec"] = None
from django.conf import settings
settings.configure()
import django
django.setup()
from unchained import API, Schema
from unchained.testing import TestClient
class Item(Schema):
    name: str
api = API()
@api.post("/")
def view(item: Item) -> Item:
    return item
assert TestClient(api).post("/", json={"name": "a"}).json() == {"name": "a"}
"""
    subprocess.run([sys.executable, "-c", code], check=True)
