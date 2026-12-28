"""An answer loads the relations that its schema reads, unless the view did, or the settings say no."""

import asyncio
import uuid
from collections.abc import Callable
from typing import Any

import msgspec
import pytest
from django.db import connection, transaction
from django.db.models import Count, Prefetch
from django.test.utils import CaptureQueriesContext
from pydantic import Field

from tests.conftest import ARE_ON
from tests.shelf.models import Author, Book, Tag
from unchained import API, Schema, Status, paginate
from unchained.testing import TestAsyncClient, TestClient

pytestmark = pytest.mark.django_db


class Named(Schema):
    name: str


class Listed(Schema):
    title: str
    author: Named
    tags: list[Named]


class Resolved(Schema):
    title: str
    by: str = Field(alias="author.name")
    tags: list[Named] | None
    shout: str

    @staticmethod
    def resolve_shout(book: Any) -> str:
        return str(book.title).upper()


class Titled(Schema):
    title: str


class Written(Schema):
    id: uuid.UUID
    author: Named


class Shelf(Schema):
    name: str
    book_set: list[Listed]


class NamedStruct(msgspec.Struct):
    name: str


class ListedStruct(msgspec.Struct):
    title: str
    author: NamedStruct
    tags: list[NamedStruct]


@pytest.fixture(autouse=True)
def books() -> list[Book]:
    tags = [Tag.objects.create(name=name) for name in "abc"]
    made = []
    for number in range(6):
        made.append(Book.objects.create(title=f"Book {number}", author=Author.objects.create(name=f"Ann {number}")))
        made[-1].tags.set(tags[: number % 4])
    return made


def asked(response: Any, view: Callable[[], Any]) -> tuple[Any, list[str]]:
    api = API()
    api.get("/", response=response)(lambda: view())
    with CaptureQueriesContext(connection) as queries:
        answer = TestClient(api).get("/").json()
    return answer, [query["sql"] for query in queries]


def both(response: Any, view: Callable[[], Any], monkeypatch: pytest.MonkeyPatch, settings: Any) -> tuple[int, int]:
    """How many queries with and without: the answers are the same"""
    settings.LOAD_RELATIONS = False
    expected, without = asked(response, view)
    settings.LOAD_RELATIONS = True
    answer, queries = asked(response, view)
    assert answer == expected
    return len(queries), len(without)


@pytest.mark.parametrize(
    ("response", "view", "by_rows", "by_objects", "without"),
    [
        (list[Listed], lambda: Book.objects.order_by("title"), 2, 3, 13),
        (list[ListedStruct], lambda: Book.objects.order_by("title"), 2, 3, 13),
        (list[Resolved], lambda: Book.objects.order_by("title"), 3, 3, 13),
        (list[Titled], lambda: Book.objects.order_by("title"), 1, 1, 1),
        (list[Listed], lambda: Book.objects.order_by("title")[1:3], 2, 3, 5),
        (list[Listed], lambda: [*Book.objects.order_by("title")], 3, 3, 13),
        (list[Listed], lambda: Book.objects.order_by("title").select_related("author"), 2, 2, 7),
        (list[Listed], lambda: Book.objects.order_by("title").select_related(), 2, 2, 7),
        (list[Listed], lambda: Book.objects.order_by("title").prefetch_related("author", "tags"), 3, 3, 3),
        (
            list[Listed],
            lambda: Book.objects.order_by("title").select_related("author").prefetch_related("tags"),
            2,
            2,
            2,
        ),
        (list[Listed], lambda: Book.objects.order_by("title").distinct(), 3, 3, 13),
        (list[Listed], lambda: Book.objects.order_by("title").annotate(count=Count("tags")), 3, 3, 13),
        (list[Listed], lambda: Book.objects.order_by("title").only("title", "author"), 3, 3, 13),
        (list[Listed], lambda: Book.objects.none(), 0, 0, 0),
        (
            list[Listed],
            lambda: Book.objects.order_by("title").prefetch_related(
                Prefetch("tags", Tag.objects.filter(name="a")), Prefetch("author")
            ),
            3,
            3,
            3,
        ),
        (list[Shelf], lambda: Author.objects.order_by("name"), 3, 3, 13),
        (Shelf, lambda: Author.objects.get(name="Ann 2"), 3, 3, 3),
        ({200: list[Titled], 201: list[Listed]}, lambda: Status(201, Book.objects.order_by("title")), 2, 3, 13),
        ({200: Titled, ...: list[Listed]}, lambda: Status(404, Book.objects.order_by("title")), 2, 3, 13),
    ],
)
def test_as_few_queries_as_can_be(
    response: Any,
    view: Any,
    by_rows: int,
    by_objects: int,
    without: int,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
) -> None:
    """A join only comes with rows, which are read by the patches."""
    expected = by_rows if ARE_ON else by_objects
    assert both(response, view, monkeypatch, settings) == (expected, without)


def test_a_locked_row_is_locked_alone() -> None:
    """A join would lock the authors too, or fail when there may be none."""
    with transaction.atomic():
        answer, queries = asked(list[Listed], lambda: Book.objects.select_for_update().order_by("title"))
    assert answer[1]["author"] == {"name": "Ann 1"}
    assert "JOIN" not in queries[0]


def test_what_was_read_is_not_asked_again(books: list[Book]) -> None:
    read = [*Book.objects.select_related("author").prefetch_related("tags").order_by("title")]
    assert asked(list[Listed], lambda: read)[1] == []
    query = Book.objects.select_related("author").prefetch_related("tags").order_by("title")
    len(query)
    assert asked(list[Listed], lambda: query)[1] == []


def test_not_saved() -> None:
    answer, queries = asked(list[Written], lambda: [Book(title="new", author=Author(name="Zoe"))] * 2)
    assert [one["author"] for one in answer] == [{"name": "Zoe"}] * 2
    assert queries == []


@pytest.mark.parametrize("response", [list[Listed], list[ListedStruct]])
def test_pages(response: Any) -> None:
    api = API()

    @api.get("/", response=response)
    @paginate
    def view() -> Any:
        return Book.objects.order_by("title")

    with CaptureQueriesContext(connection) as queries:
        page = TestClient(api).get("/?limit=3").json()
    assert page["count"] == 6
    assert [len(one["tags"]) for one in page["items"]] == [0, 1, 2]
    # the books, with their author when they are read from rows, how many there are, the tags
    assert len(queries) == (3 if ARE_ON else 4)


@pytest.mark.django_db(transaction=True)
def test_async_views() -> None:
    api = API()

    @api.get("/list")
    async def listed() -> list[Listed]:
        return Book.objects.order_by("title")  # type: ignore[return-value]

    @api.get("/read")
    async def read() -> list[Listed]:
        return [book async for book in Book.objects.order_by("title")]  # type: ignore[misc]

    @api.get("/one")
    async def one() -> Listed:
        return await Book.objects.aget(title="Book 2")  # type: ignore[return-value]

    @api.get("/pages")
    @paginate
    async def pages() -> list[Listed]:
        return Book.objects.order_by("title")  # type: ignore[return-value]

    def get(path: str) -> Any:
        return asyncio.run(TestAsyncClient(api).get(path)).json()

    expected = [f"Ann {number}" for number in range(6)]
    for path in ("/list", "/read"):
        assert [book["author"]["name"] for book in get(path)] == expected
    assert get("/one")["tags"] == [{"name": "a"}, {"name": "b"}]
    assert [book["author"]["name"] for book in get("/pages")["items"]] == expected
