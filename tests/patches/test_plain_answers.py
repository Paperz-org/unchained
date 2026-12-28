"""Answers and streams made of dictionaries and schemas: as ninja gives them, without its code around each."""

import asyncio
import datetime
import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

import msgspec
import pytest
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from ninja.streaming import JSONL, SSE
from ninja.testing import TestAsyncClient
from pydantic import ConfigDict, Field, computed_field, field_serializer, field_validator

from tests.shelf.models import Author, Book, Scan
from unchained import API, Schema, paginate
from unchained._patches.ninja import output
from unchained.renderers import MsgspecRenderer
from unchained.testing import TestClient

pytestmark = [pytest.mark.django_db, pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")]


class Item(Schema):
    id: int
    name: str = "none"


class Typed(Schema):
    at: datetime.datetime
    price: Decimal
    key: UUID
    day: datetime.date | None = None


class Renamed(Schema):
    model_config = ConfigDict(populate_by_name=True)
    name: str = Field(alias="fullName")
    size: int = Field(3, validation_alias="len", serialization_alias="length")


class Deep(Schema):
    one: Item
    many: list[Item] = Field([])
    maybe: Item | None = None
    extra: dict[str, Any] = Field({})
    names: list[str] = Field([])


class Written(Schema):
    name: str

    @field_serializer("name")
    def louder(self, name: str) -> str:
        return name.upper()

    @computed_field
    def size(self) -> int:
        return len(self.name)


class Checked(Schema):
    name: Annotated[str, Field(max_length=5)]

    @field_validator("name")
    @classmethod
    def louder(cls, name: str) -> str:
        return f"{name}!"


class Resolved(Schema):
    name: str

    @staticmethod
    def resolve_name(given: Any) -> str:
        return "resolved"


class Path(Schema):
    name: str = Field("none", alias="author.name")


class Method(Schema):
    model_config = ConfigDict(populate_by_name=True)
    name: str = Field("none", alias="title")

    def title(self) -> str:
        return "from the method"


class Anything(Schema):
    value: Any


class Tree(Schema):
    name: str
    inside: "list[Tree]" = Field([])


class More(Item):
    secret: str = "hidden"


class Other(Schema):
    id: int


NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=datetime.UTC)
TYPED = {"at": NOW, "price": Decimal("9.90"), "key": UUID(int=7), "day": NOW.date()}
#: what is declared, what is returned, and whether it is read here
PLAIN: list[tuple[Any, Callable[[], Any], bool]] = [
    (Item, lambda: {"id": 1, "name": "é \u2028"}, True),
    (Item, lambda: {"id": "1", "other": object()}, True),
    (list[Item], lambda: [{"id": 1}, {"id": 2, "name": "b"}], True),
    (list[Item], list, True),
    (list[Item], lambda: [Item(id=1), {"id": 2}], True),
    (list[Item], lambda: [More(id=1, name="a"), Item(id=3)], True),
    (list[Typed], lambda: [TYPED, Typed.model_validate({**TYPED, "day": None})], True),
    (
        list[Renamed],
        lambda: [{"fullName": "a", "len": 1}, {"name": "b", "size": 2}, Renamed.model_validate({"name": "c"})],
        True,
    ),
    (Deep, lambda: {"one": {"id": 1}}, True),
    (Deep, lambda: {"one": Item(id=1), "many": [{"id": 2}, Item(id=3)], "maybe": None, "extra": {"a": [1]}}, True),
    (list[Written], lambda: [{"name": "a"}, Written(name="b")], True),
    (list[Checked], lambda: [{"name": "a"}, Checked(name="b")], True),
    (dict[str, int], lambda: {"a": 1}, True),
    # what ninja's code is for
    (Item, lambda: {"id": lambda: 4, "name": "called"}, False),
    (Deep, lambda: {"one": {"id": 1}, "many": ({"id": one} for one in range(3))}, False),
    (Deep, lambda: {"one": {"id": 1}, "names": ("a", "b")}, False),
    (Deep, lambda: {"one": {"id": 1}, "many": Author.objects.all()}, False),
    (Deep, lambda: {"one": {"id": 1}, "many": Author.objects}, False),
    (Deep, lambda: {"one": Author.objects.get()}, False),
    (Deep, lambda: {"one": Other(id=1)}, False),
    (Item, lambda: {"id": 1, "name": Scan(image="a.png").image}, False),
    (list[Resolved], lambda: [{"name": "a"}], False),
    (list[Path], lambda: [{"author.name": "a"}, {}], False),
    (list[Method], lambda: [{"title": "a"}, Method.model_validate({"name": "b"})], False),
    (Anything, lambda: {"value": lambda: "called"}, False),
    (Tree, lambda: {"name": "a", "inside": [{"name": "b"}]}, False),
    (list[Item], lambda: ({"id": one} for one in range(3)), False),
    (tuple[Item, ...], lambda: ({"id": 1},), False),
]
OPTIONS: list[dict[str, Any]] = [
    {},
    {"by_alias": True},
    {"exclude_unset": True},
    {"exclude_defaults": True},
    {"exclude_none": True},
]


@pytest.fixture(autouse=True)
def author() -> Author:
    return Author.objects.create(name="Ann")


