"""Lists answered without objects: the same answers, and objects wherever they matter."""

import asyncio
import datetime
from collections.abc import Callable, Iterator
from functools import wraps
from typing import Any
from uuid import UUID

import msgspec
import pytest
from asgiref.sync import async_to_sync
from django.db import connection, models
from django.db.models import F, QuerySet
from django.db.models.signals import post_init
from django.test.utils import CaptureQueriesContext, isolate_apps
from ninja.pagination import LimitOffsetPagination
from pydantic import Field, field_validator

from tests.shelf.models import Author, Book, Scan, Tag
from unchained import API, Schema, Status, _patches, paginate
from unchained._answers import plans, views
from unchained.testing import TestAsyncClient, TestClient

pytestmark = [pytest.mark.django_db, pytest.mark.filterwarnings("error:Pydantic serializer warnings")]


_patches.apply(_patches.PAGINATION)


class Title(Schema):
    title: str
    in_print: bool


class Whole(Schema):
    id: UUID
    title: str
    author_id: int
    in_print: bool
    extra: dict[str, Any]
    secret: str
    added: datetime.datetime


class Renamed(Schema):
    name: str = Field(alias="title")


class Louder(Schema):
    title: str

    @field_validator("title")
    @classmethod
    def louder(cls, value: str) -> str:
        return value.upper()


class TitleStruct(msgspec.Struct):
    title: str
    in_print: bool


class RenamedStruct(msgspec.Struct, rename="camel"):
    title: str
    in_print: bool
    id: UUID


@pytest.fixture
def books() -> list[Book]:
    author = Author.objects.create(name="Ann")
    return [
        Book.objects.create(title=f"Book {number}", author=author, in_print=number % 2 == 0, extra={"n": number})
        for number in range(4)
    ]


