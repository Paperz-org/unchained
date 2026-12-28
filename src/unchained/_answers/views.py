"""What a view returns, read as its answer needs it: where it is allowed to ask the database."""

from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import Model, QuerySet
from ninja.constants import NOT_SET
from ninja.responses import Status

from .._patches import ARE_ON
from .._structs import Struct
from .._structs import planned as of_struct
from . import relations
from .plans import read, reading
from .schemas import planned as of_schema


class Answer(NamedTuple):
    """What is declared for a status."""

    #: the schemas and structs in it
    kinds: tuple[Any, ...]
    #: what a list is made of, None for any other answer
    item: Any


#: By status, and the one for a view that gives none under None
Declared = dict[Any, Answer]
#: Among them, for a page that no code of the user gets
PAGE = "_unchained_page"


def _one(response: Any) -> Answer | None:
    if response in (None, NOT_SET):
        return None
    kinds = tuple(relations.kinds_in(response))
    if get_origin(response) is not list:
        return Answer(kinds, None)
    kind: Any = next(iter(get_args(response)))
    marks: tuple[Any, ...] = getattr(kind, "__metadata__", ())
    return Answer(kinds, kind.__origin__ if len(marks) == 1 and isinstance(marks[0], Struct) else kind)


def declared(response: Any) -> Declared:
    if not isinstance(response, dict):
        return {None: one} if (one := _one(response)) else {}
    found = {status: _one(one) for status, one in response.items()}
    only = next(iter(found.values())) if len(found) == 1 else found.get(200, found.get(...))
    return {status: one for status, one in {**found, None: only}.items() if one}


def _asked(result: Any, kinds: Declared) -> tuple[Any, Answer | None]:
    if not isinstance(result, Status):
        return result, kinds.get(None)
    return result.value, kinds.get(result.status_code, kinds.get(...))


def completed(result: Any, kinds: Declared) -> Any:
    """The query of a view, with the relations that its answer reads."""
    value, one = _asked(result, kinds)
    if not one or not isinstance(value, QuerySet):
        return result
    value = relations.completed(value, one.kinds)
    return Status(result.status_code, value) if isinstance(result, Status) else value


def lacking(result: Any, kinds: Declared) -> tuple[Any, ...]:
    """The objects of a view and what to load for them, as `prefetch_related_objects` wants it."""
    value, one = _asked(result, kinds)
    if type(value) is dict:  # a page
        value = next((held for held in value.values() if type(held) is list), None)
    objects = value if type(value) is list else [value] if isinstance(value, Model) else None
    lookups = relations.lacking(objects, one.kinds) if one and objects else None
    return (objects, *lookups) if lookups else ()


def plan(result: Any, kinds: Declared) -> Any:
    """What to read of a query, or None when objects are needed."""
    value, one = _asked(result, kinds)
    if not (ARE_ON and one and isinstance(one.item, type) and isinstance(value, QuerySet)):
        return None
    model: Any = value.model
    found = of_struct(one.item, model) or of_schema(one.item, model)
    return reading(value, found) if found else None


def paged(result: Any, kinds: Declared) -> Any:
    """The query of a page, with what to read of it when no one but ninja sees the page."""
    if not kinds.get(PAGE) or not (found := plan(result, kinds)):
        return result
    value = (result.value if isinstance(result, Status) else result)._chain()  # the view may keep its own
    vars(value)[PAGE] = found
    return Status(result.status_code, value) if isinstance(result, Status) else value


class Page(dict[str, Any]):
    """A page that has dictionaries in place of the objects of `model`. ninja makes a new list of them."""

    model: Any


def rows(result: Any, found: Any) -> Any:
    if isinstance(result, Status):
        return Status(result.status_code, read(result.value, found))
    return read(result, found)
