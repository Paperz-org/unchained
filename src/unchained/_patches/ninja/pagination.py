"""
A page is read as any other list, from rows when they have all that its answer needs.

And it tells how many objects there are when it is not full: it is then the last, and nothing is counted.
"""

from copy import copy
from functools import wraps
from typing import Any

from django.db.models import QuerySet

from ..._answers import views
from ..._answers.plans import read
from ...asyncdb import run_sync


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


def _told(page: Any, read: int) -> int | None:
    """The count, once the objects of the page are read."""
    first, end = page.query.low_mark, page.query.high_mark
    return first + read if read < end - first and (read or not first) else None


def _filled(found: Any, by: Any, rows: Any) -> Any:
    """The page with its rows, which keep the name of their model."""
    page = views.Page({**found, by.items_attribute: rows})
    page.model = rows.model
    return page


def _patched(kind: Any, base: Any) -> None:
    paginate, apaginate = kind.paginate_queryset, kind.apaginate_queryset

    def plan(by: Any, queryset: Any) -> Any:
        """What to read, unless a class of the user may look at the objects."""
        its = type(by)
        is_ours = its.paginate_queryset is ours and its.apaginate_queryset is aours and its.Output is kind.Output
        return vars(queryset).get(views.PAGE) if is_ours else None

    @wraps(paginate)
    def ours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not _is_usual(self, base, queryset):
            return paginate(self, queryset, *asked, **params)
        found, page = _page(paginate, self, queryset, *asked, **params)
        if isinstance(page, QuerySet) and (wanted := plan(self, queryset)):
            found = _filled(found, self, read(page, wanted))
        count = _told(page, len(found[self.items_attribute])) if isinstance(page, QuerySet) else None
        found["count"] = self._items_count(queryset) if count is None else count
        return found

    @wraps(apaginate)
    async def aours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not _is_usual(self, base, queryset):
            return await apaginate(self, queryset, *asked, **params)
        found, page = _page(paginate, self, queryset, *asked, **params)
        count = None
        if isinstance(page, QuerySet):
            if wanted := plan(self, queryset):
                found = _filled(found, self, await run_sync(read, page, wanted))
            else:
                found[self.items_attribute] = [one async for one in page]
            count = _told(page, len(found[self.items_attribute]))
        found["count"] = await self._aitems_count(queryset) if count is None else count
        return found

    kind.paginate_queryset, kind.apaginate_queryset = ours, aours


def apply() -> None:
    # imported late: ninja fixes the page sizes when this module is imported
    from ninja import pagination

    for kind in (pagination.LimitOffsetPagination, pagination.PageNumberPagination):
        _patched(kind, pagination.AsyncPaginationBase)
