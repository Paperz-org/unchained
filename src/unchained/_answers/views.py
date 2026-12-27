"""The query that a view returns, read as its answer needs it: where it is allowed to ask the database."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, get_args, get_origin

from ninja.responses import Status

from .._patches import ARE_ON
from .._structs import Struct
from .._structs import planned as of_struct
from .plans import can_read, read
from .schemas import planned as of_schema

#: What an answer is a list of, by status; None for any other
Declared = Mapping[Any, Any]
NOTHING: Declared = MappingProxyType({})


def _listed(response: Any) -> Any:
    if get_origin(response) is not list:
        return None
    kind: Any = next(iter(get_args(response)))
    marks: tuple[Any, ...] = getattr(kind, "__metadata__", ())
    return kind.__origin__ if len(marks) == 1 and isinstance(marks[0], Struct) else kind


def declared(response: Any) -> Declared:
    if not isinstance(response, dict):
        return {None: kind} if (kind := _listed(response)) else NOTHING
    found = {status: _listed(one) for status, one in response.items()}
    only = next(iter(found.values())) if len(found) == 1 else found.get(200, found.get(...))
    return {status: kind for status, kind in {**found, None: only}.items() if kind}


def plan(result: Any, kinds: Declared) -> Any:
    """What to read of a query, or None when objects are needed."""
    if not (kinds and ARE_ON):
        return None
    status = None
    if isinstance(result, Status):
        status, result = result.status_code, result.value
        if status not in kinds and ... not in kinds:
            return None
    kind, model = kinds.get(status) or kinds.get(...), getattr(result, "model", None)
    if not isinstance(kind, type) or model is None:
        return None
    found = of_struct(kind, model) or of_schema(kind, model)
    return found if found and can_read(result, found) else None


def rows(result: Any, found: Any) -> Any:
    if isinstance(result, Status):
        return Status(result.status_code, read(result.value, found))
    return read(result, found)