@pytest.fixture
def used(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    seen: list[bool] = []
    plan = views.plan

    def spy(result: Any, declared: Any) -> Any:
        found = plan(result, declared)
        seen.append(found is not None)
        return found

    monkeypatch.setattr(views, "plan", spy)
    return seen


def answers(make: Callable[[], Any], response: Any, **options: Any) -> tuple[Any, Any]:
    """What rows give, and what objects do."""
    api = API()
    api.get("/", response=response, **options)(lambda: make())
    client = TestClient(api)
    found = client.get("/").json()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(views, "plan", lambda *_: None)
        return found, client.get("/").json()


@pytest.mark.parametrize("kind", [Title, Whole, Renamed, Louder, TitleStruct, RenamedStruct])
@pytest.mark.parametrize(
    "make",
    [
        lambda: Book.objects.all(),
        lambda: Book.objects.order_by("-title")[1:3],
        lambda: Book.objects.order_by("secret", "added"),
        lambda: Book.objects.filter(author__name="Ann", in_print=True),
        lambda: Book.objects.exclude(title="Book 1").select_related("author"),
        lambda: Book.objects.none(),
        lambda: Book.objects.filter(pk__in=[]),
        lambda: Author.objects.get().book_set.all(),  # type: ignore[attr-defined]
        lambda: Book.objects.reverse().using("default"),
    ],
)
def test_the_same_answers(books: list[Book], used: list[bool], kind: Any, make: Callable[[], Any]) -> None:
    rows, objects = answers(make, list[kind])
    assert rows == objects
    assert used == [True]


@pytest.mark.parametrize(
    "make",
    [
        lambda: Book.objects.only("title"),
        lambda: Book.objects.defer("secret"),
        lambda: Book.objects.distinct(),
        lambda: Book.objects.annotate(more=F("title")),
        lambda: Book.objects.prefetch_related("tags"),
        lambda: Book.objects.filter(title="Book 1").union(Book.objects.filter(title="Book 2")),
        lambda: Book.objects.values("title", "in_print"),
        lambda: [*Book.objects.all()],
    ],
)
def test_other_queries_are_left_to_django(books: list[Book], used: list[bool], make: Callable[[], Any]) -> None:
    rows, objects = answers(make, list[Title])
    assert rows == objects
    assert used == [False]


def test_a_query_already_read_is_not_asked_again(books: list[Book], used: list[bool]) -> None:
    api = API()

    @api.get("/")
    def view() -> list[Title]:
        found = Book.objects.order_by("title")
        for book in found:
            book.title += "!"
        return found  # type: ignore[return-value]

    with CaptureQueriesContext(
        connection,
    ) as queries:
        assert TestClient(api).get("/").json()[0]["title"] == "Book 0!"
    assert (len(queries), used) == (1, [False])


@pytest.mark.parametrize("kind", [Title, TitleStruct])
def test_only_the_columns_of_the_answer_are_asked(books: list[Book], kind: Any) -> None:
    api = API()
    api.get("/", response=list[kind])(lambda: Book.objects.select_related("author").order_by("title"))
    with CaptureQueriesContext(connection) as queries:
        TestClient(api).get("/")
    [asked] = [query["sql"] for query in queries]
    assert all(name in asked for name in ("title", "in_print"))
    assert not any(name in asked for name in ("secret", "extra", "author"))


class WithAuthor(Schema):
    title: str
    author: dict[str, Any] | None = None


class Resolved(Schema):
    title: str

    @staticmethod
    def resolve_title(book: Book) -> str:
        return f"{type(book).__name__}: {book.title}"


class ScanOut(Schema):
    image: str


class Strict(msgspec.Struct, forbid_unknown_fields=True):
    title: str


class Confusing(msgspec.Struct, rename={"title": "id"}):
    title: str


@pytest.mark.parametrize(("kind", "by_rows"), [(Resolved, False), (Strict, True), (Confusing, True)])
def test_other_schemas(books: list[Book], used: list[bool], kind: Any, by_rows: bool) -> None:
    rows, objects = answers(lambda: Book.objects.order_by("title"), list[kind])
    assert rows == objects
    assert used == [by_rows]


def test_files_read_objects(used: list[bool]) -> None:
    Scan.objects.create(image="a.png", label="a")
    rows, objects = answers(lambda: Scan.objects.all(), list[ScanOut])
    assert rows == objects
    assert used == [False]


def test_signals_need_objects(books: list[Book], used: list[bool]) -> None:
    def shout(instance: Book, **_: Any) -> None:
        instance.title = instance.title.upper()

    post_init.connect(shout, sender=Book)
    try:
        rows, _ = answers(lambda: Book.objects.order_by("title"), list[Title])
    finally:
        post_init.disconnect(shout, sender=Book)
    assert (rows[0]["title"], used) == ("BOOK 0", [False])


@isolate_apps("tests.shelf")
def test_models_and_querysets_with_code_of_their_own(used: list[bool]) -> None:
    class Shouting(QuerySet[Any]):
        def __iter__(self) -> Iterator[Any]:
            for one in super().__iter__():
                one.name = one.name.upper()
                yield one

    class Plain(QuerySet[Any]):
        def known(self) -> "Plain":
            return self.exclude(name="")

    class Loud(models.Model):
        name = models.CharField(max_length=20)
        objects = Shouting.as_manager()
        plain = Plain.as_manager()

        class Meta:
            app_label = "shelf"
            db_table = Tag._meta.db_table

    class Loaded(models.Model):
        name = models.CharField(max_length=20)

        class Meta:
            app_label = "shelf"
            db_table = Tag._meta.db_table

        @classmethod
        def from_db(cls, *args: Any, **options: Any) -> Any:
            made = super().from_db(*args, **options)
            made.name = "loaded"
            return made

    class Name(Schema):
        name: str

    Tag.objects.create(name="a")
    assert answers(lambda: Loud.objects.all(), list[Name]) == ([{"name": "A"}], [{"name": "A"}])
    assert answers(lambda: Loaded.objects.all(), list[Name]) == ([{"name": "loaded"}], [{"name": "loaded"}])
    assert answers(lambda: Loud.plain.known(), list[Name]) == ([{"name": "a"}], [{"name": "a"}])
    assert used == [False, False, True]


@isolate_apps("tests.shelf")
def test_values_changed_by_their_field(used: list[bool]) -> None:
    class Upper(models.CharField):
        def from_db_value(self, value: str, *_: Any) -> str:
            return value.upper()

    class Changed(models.Model):
        name = Upper(max_length=20)

        class Meta:
            app_label = "shelf"
            db_table = Tag._meta.db_table

    class Name(Schema):
        name: str

    Tag.objects.create(name="a")
    assert answers(lambda: Changed.objects.all(), list[Name]) == ([{"name": "A"}], [{"name": "A"}])
    assert used == [True]


def test_options(books: list[Book]) -> None:
    class Defaults(Schema):
        title: str
        secret: str = "hidden"

    for options in ({"exclude_defaults": True}, {"by_alias": True}, {"exclude_unset": True}):
        rows, objects = answers(lambda: Book.objects.order_by("title"), list[Defaults], **options)
        assert rows == objects


def test_a_wrong_value_is_an_error(books: list[Book]) -> None:
    class Wrong(Schema):
        title: int

    api = API()
    api.get("/", response=list[Wrong])(lambda: Book.objects.all())
    with pytest.raises(Exception, match="title"):
        TestClient(api).get("/")


def test_other_ways_to_answer(books: list[Book], used: list[bool]) -> None:
    api = API()
    api.get("/status", response={200: list[Title], 404: Title})(lambda: Status(200, Book.objects.all()))
    api.get("/any", response=Any)(lambda: {"count": Book.objects.count()})

    @api.get("/pages")
    @paginate
    def pages() -> list[Title]:
        return Book.objects.order_by("title")  # type: ignore[return-value]

    client = TestClient(api)
    assert len(client.get("/status").json()) == 4
    assert client.get("/any").json() == {"count": 4}
    assert client.get("/pages?limit=2").json()["count"] == 4
    assert used == [True, False, True]


class Named(Schema):
    name: str


class Full(Schema):
    title: str
    author: Named
    tags: list[Named]


class Own(LimitOffsetPagination):
    """It looks at the objects."""

    def paginate_queryset(self, *asked: Any, **params: Any) -> Any:
        page = super().paginate_queryset(*asked, **params)
        return {**page, "items": [book for book in page["items"] if book.title != "Book 0"]}


class First(LimitOffsetPagination):
    class Output(Schema):
        items: list[Any]
        first: str

        @staticmethod
        def resolve_first(page: Any) -> str:
            return str(page["items"][0].title)


def louder(view: Any) -> Any:
    """A decorator that is given the page."""

    @wraps(view)
    def ours(*args: Any, **params: Any) -> Any:
        page = view(*args, **params)
        for book in page["items"]:
            book.title = book.title.upper()
        return page

    return ours


def paged(monkeypatch: pytest.MonkeyPatch, make: Any, kind: Any, query: str, is_async: bool) -> tuple[Any, bool]:
    """The page, once it is what objects give without more queries, and whether rows were read."""
    from unchained._patches.ninja import pagination

    read: list[Any] = []
    found = []

    def counted(*args: Any) -> Any:
        read.append(args)
        return plans.read(*args)

    for has_rows in (True, False):
        api = API()
        api.get("/", response=list[kind])(make())
        with monkeypatch.context() as patched, CaptureQueriesContext(connection) as sent:
            patched.setattr(pagination, "read", counted)
            if not has_rows:
                patched.setattr(views, "plan", lambda *_: None)
            client = TestAsyncClient(api) if is_async else TestClient(api)
            answer: Any = async_to_sync(client.get)(f"/?{query}") if is_async else client.get(f"/?{query}")
        found.append((answer.status_code, answer.json(), len(sent)))
    assert found[0][:2] == found[1][:2]
    assert found[0][2] <= found[1][2]  # a relation may come with the rows
    return found[0][1], bool(read)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("kind", [Title, Full, TitleStruct])
@pytest.mark.parametrize("query", ["", "limit=2", "limit=2&offset=3", "offset=9"])
def test_pages(monkeypatch: pytest.MonkeyPatch, books: list[Book], kind: Any, query: str, is_async: bool) -> None:
    books[0].tags.add(Tag.objects.create(name="a"))
    kept = Book.objects.order_by("title")

    def made() -> Any:
        def view() -> Any:
            return kept

        async def aview() -> Any:
            return kept

        return paginate(aview if is_async else view)

    page, has_rows = paged(monkeypatch, made, kind, query, is_async)
    assert page["count"] == 4
    assert has_rows
    assert vars(kept)["_result_cache"] is None
    assert views.PAGE not in vars(kept)


@pytest.mark.parametrize("how", [paginate(Own), paginate(First), lambda view: louder(paginate(view))])
def test_a_page_that_someone_looks_at_has_objects(monkeypatch: pytest.MonkeyPatch, books: list[Book], how: Any) -> None:
    def view() -> Any:
        return Book.objects.order_by("title")

    page, has_rows = paged(monkeypatch, lambda: how(view), Title, "limit=2", False)
    assert not has_rows
    assert page["items"]


@pytest.mark.parametrize("order", [1, -1])
def test_a_view_on_two_routes(books: list[Book], order: int) -> None:
    def view() -> Any:
        return Book.objects.order_by("title")

    api, known = API(), paginate(view)
    for path, one in (("/seen", louder(known)), ("/not", known))[::order]:
        api.get(path, response=list[Title])(one)
    client = TestClient(api)
    assert client.get("/seen").json()["items"][0]["title"] == "BOOK 0"
    assert client.get("/not").json()["items"][0]["title"] == "Book 0"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", [Title, TitleStruct])
def test_async_views(books: list[Book], used: list[bool], kind: Any) -> None:
    api = API()

    @api.get("/", response=list[kind])
    async def view() -> Any:
        return Book.objects.order_by("title")

    answer = asyncio.run(TestAsyncClient(api).get("/"))
    assert [book["title"] for book in answer.json()] == [f"Book {number}" for number in range(4)]
    assert used == [True]
