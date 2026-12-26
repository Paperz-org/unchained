"""What a request sends, checked without ninja's detour: the same values and the same errors."""

import json
from collections.abc import Iterator
from typing import Annotated, Any, Literal, cast

import pytest
from ninja.params.models import ParamModel
from ninja.schema import DjangoGetter
from pydantic import AliasPath, BaseModel, ConfigDict, Field, field_validator, model_validator

from tests.shelf.models import Author
from unchained import API, File, Form, Path, Query, Router, Schema, UploadedFile, _answering, _asking
from unchained._asking import _resolve
from unchained.testing import TestClient


class Tag(Schema):
    name: str


class Thing(Schema):
    name: str = Field(min_length=2)
    price: float = 1
    tags: list[Tag] = Field([])
    by_name: dict[str, Tag] = Field({})
    parent: "Thing | None" = None


class Simple(Schema):
    name: str
    config: int = 0
    tag: Tag | None = None


class Dotted(Schema):
    city: str = Field("nowhere", alias="address.city")
    items: int = 3


class Checked(Schema):
    low: int
    high: int

    @field_validator("low")
    @classmethod
    def positive(cls, low: int) -> int:
        if low < 0:
            raise ValueError("negative")
        return low

    @model_validator(mode="after")
    def in_order(self) -> "Checked":
        if self.low > self.high:
            raise ValueError("not in order")
        return self


class Before(Schema):
    name: str

    @model_validator(mode="before")
    @classmethod
    def first(cls, values: Any) -> Any:
        return {"name": type(values).__name__}


class Resolved(Schema):
    name: str

    @staticmethod
    def resolve_name(sent: Any) -> str:
        return str(sent["name"]).upper()


class Strict(Schema):
    model_config = ConfigDict(extra="forbid")
    name: str


class Deep(Schema):
    name: str = Field("none", validation_alias=AliasPath("a", "b"))


class Cat(Schema):
    kind: Literal["cat"]
    lives: int = 9


class Dog(Schema):
    kind: Literal["dog"]
    name: str = "rex"


class Optional(Schema):
    a: int = 0
    b: int = 0


class Plain(BaseModel):
    inside: Tag


BODIES: dict[str, tuple[Any, list[Any]]] = {
    "nested": (
        Thing,
        [
            {"name": "tea"},
            {"name": "tea", "price": "2.5", "tags": [{"name": "a"}], "by_name": {"x": {"name": "b"}}, "more": 1},
            {"name": "tea", "parent": {"name": "pot", "tags": [{"name": "c"}]}},
            {"name": "t", "price": "x", "tags": [{}, 1], "parent": {"name": 5}},
            {},
            [],
            None,
            "tea",
        ],
    ),
    "optional": (Simple, [{"name": "a", "tag": {"name": "b"}}, {"name": "a", "tag": None, "config": 2}, {"tag": 1}]),
    "many": (list[Simple], [[], [{"name": "a"}, {"name": "b", "config": "3"}], [{"name": "a"}, {}, 4], {"name": "a"}]),
    "dotted": (Dotted, [{}, {"address.city": "Lyon"}, {"address": {"city": "Lyon"}}, {"city": "Lyon", "items": 4}, 5]),
    "validators": (Checked, [{"low": 1, "high": 2}, {"low": 3, "high": 2}, {"low": -1, "high": 2}, {}]),
    "before": (Before, [{"name": "a"}, {}]),
    "resolver": (Resolved, [{"name": "a"}]),
    "strict": (Strict, [{"name": "a"}, {"name": "a", "more": 1}]),
    "path": (Deep, [{"a": {"b": "c"}}, {"a": 1}, {}]),
    "union": (Cat | Dog, [{"kind": "cat"}, {"kind": "dog", "name": "x"}, {"kind": "cow"}]),
    "unions of the same shape": (list[Optional | Simple], [[{"a": 1, "name": "x"}, {"name": "x"}, {}]]),
    "discriminated": (Annotated[Cat | Dog, Field(discriminator="kind")], [{"kind": "cat", "lives": 1}, {"kind": 1}]),
    "in a model of pydantic": (Plain, [{"inside": {"name": "a"}}, {"inside": {}}]),
    "any": (Any, [{"name": 1}, 3]),
}


