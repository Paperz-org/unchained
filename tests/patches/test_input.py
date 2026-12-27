"""What a request sends, checked without ninja's detour: the same values and the same errors."""

import json
import random
import re
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from inspect import Parameter, Signature
from typing import Annotated, Any, ClassVar, Literal, cast
from urllib.parse import parse_qsl
from uuid import UUID

import pytest
from django.http import HttpRequest, QueryDict
from ninja.operation import Operation
from ninja.params.models import BodyModel, HeaderModel, ParamModel
from ninja.parser import Parser
from ninja.schema import DjangoGetter
from pydantic import AliasPath, BaseModel, ConfigDict, Field, field_validator, model_validator

from tests.shelf.models import Author
from unchained import API, Body, File, Form, Header, Path, Query, Router, Schema, UploadedFile
from unchained._answers import schemas
from unchained._patches.django import http as http_patch
from unchained._patches.ninja import input as input_patch
from unchained._patches.ninja.input import _resolve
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


def by_ninja(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_validator", "_body", "_places"):
        monkeypatch.setattr(input_patch, name, lambda model: None)


@pytest.fixture(params=["direct", "ninja"])
def way(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "ninja":
        by_ninja(monkeypatch)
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
    by_ninja(monkeypatch)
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

    assert input_patch._validator(Waiting) is None


@pytest.fixture
def older_pydantic(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """One that cannot make a validator without ninja's code."""
    caches: list[Any] = [input_patch._validator, input_patch._body, schemas._of_model]
    monkeypatch.setattr(input_patch, "_CAN_REBUILD", False)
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


class Color(Enum):
    RED = "a"
    ONE = 1


class Point(Schema):
    x: int
    y: float = 1.0
    z: Any = None


class Forbidding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: int


class Allowing(BaseModel):
    model_config = ConfigDict(extra="allow")
    x: int


class Hooked(BaseModel):
    x: list[Any]
    seen: Any = None

    @field_validator("x", mode="before")
    @classmethod
    def before(cls, x: Any) -> Any:
        return [type(x).__name__, x]

    @model_validator(mode="after")
    def after(self) -> "Hooked":
        self.seen = repr(self.x)
        return self


NUMBERS = [
    "0",
    "-0",
    "1",
    "-1",
    "1.0",
    "1.5",
    "-0.0",
    "1e3",
    "1E3",
    "1e400",
    "-1e400",
    "1e-400",
    "NaN",
    "Infinity",
    "-Infinity",
    "nan",
    "inf",
    "01",
    "+1",
    "1.",
    ".5",
    "-",
    "1e",
    "9007199254740993",
    "9223372036854775807",
    "9223372036854775808",
    "-9223372036854775809",
    "123456789012345678901234567890",
    "0.1",
    "1.10",
    "0.1234567890123456789012",
    "3.0000000000000001",
    "1700000000",
    "1700000000000",
    "1700000000.123456",
    "2.5e-324",
    "1.7976931348623157e308",
    "1.7976931348623159e308",
    "86399",
    "86400",
]
TEXTS = re.split(
    r"\|\s+\|",
    r"""
|| ||" "| |"a"| |"1"| |" 1 "| |"1.0"| |"1_000"| |"true"| |"on"| |"nan"| |"Infinity"| |"2026-01-02"| |"2026-01-02T03:04:05"|
|"2026-01-02T03:04:05Z"| |"2026-01-02 03:04:05.123456789+02:00"| |"03:04"| |"P1DT2H"| |"1 day"| |"\u00e9"| |"é"|
|"12345678-1234-5678-1234-567812345678"| |"\ud800"| |"\ud83d\ude00"| |"\u0000"| |"\x"| |"\/"| |"1700000000"| |""|
|null| |true| |false| |True| |[]| |[1]| |[1,]| |[1 2]| |["a","b"]| |[[1]]| |{}| |{"a":1}| |{"a":1,"a":2}| |{"x":1}|
|{"x":1,"x":2}| |{"x":1,"z":{"k":1,"j":2,"k":3}}| |{"x":"1","y":2}| |{"x":1,"w":3}| |{"1":1}| |{"a":1,}| |{a:1}|
|{"x":[1,{"b":2.0}]}| |{"x":[1],"w":[1,1]}| |'a'| |1 2| |[1]x|
""".strip().strip("|"),
)
#: a number of the usual kind is wrong here: too long, too large
LONG = [
    "1" * 309,
    "1" * 4299,
    "1" * 4301,
    "[" * 150 + "]" * 150,
    "[" * 250 + "]" * 250,
    '"a\nb"',
    '"a\tb"',
    "\t1\n",
    "\x0b1",
]
RAW = [text.encode() for text in [*NUMBERS, *TEXTS, *LONG]] + [
    *(b"\xef\xbb\xbf1", b"\xff", b'"\xff"', b"1\x00", b"\x00", b"\xc2\xa01"),
    *("1".encode("utf-16"), '"a"'.encode("utf-16-le"), '"a"'.encode("utf-32")),
]
READ: dict[str, tuple[Any, bool]] = {
    **{kind.__name__: (kind, True) for kind in (str, int, float, bool, bytes, datetime, date, time, timedelta, UUID)},
    **{kind.__name__: (kind, True) for kind in (Color, Point, Forbidding, Allowing, Hooked)},
    "any": (Any, True),
    "nullable": (int | None, True),
    "list": (list[int], True),
    "points": (list[Point], True),
    "tuple": (tuple[int, ...], True),
    "set": (set[int], True),
    "dict": (dict[str, Any], True),
    "dict of numbers": (dict[int, int], True),
    "literal": (Literal[1, "a", True], True),
    "limits": (Annotated[float, Field(ge=0, lt=1000)], True),
    "short": (Annotated[str, Field(max_length=2, pattern="^[a-z]*$")], True),
    "decimal": (Decimal, False),
    "union": (int | str, False),
    "strict": (Annotated[int, Field(strict=True)], False),
}


@pytest.mark.parametrize("embed", [False, True], ids=["alone", "with another"])
@pytest.mark.parametrize("name", READ)
def test_a_body_is_read_as_json_does(name: str, embed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    kind, is_direct = READ[name]
    api = API(urls_namespace="reading")
    other = {"other": Annotated[int, Body()]} if embed else {}

    def view(**sent: Any) -> str:
        return repr(sent)

    vars(view)["__signature__"] = Signature(
        [
            Parameter(one, Parameter.KEYWORD_ONLY, annotation=annotation)
            for one, annotation in {"sent": Annotated[kind, Body()], **other}.items()
        ],
        return_annotation=str,
    )
    api.post("/")(view)
    client: Any = TestClient(api)
    bodies = [b'{"other": 1, "sent": ' + raw + b"}" for raw in RAW] if embed else RAW
    read: list[Any] = []
    usual = input_patch._read

    def followed(*asked: Any) -> Any:
        read.append(usual(*asked))
        return read[-1]

    monkeypatch.setattr(input_patch, "_read", followed)

    def answers() -> list[Any]:
        found = [client.post("/", data=body, content_type="application/json") for body in bodies]
        return [(one.status_code, one.json()) for one in found]

    direct = answers()
    assert any(one is not None for one in read) is is_direct
    by_ninja(monkeypatch)
    assert direct == answers()


def test_random_numbers_are_the_same() -> None:
    chance = random.Random(1)

    class Sent(BodyModel):
        many: list[float]
        some: Any

    how: Any = input_patch._body(Sent)
    for _ in range(200):
        texts = [
            f"{chance.choice(['', '-'])}{chance.randint(0, 10 ** chance.randint(0, 20))}"
            f".{chance.randint(0, 10 ** chance.randint(1, 22))}e{chance.randint(-330, 280)}"
            for _ in range(50)
        ]
        text = f"[{', '.join(texts)}]"
        read = how.read(f'{{"many": {text}, "some": {text}}}'.encode())
        assert repr(read.many) == repr(read.some) == repr(json.loads(text))


def test_a_parser_of_ones_own_reads_the_body() -> None:
    class Own(Parser):
        def parse_body(self, request: Any) -> Any:
            return {"name": "own"}

    def view(tag: Tag) -> str:
        return tag.name

    for parser, expected in ((Own(), "own"), (Parser(), "sent")):
        api = API(urls_namespace="own", parser=parser)
        api.post("/")(view)
        assert TestClient(api).post("/", json={"name": "sent"}).json() == expected


def test_what_json_would_change_is_not_read_directly() -> None:
    options: list[Any] = [{"strict": True}, {"coerce_numbers_to_str": True}, {"val_json_bytes": "base64"}]
    for option in options:

        class Sent(BodyModel):
            model_config = option
            name: str

        assert input_patch._body(Sent) is None

    class Usual(BodyModel):
        name: str

    assert input_patch._body(Usual) is not None

    class Informed(BodyModel):
        name: str

        @field_validator("name")
        @classmethod
        def check(cls, name: str, info: Any) -> str:
            return f"{name} {info.mode}"

    assert input_patch._body(Informed) is None


def test_query_parameters_are_added_as_django_does() -> None:
    class Own(QueryDict):
        def setlistdefault(self, key: Any, default_list: Any = None) -> Any:
            return super().setlistdefault(f"own {key}", default_list)

    for kind, asked in ((QueryDict, "a=1&b=2&a=&c=%C3%A9"), (Own, "a=1"), (QueryDict, "")):
        ours = kind(asked, mutable=True)
        django = kind("", mutable=True)
        for key, value in parse_qsl(asked, keep_blank_values=True):
            http_patch._appendlist(django, key, value)
        assert (type(ours), dict(ours.lists())) == (type(django), dict(django.lists()))
    ours = QueryDict("a=1", mutable=True)
    ours.appendlist(b"a", b"2")
    assert ours.getlist("a") == ["1", "2"]
    with pytest.raises(AttributeError, match="immutable"):
        QueryDict("a=1").appendlist("a", "2")


def test_parameters_that_are_not_sent() -> None:
    api = API(urls_namespace="sent")

    @api.get("/{id}")
    def view(id: int, q: str, limit: int = 10, tags: Annotated[list[str], Query()] = [], more: str | None = "x") -> Any:  # noqa: B006
        return [id, q, limit, tags, more]

    client: Any = TestClient(api)
    assert client.get("/1?q=a").json() == [1, "a", 10, [], "x"]
    assert client.get("/1?q=&limit=2&tags=a&tags=b&more=&other=1").json() == [1, "", 2, ["a", "b"], ""]
    assert [error["loc"] for error in client.get("/x?limit=a").json()["detail"]] == [
        ["path", "id"],
        ["query", "q"],
        ["query", "limit"],
    ]


def _both_ways(kind: Any, request: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    """What a view is given, by unchained then by ninja."""
    seen: list[Any] = []

    def view(**sent: Any) -> str:
        seen.append(sent)
        return ""

    parameters = [Parameter(name, Parameter.KEYWORD_ONLY, annotation=one) for name, one in kind.items()]
    vars(view)["__signature__"] = Signature(parameters, return_annotation=str)
    answers = []
    for ninja in (False, True):
        with monkeypatch.context() as patched:
            if ninja:
                by_ninja(patched)
                patched.setattr(HeaderModel, "get_request_data", classmethod(input_patch._headers))
            api = API(urls_namespace="both")
            api.post("/")(view)
            answers.append(request(TestClient(api)).content)
    return (answers[0], seen[: len(seen) // 2]), (answers[1], seen[len(seen) // 2 :])


class Inner(Schema):
    size: int = 1


class Search(Schema):
    q: str
    tags: list[str] = Field([])
    inner: Inner | None = None


class Also(Schema):
    page: int = 1


@pytest.mark.parametrize("sent", ["", "q=a", "q=a&size=3", "page=2", "q=a&tags=b&tags=c&page=x", "page=2&limit=4&q="])
def test_parameters_in_objects(sent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = {
        "search": Annotated[Search | None, Query()],
        "also": Annotated[Also, Query()],
        "limit": Annotated[int | None, Query()],
    }
    ours, ninjas = _both_ways(kinds, lambda client: client.post(f"/?{sent}"), monkeypatch)
    assert ours == ninjas


@pytest.mark.parametrize(
    "sent", [{}, {"X-Token": "a", "X-Other": "b"}, {"x-token": "é", "CONTENT-TYPE": "text/plain"}, {"X_Token": "a"}]
)
def test_headers_are_read_where_django_keeps_them(sent: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    kinds = {
        "x_token": Annotated[str | None, Header()],
        "content_type": Annotated[str | None, Header()],
        "x_other": Annotated[str, Header()],
    }
    ours, ninjas = _both_ways(kinds, lambda client: client.post("/", headers=sent), monkeypatch)
    assert ours == ninjas


def test_only_the_headers_that_are_declared_are_read() -> None:
    class Sent(HeaderModel):
        __ninja_flatten_map__: ClassVar[Any] = {  # type: ignore[misc]
            "x-token": ("token",),
            "content-length": ("size",),
            "x_other": ("other",),
        }

    request = HttpRequest()
    request.META = {"HTTP_X_TOKEN": "a", "CONTENT_LENGTH": "3", "HTTP_X_OTHER": "b", "HTTP_X_MORE": "c"}
    found = Sent.get_request_data(request, cast("Any", None), {})
    assert "headers" not in vars(request)
    assert found == {"x-token": "a", "content-length": "3", "x_other": "b"}
    assert found == input_patch._headers(Sent, request, None, {})
    assert Sent.get_request_data(request, cast("Any", None), {}) == found  # now that Django made its own object

    class Own(HttpRequest):
        headers = cast("Any", {"x-token": "own"})

    assert Sent.get_request_data(Own(), cast("Any", None), {}) == {"x-token": "own"}


def test_when_ninja_reads_the_values_of_an_object(monkeypatch: pytest.MonkeyPatch) -> None:
    """As in https://github.com/vitalik/django-ninja/pull/1859"""
    model = Search.model_validate({"q": "a"})
    assert input_patch._given(model) is vars(model)
    assert input_patch._given(Allowing.model_validate({"x": 1, "y": 2})).model_extra == {"y": 2}
    assert not input_patch._reads_objects()
    monkeypatch.setattr(Operation, "_get_values", lambda self, data: data.__dict__)
    assert input_patch._reads_objects()
    monkeypatch.setattr(input_patch, "_READS_OBJECTS", True)
    assert input_patch._given(model) is model
    assert input_patch._given({"q": "a"}).__dict__ == {"q": "a"}


def test_an_older_way_to_place_parameters_is_kept() -> None:
    class Own(ParamModel):
        __ninja_flatten_map__: ClassVar[Any] = {"a": ("a",)}

        @classmethod
        def _map_data_path(cls, data: Any, value: Any, path: Any) -> None:
            data[path[-1]] = "own"

    assert input_patch._places(Own) is None
    assert input_patch._places(ParamModel) is None
