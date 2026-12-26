"""Objects of Django read directly by the schemas: the same as through ninja's detour."""

import datetime
from functools import partial
from typing import Annotated, Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from ninja.schema import DjangoGetter
from pydantic import (
    AliasChoices,
    AliasPath,
    ConfigDict,
    Field,
    ValidationError,
    computed_field,
    field_validator,
    model_validator,
)

from tests.shelf.models import Author, Book, Scan, Tag
from unchained import ModelSchema, Schema

pytestmark = pytest.mark.django_db


class Named(Schema):
    name: str


class Plain(Schema):
    title: str
    author_id: int
    in_print: bool
    extra: dict[str, Any]
    added: datetime.datetime


class Aliased(Schema):
    writer: int = Field(alias="author_id")
    name: str = Field(alias="author.name")


class Paths(Schema):
    title: str = Field(validation_alias=AliasChoices("nothing", "title"))
    writer: str = Field("", validation_alias=AliasPath("author", "name"))


class Nested(Schema):
    author: Named
    tags: list[Named]


class Resolved(Schema):
    title: str

    @staticmethod
    def resolve_title(book: Book) -> str:
        return book.title.upper()


class Checked(Schema):
    title: Annotated[str, Field(min_length=2)]

    @field_validator("title")
    @classmethod
    def louder(cls, value: str) -> str:
        return value + "!"

    @computed_field
    def length(self) -> int:
        return len(self.title)


class Before(Schema):
    title: str

    @model_validator(mode="before")
    @classmethod
    def seen(cls, values: Any) -> Any:
        return {"title": f"{type(values).__name__} {values.title}"}


class Ignores(Schema):
    model_config = ConfigDict(extra="ignore")
    title: str


class Missing(Schema):
    title: str
    rating: int = 3


class Method(Schema):
    title: str
    clean: str | None


class FromModel(ModelSchema):
    class Meta:
        model = Book
        fields = "__all__"


class Columns(ModelSchema):
    class Meta:
        model = Book
        fields = ("id", "title", "author", "extra")


SCHEMAS: list[Any] = [
    Plain,
    Aliased,
    Paths,
    Nested,
    Resolved,
    Checked,
    Before,
    Ignores,
    Missing,
    Method,
    FromModel,
    Columns,
]


@pytest.fixture
def detours(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What goes through ninja's own reader."""
    taken = []
    init = DjangoGetter.__init__

    def counted(self: DjangoGetter, *args: Any) -> None:
        taken.append(args)
        init(self, *args)

    monkeypatch.setattr(DjangoGetter, "__init__", counted)
    return taken


def by_ninja(schema: Any, source: Any) -> Any:
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr("unchained._patches.ninja.schemas.is_plain", lambda *_: False)
        return schema.model_validate(source)


@pytest.fixture
def book() -> Book:
    book = Book.objects.create(title="One", author=Author.objects.create(name="Ann"), extra={"a": [1]})
    book.tags.add(Tag.objects.create(name="new"))
    return book


@pytest.mark.parametrize("schema", SCHEMAS)
def test_the_same_as_ninja(book: Book, schema: Any) -> None:
    given, expected = schema.model_validate(book), by_ninja(schema, book)
    for options in ({}, {"by_alias": True}, {"exclude_unset": True}):
        assert given.model_dump(**options) == expected.model_dump(**options)


def test_the_same_errors(book: Book) -> None:
    book.title = "x"
    found = []
    for read in (Checked.model_validate, partial(by_ninja, Checked)):
        with pytest.raises(ValidationError) as error:
            read(book)
        found.append([(one["type"], one["loc"], one["msg"]) for one in error.value.errors()])
    assert found[0] == found[1]


def test_files_give_their_address() -> None:
    class Shown(Schema):
        label: str
        image: str | None

    assert Shown.model_validate(Scan(label="a", image="a.png")).image == "/a.png"
    assert Shown.model_validate(Scan(label="a")).image is None


def test_a_column_left_out_of_the_query_is_loaded(book: Book) -> None:
    lacking = Book.objects.only("title").get()
    with CaptureQueriesContext(connection) as queries:
        assert Plain.model_validate(lacking).author_id == book.author.pk
    assert queries


@pytest.mark.patches
@pytest.mark.parametrize("schema", SCHEMAS)
def test_the_detour_is_only_taken_when_needed(book: Book, detours: list[Any], schema: Any) -> None:
    schema.model_validate(book)
    assert bool(detours) is (schema not in (Plain, Checked, Columns))
