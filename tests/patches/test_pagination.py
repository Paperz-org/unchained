"""A page that is not full tells how many there are: the same answer as ninja's, with a query less."""

import asyncio
from typing import Any

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from ninja.pagination import LimitOffsetPagination, PageNumberPagination

from tests.shelf.models import Author
from unchained import _patches

pytestmark = [pytest.mark.django_db, pytest.mark.filterwarnings("error:Pydantic serializer warnings")]
_patches.apply(_patches.PAGINATION)


class Guessed(QuerySet[Author]):
    def count(self) -> int:
        return 1000


class Own(LimitOffsetPagination):
    def _items_count(self, queryset: Any) -> int:
        return 500


@pytest.fixture(autouse=True)
def authors() -> None:
    Author.objects.bulk_create([Author(name=str(n)) for n in range(5)])


def asked(paginated: Any, rows: Any, given: Any, ours: bool, is_async: bool) -> tuple[Any, list[str]]:
    name = "apaginate_queryset" if is_async else "paginate_queryset"
    how = getattr(type(paginated), name)
    how = how if ours else getattr(how, "__wrapped__", how)
    how = async_to_sync(how) if is_async else how
    with CaptureQueriesContext(connection) as queries:
        found = how(paginated, rows, pagination=paginated.Input(**given), request=None)
        found["items"] = list(found["items"])
    return found, [query["sql"] for query in queries]


def both(paginated: Any, rows: Any, given: Any, is_async: bool = False) -> int:
    """How many queries it takes, once the answers are the same."""
    ours, sent = asked(paginated, rows, given, True, is_async)
    ninja, all_sent = asked(paginated, rows, given, False, is_async)
    assert ours == ninja
    assert list(ours) == list(ninja)
    assert {*sent} <= {*all_sent}
    return len(sent)


def ordered() -> Any:
    return Author.objects.order_by("pk")


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    ("given", "queries"),
    [
        ({}, 1),
        ({"limit": 6}, 1),
        ({"limit": 5}, 2),
        ({"limit": 2}, 2),
        ({"limit": 2, "offset": 4}, 1),
        ({"limit": 1, "offset": 4}, 2),
        ({"offset": 5}, 2),
        ({"offset": 50}, 2),
    ],
)
def test_limit_and_offset(given: Any, queries: int, is_async: bool) -> None:
    assert both(LimitOffsetPagination(), ordered(), given, is_async) == queries


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    ("given", "queries"),
    [({}, 1), ({"page": 1, "page_size": 5}, 2), ({"page": 3, "page_size": 2}, 1), ({"page": 4, "page_size": 2}, 2)],
)
def test_pages(given: Any, queries: int, is_async: bool) -> None:
    assert both(PageNumberPagination(), ordered(), given, is_async) == queries


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "rows",
    [
        lambda: ordered().none(),
        lambda: ordered().values("name"),
        lambda: ordered().values_list("name", flat=True),
        lambda: ordered().filter(name__in=["1", "2"]),
        lambda: Author.objects.filter(name="1").union(Author.objects.filter(name="2")).order_by("name"),
        lambda: ordered().distinct(),
        lambda: ordered().prefetch_related("book_set"),
        lambda: ordered()[1:4],
        lambda: [1, 2, 3],
        lambda: Guessed(Author).order_by("pk"),
    ],
)
def test_any_list(rows: Any, is_async: bool) -> None:
    for given in ({}, {"limit": 2}, {"limit": 1, "offset": 1}):
        both(LimitOffsetPagination(), rows(), given, is_async)


def test_one_that_was_read_already() -> None:
    rows = ordered()
    len(rows)
    both(LimitOffsetPagination(), rows, {})


def test_a_count_of_ones_own() -> None:
    found, _ = asked(Own(), ordered(), {}, True, False)
    assert found["count"] == 500
    found, _ = asked(LimitOffsetPagination(), Guessed(Author).order_by("pk"), {}, True, False)
    assert found["count"] == 1000


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("base", [LimitOffsetPagination, PageNumberPagination])
def test_a_method_of_ones_own_gets_what_ninja_gives(base: Any, is_async: bool) -> None:
    """It may change the rows, which are not read before it does."""

    class Fewer(base):  # type: ignore[misc]
        def paginate_queryset(self, *asked: Any, **params: Any) -> Any:
            page = super().paginate_queryset(*asked, **params)
            assert page["items"]._result_cache is None
            return {**page, "items": page["items"].only("name")}

        async def apaginate_queryset(self, *asked: Any, **params: Any) -> Any:
            page = await super().apaginate_queryset(*asked, **params)
            return {**page, "items": page["items"][:1]}

    found, sent = asked(Fewer(), ordered(), {}, True, is_async)
    assert (len(found["items"]), found["count"], len(sent)) == (1 if is_async else 5, 5, 2)


def test_it_is_done_once() -> None:
    before = LimitOffsetPagination.paginate_queryset
    _patches.apply(_patches.PAGINATION)
    assert LimitOffsetPagination.paginate_queryset is before
    assert not asyncio.iscoroutinefunction(before)