@pytest.fixture(params=["direct", "ninja"])
def way(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "ninja":
        monkeypatch.setattr("unchained._asking._validator", lambda model: None)
    return str(request.param)


def _answers(kind: Any, bodies: list[Any], *, embed: bool) -> list[Any]:
    api = API(urls_namespace="asking")

    def view(sent: Any, other: Any = None) -> str:
        return repr(sent)

    view.__annotations__ = {"sent": kind, "return": str} | ({"other": Tag | None} if embed else {})
    if not embed:
        view.__defaults__ = None
        view = _alone(kind)
    api.post("/")(view)
    client: Any = TestClient(api)
    sent = [json.dumps({"sent": body} if embed else body) for body in bodies]
    found = [client.post("/", data=one, content_type="application/json") for one in [*sent, "{", ""]]
    return [(one.status_code, one.json()) for one in found]


def _alone(kind: Any) -> Any:
    def view(sent: Any) -> str:
        return repr(sent)

    view.__annotations__ = {"sent": kind, "return": str}
    return view


@pytest.mark.parametrize("embed", [False, True], ids=["alone", "with another"])
@pytest.mark.parametrize("name", BODIES)
def test_the_same_as_ninja(name: str, embed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if name == "any" and not embed:
        return  # ninja would look for it in the query
    direct = _answers(*BODIES[name], embed=embed)
    monkeypatch.setattr("unchained._asking._validator", lambda model: None)
    assert direct == _answers(*BODIES[name], embed=embed)


@pytest.fixture
def detours(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    seen: list[str] = []
    init = DjangoGetter.__init__

    def counted(self: Any, obj: Any, schema: Any, context: Any = None) -> None:
        seen.append(schema.__name__)
        init(self, obj, schema, context)

    monkeypatch.setattr(DjangoGetter, "__init__", counted)
    yield seen


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("nested", False),
        ("many", False),
        ("optional", False),
        ("dotted", False),
        ("validators", False),
        ("resolver", True),
        ("strict", True),
        ("path", True),
        ("before", True),
        ("union", True),
    ],
)
def test_the_detour_is_only_taken_when_needed(name: str, expected: bool, detours: list[str]) -> None:
    kind, bodies = BODIES[name]
    # the answer of the view is text: only what is sent has schemas
    _answers(kind, [bodies[1] if name == "many" else bodies[0]], embed=False)
    assert bool({*detours} - {"NinjaResponseSchema"}) is expected


def test_all_the_places(way: str) -> None:
    class Paged(Schema):
        page: int = 1
        tags: list[str] = Field([])

    class Note(Schema):
        text: str

    api = Router()

    @api.post("/{id}/{name}")
    def view(
        where: Annotated[Tag, Path()],
        id: int,
        paged: Annotated[Paged, Query()],
        note: Annotated[Note, Form()],
        file: Annotated[UploadedFile, File()],
    ) -> list[Any]:
        return [id, where.name, paged.model_dump(), note.text, file.name]

    from django.core.files.uploadedfile import SimpleUploadedFile

    client = TestClient(api)
    sent: Any = {"data": {"text": "hello"}, "FILES": {"file": SimpleUploadedFile("a.txt", b"a")}}
    assert client.post("/4/x?page=2&tags=a&tags=b", **sent).json() == [
        4,
        "x",
        {"page": 2, "tags": ["a", "b"]},
        "hello",
        "a.txt",
    ]
    wrong = client.post("/4/x?page=x", data={}, FILES={}).json()["detail"]
    assert [error["loc"] for error in wrong] == [
        ["query", "page"],
        ["form", "text"],
        ["file", "file"],
    ]


def test_it_is_in_place() -> None:
    assert vars(ParamModel)["resolve"].__func__ is _resolve


def test_a_schema_that_waits_for_another() -> None:
    class Waiting(Schema):
        later: "Later"  # type: ignore[name-defined]  # noqa: F821 - on purpose

    assert _asking._validator(Waiting) is None


@pytest.fixture
def older_pydantic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """One that cannot make a validator without ninja's code."""
    caches: list[Any] = [_asking._validator, _answering._direct]
    monkeypatch.setattr(_asking, "_CAN_REBUILD", False)
    for one in caches:
        one.cache_clear()
    yield
    for one in caches:
        one.cache_clear()


@pytest.mark.django_db
def test_with_an_older_pydantic(older_pydantic: None) -> None:
    api = API()

    @api.post("/")
    def view(thing: Simple) -> list[Tag]:
        return cast("list[Tag]", [Author.objects.create(name=thing.name)])

    assert TestClient(api).post("/", json={"name": "Ann"}).json() == [{"name": "Ann"}]