@pytest.fixture
def left(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """What is left to ninja."""
    found: list[Any] = []
    by_ninja = output._by_ninja

    def counted(model: Any) -> Any:
        found.append(model)
        return by_ninja(model)

    monkeypatch.setattr(output, "_by_ninja", counted)
    yield found


def asked(api: API, path: str = "/") -> Any:
    try:
        answer = TestClient(api).get(path)
    except Exception as error:  # noqa: BLE001 - compared
        return type(error), str(error)
    return answer.status_code, answer.content, answer["Content-Type"]


def both(api: API, left: list[Any], path: str = "/") -> tuple[Any, bool]:
    """The answer, once it is that of ninja, and whether ninja was left out."""
    left.clear()
    found, is_direct = asked(api, path), not left
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(output, "_read", lambda *_: None)
        expected = asked(api, path)
    if found[0] == 200 and "stream" not in found[2] and "jsonl" not in found[2]:
        found, expected = ((one[0], json.loads(one[1]), one[2]) for one in (found, expected))
    assert found == expected
    return found, is_direct


@pytest.mark.parametrize("options", OPTIONS, ids=str)
@pytest.mark.parametrize("case", range(len(PLAIN)))
def test_the_same_as_ninja(left: list[Any], case: int, options: dict[str, Any]) -> None:
    response, make, is_direct = PLAIN[case]
    api = API()
    api.get("/", response=response, **options)(lambda: make())
    assert both(api, left)[1] == is_direct


@pytest.mark.parametrize("wrong", [{"id": "x"}, {}, {"id": 1, "name": None}, {"id": None}])
def test_a_wrong_value_has_the_error_of_ninja(left: list[Any], wrong: Any) -> None:
    api = API()
    api.get("/", response=list[Item])(lambda: [wrong])
    (kind, text), _ = both(api, left)
    assert kind.__name__ == "ValidationError"
    assert "NinjaResponseSchema" in text


def test_an_object_that_was_never_checked(left: list[Any]) -> None:
    api = API()
    api.get("/", response=list[Item])(lambda: [Item.model_construct(id="7", name="a"), Item.model_construct(id=8)])
    api.get("/wrong", response=list[Item])(lambda: [Item.model_construct(id="x", name="a")])
    found, is_direct = both(api, left)
    assert is_direct
    assert found[1] == [{"id": 7, "name": "a"}, {"id": 8, "name": "none"}]
    assert both(api, left, "/wrong")[0][0].__name__ == "ValidationError"


@pytest.mark.parametrize("options", OPTIONS, ids=str)
@pytest.mark.parametrize("kind", [JSONL, SSE])
@pytest.mark.parametrize("case", [one for one, (kind, *_) in enumerate(PLAIN) if isinstance(kind, type)])
def test_streams(left: list[Any], case: int, kind: Any, options: dict[str, Any]) -> None:
    item, make, is_direct = PLAIN[case]
    api = API()

    @api.get("/", response=kind[item], **options)
    def view(request: HttpRequest) -> Any:
        yield make()
        yield make()

    found, was_direct = both(api, left)
    assert found[0] == 200
    assert found[1].count(b"\n") == (2 if kind is JSONL else 4)
    assert was_direct == is_direct


def test_a_stream_of_objects(left: list[Any], author: Author) -> None:
    class Named(Schema):
        name: str

    class Titled(Schema):
        title: str
        author: Named

    api = API()
    Book.objects.create(title="é", author=author)

    @api.get("/", response=JSONL[Titled])
    def view(request: HttpRequest) -> Any:
        yield from Book.objects.select_related("author")

    found, is_direct = both(api, left)
    assert is_direct
    assert found[1] == '{"title":"é","author":{"name":"Ann"}}\n'.encode()


def test_a_stream_that_fails(left: list[Any]) -> None:
    api = API()

    @api.get("/", response=JSONL[Item])
    def view(request: HttpRequest) -> Any:
        yield {"id": 1}
        yield {"id": "x"}

    assert both(api, left)[0][0].__name__ == "ValidationError"


def test_pages_of_dictionaries(left: list[Any]) -> None:
    api = API()

    @api.get("/", response=list[Item])
    @paginate
    def view(request: HttpRequest) -> Any:
        return [{"id": one} for one in range(5)]

    found, is_direct = both(api, left, "/?limit=2&offset=1")
    assert is_direct
    assert found[1] == {"items": [{"id": 1, "name": "none"}, {"id": 2, "name": "none"}], "count": 5}


class Held(msgspec.Struct):
    name: str = "none"


@pytest.mark.parametrize("response", [Item, list[Item], dict, Any, Held], ids=str)
@pytest.mark.parametrize("renderer", [None, MsgspecRenderer()], ids=["pydantic", "msgspec"])
def test_a_view_may_answer_by_itself(response: Any, renderer: Any) -> None:
    """A redirect, or a status with its body, whatever the route declares."""
    api = API(renderer=renderer) if renderer else API()
    declared = {200: response, 403: dict[str, str]}
    api.get("/there", response=declared)(lambda: HttpResponseRedirect("/login"))
    api.get("/raw", response=response)(lambda: HttpResponse("raw", status=202))
    api.get("/refused", response=declared)(lambda: (403, {"detail": "no"}))

    @api.get("/async", response=response)
    async def view(request: HttpRequest) -> Any:
        return HttpResponse("raw", status=202)

    client = TestClient(api)
    there = client.get("/there")
    assert (there.status_code, there["Location"]) == (302, "/login")
    for raw in (client.get("/raw"), asyncio.run(TestAsyncClient(api).get("/async"))):
        assert (raw.status_code, raw.content) == (202, b"raw")
    with pytest.warns(DeprecationWarning):
        refused = client.get("/refused")
    assert (refused.status_code, refused.json()) == (403, {"detail": "no"})
