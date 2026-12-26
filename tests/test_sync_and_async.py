"""The same view, sync and async, gives the same answer."""

from collections.abc import Callable
from typing import Annotated, Any

import pytest
from django.http import HttpResponse
from ninja.pagination import CursorPagination, LimitOffsetPagination, PageNumberPagination
from ninja.security import APIKeyQuery

from tests.shelf.models import Author, Book, Tag
from tests.test_injection import get
from unchained import Depends, HttpError, ModelSchema, Schema, Status, paginate

pytestmark = pytest.mark.django_db(transaction=True)


class Named(Schema):
    name: str


class BookOut(ModelSchema):
    class Meta:
        model = Book
        fields = ("title", "author", "tags")


class WithAuthor(Schema):
    title: str
    author: Named


class Key(APIKeyQuery):
    param_name = "key"

    def authenticate(self, request: Any, key: str | None) -> Any:
        return Author.objects.filter(name=key).first()


class AsyncKey(APIKeyQuery):
    param_name = "key"

    async def authenticate(self, request: Any, key: str | None) -> Any:
        return await Author.objects.filter(name=key).afirst()


@pytest.fixture(autouse=True)
def books() -> None:
    tag = Tag.objects.create(name="tag")
    for number in range(4):
        author = Author.objects.create(name=str(number))
        Book.objects.create(title=str(number), author=author).tags.set([tag])


def by_key() -> Any:
    return Author.objects.order_by("pk")


def yielded() -> Any:
    yield Author.objects.count()


def missing() -> Any:
    raise Author.DoesNotExist


async def abooks() -> Any:
    return Book.objects.order_by("title")


def same(make: Callable[..., Any], url: str = "/", decorate: Any = None, given: Any = None, **options: Any) -> Any:
    def view(given: Any) -> Any:
        return make(given)

    async def aview(given: Any) -> Any:
        return make(given)

    def answer(asked: Any) -> Any:
        asked.__annotations__["given"] = Annotated[Any, Depends(given or by_key)]
        try:
            found = get(decorate(asked) if decorate else asked, url, **options)
        except Exception as error:  # noqa: BLE001 - it has to be the same one
            return type(error), str(error)
        return found.status_code, found.json()

    ours, async_ = answer(view), answer(aview)
    assert ours == async_
    return ours


@pytest.mark.parametrize(
    ("make", "response"),
    [
        (lambda found: found, list[Named]),
        (lambda found: found[1:2], list[Named]),
        (lambda found: found.none(), list[Named]),
        (lambda found: found.values("name"), list[Named]),
        (lambda found: found.values_list("name", flat=True), list[str]),
        (lambda found: found.order_by().filter(name="1").union(found.order_by().filter(name="2")), list[Named]),
        (lambda found: Book.objects.prefetch_related("tags").order_by("title"), list[BookOut]),
        (lambda found: Book.objects.select_related("author").order_by("title"), list[WithAuthor]),
        (lambda found: Status(200, Book.objects.prefetch_related("tags").order_by("title")), list[BookOut]),
        (lambda found: (number for number in range(3)), list[int]),
        (lambda found: map(str, range(3)), list[str]),
    ],
)
def test_a_list(make: Any, response: Any) -> None:
    status, answer = same(make, response=response)
    assert status == 200
    assert isinstance(answer, list)


@pytest.mark.parametrize("pages", [LimitOffsetPagination, PageNumberPagination, CursorPagination])
@pytest.mark.parametrize("asked", ["", "?limit=2&page_size=2", "?offset=3&page=2&page_size=3", "?limit=0&page=0"])
def test_pages(pages: Any, asked: str) -> None:
    def paginated(make: Any) -> Any:
        return same(make, f"/{asked}", paginate(pages), response=list[Named])

    assert paginated(lambda found: found) == paginated(lambda found: Status(200, found))


def test_what_is_refused_or_missing() -> None:
    def refuse(found: Any) -> Any:
        raise HttpError(418, "tea")

    assert same(refuse) == (418, {"detail": "tea"})
    assert same(lambda found: found, given=missing)[0] is Author.DoesNotExist
    assert same(lambda found: HttpResponse(b"1", status=203)) == (203, 1)


@pytest.mark.parametrize("key", [Key(), AsyncKey()])
def test_who_asks(key: Any) -> None:
    assert same(lambda found: "in", "/?key=1", auth=key) == (200, "in")
    assert same(lambda found: "in", "/?key=9", auth=key)[0] == 401


@pytest.mark.parametrize(("given", "expected"), [(yielded, 4), (lambda: Author.objects.count(), 4)])
def test_what_is_injected(given: Any, expected: int) -> None:
    assert same(lambda found: found, given=given) == (200, expected)
