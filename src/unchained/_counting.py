"""How many objects a list has, without asking the database when the page tells it: one that is not full is the last."""

from copy import copy
from functools import wraps
from typing import Any

from django.db.models import QuerySet


def _is_usual(pagination: Any, base: Any, rows: Any) -> bool:
    """Whether the count is that of the rows: a class can have its own way."""
    kind, query = type(pagination), type(rows)
    return (
        isinstance(rows, QuerySet)
        and query.count is QuerySet.count
        and query.acount is QuerySet.acount
        and kind._items_count is base._items_count
        and kind._aitems_count is base._aitems_count
        and not rows.query.is_sliced
    )


def _page(paginate: Any, by: Any, /, *asked: Any, **params: Any) -> tuple[Any, Any]:
    """What ninja answers, where the objects are not read yet and nothing is counted."""
    uncounted = copy(by)
    uncounted._items_count = lambda rows: None
    found = paginate(uncounted, *asked, **params)
    return found, found[by.items_attribute]


def _told(page: Any) -> int | None:
    """The count, once the objects of the page are read."""
    first, end, read = page.query.low_mark, page.query.high_mark, len(page)
    return first + read if read < end - first and (read or not first) else None


def _patched(kind: Any, base: Any) -> None:
    paginate, apaginate = kind.paginate_queryset, kind.apaginate_queryset

    @wraps(paginate)
    def ours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not _is_usual(self, base, queryset):
            return paginate(self, queryset, *asked, **params)
        found, page = _page(paginate, self, queryset, *asked, **params)
        count = _told(page) if isinstance(page, QuerySet) else None
        return {**found, "count": self._items_count(queryset) if count is None else count}

    @wraps(apaginate)
    async def aours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not _is_usual(self, base, queryset):
            return await apaginate(self, queryset, *asked, **params)
        found, page = _page(paginate, self, queryset, *asked, **params)
        count = None
        if isinstance(page, QuerySet):
            found[self.items_attribute] = [one async for one in page]
            count = _told(page)
        return {**found, "count": await self._aitems_count(queryset) if count is None else count}

    kind.paginate_queryset, kind.apaginate_queryset = ours, aours


def count_once(pagination: Any) -> None:
    """In the module of ninja, once it is imported."""
    if not hasattr(pagination, "_unchained"):
        pagination._unchained = True
        for kind in (pagination.LimitOffsetPagination, pagination.PageNumberPagination):
            _patched(kind, pagination.AsyncPaginationBase)
