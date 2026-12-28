"""
A page is read as any other list, and counts only when it has to. Replaces `paginate_queryset` and
`apaginate_queryset` of `LimitOffsetPagination` and `PageNumberPagination` of ninja (1.8).

What ninja does: it makes the objects of the page, then asks the database how many there are in all.

Why it is a problem: the count reads the whole table, or all that the filters keep, for each page. It often takes
longer than the page itself. And the objects are made only to be read once.

How ours works: ninja's own method makes the page, with a count that does nothing. The page is then read from rows
when they have all that the answer needs. A page that is not full is the last one: its place and its length tell how
many objects there are. Any other page is counted, after it is read.

What it changes: the page is read before the count, not after. A row added in between is in one and not in the other,
as with ninja the other way round. A class with a method, a count or a queryset of its own keeps ninja's way, also
when its method calls the one of its parent.
"""

from copy import copy
from functools import wraps
from typing import Any

from django.db.models import QuerySet

from ..._answers import views
from ..._answers.plans import read
from ...asyncdb import run_sync
from ..own import is_own, replace


def _is_usual(pagination: Any, base: Any, rows: Any) -> bool:
    """Whether the count is that of the rows: a class can have its own way to count."""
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
    """
    Replaces `paginate_queryset` and `apaginate_queryset` of a class of ninja (1.8).

    ninja's methods still make the page. They only count nothing, and the rows are read before the count is asked.
    """
    paginate, apaginate = kind.paginate_queryset, kind.apaginate_queryset

    def is_ours(by: Any, queryset: Any) -> bool:
        """Whether nothing of the user comes after this method: it could count on ninja's objects and order."""
        its = type(by)
        return its.paginate_queryset is ours and its.apaginate_queryset is aours and _is_usual(by, base, queryset)

    def plan(by: Any, queryset: Any) -> Any:
        """What to read from rows; an `Output` of the user may look at the objects."""
        return vars(queryset).get(views.PAGE) if type(by).Output is kind.Output else None

    @wraps(paginate)
    def ours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not is_ours(self, queryset):
            return paginate(self, queryset, *asked, **params)
        found, page = _page(paginate, self, queryset, *asked, **params)
        if isinstance(page, QuerySet) and (wanted := plan(self, queryset)):
            found = _filled(found, self, read(page, wanted))
        count = _told(page, len(found[self.items_attribute])) if isinstance(page, QuerySet) else None
        found["count"] = self._items_count(queryset) if count is None else count
        return found

    @wraps(apaginate)
    async def aours(self: Any, queryset: Any, *asked: Any, **params: Any) -> Any:
        if not is_ours(self, queryset):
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

    if is_own(paginate, "ninja") and is_own(apaginate, "ninja"):  # they go together
        replace(kind, "paginate_queryset", ours, "ninja")
        replace(kind, "apaginate_queryset", aours, "ninja")


def apply() -> None:
    # imported late: ninja fixes the page sizes when this module is imported
    from ninja import pagination

    for kind in (pagination.LimitOffsetPagination, pagination.PageNumberPagination):
        _patched(kind, pagination.AsyncPaginationBase)
