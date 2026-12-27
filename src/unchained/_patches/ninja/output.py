"""
Answers become JSON in one go: what is in them, then what pydantic or msgspec makes of it. See `unchained._answers`.

ninja calls Python code for each object, then makes dictionaries, then JSON.
"""

import json
import sys
from functools import cache
from typing import Any

from django.db.models import Model, QuerySet
from django.http import HttpResponse
from ninja import NinjaAPI
from ninja.constants import NOT_SET
from ninja.operation import Operation
from ninja.renderers import JSONRenderer
from ninja.responses import Status
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from ..._answers.plans import Rows, dictionaries
from ..._answers.schemas import Writer, of_data, of_objects, of_page
from ..._structs import write
from ..._writing import ordinary

_ninja: Any = Operation._result_to_response


@cache
def _is_usual(api: Any, renderer: Any) -> bool:
    """Whether the API writes JSON as `json` does, but for the types it doesn't know."""
    encoder = getattr(renderer, "encoder_class", object)
    return (
        api.create_response is NinjaAPI.create_response
        and (
            renderer.render in (JSONRenderer.render, getattr(renderer, "usual_render", None))
            or getattr(renderer.render, "direct", False)
        )
        and all(
            getattr(encoder, name) is getattr(json.JSONEncoder, name) for name in ("__init__", "encode", "iterencode")
        )
    )


def _writes_json(api: Any, temporal_response: HttpResponse) -> bool:
    renderer: Any = api.renderer
    usual: Any = _is_usual  # its arguments are classes, which mypy finds not hashable
    return usual(type(api), type(renderer)) and not renderer.json_dumps_params and temporal_response.charset == "utf-8"


def _asked(self: Operation, result: Any) -> tuple[Any, int, Any]:
    """The answer, its status and what is declared for it, as ninja finds them."""
    models: Any = self.response_models
    status: Any = next(iter(models)) if len(models) == 1 else 200
    if isinstance(result, Status):
        status, result = result.status_code, result.value
    model = models.get(status, models.get(..., NOT_SET))
    return result, status, model if isinstance(status, int) else NOT_SET


def _page(result: dict[Any, Any], model: Any, makes_objects: bool) -> tuple[Any, Writer] | None:
    """The same for a dictionary that holds lists of objects."""
    lists = {key: [*value] for key, value in result.items() if isinstance(value, list | QuerySet) and value}
    held = {key: kinds.pop() for key, value in lists.items() if len(kinds := {*map(type, value)}) == 1}
    held = {key: kind for key, kind in held.items() if issubclass(kind, Model)}
    found = of_page(model, tuple(held.items()), makes_objects) if held else None
    if not found:
        return None
    writer, plans = found
    return {**result, **{key: dictionaries(lists[key], plan) for key, plan in plans.items()}}, writer


def _read(result: Any, model: Any, makes_objects: bool) -> tuple[Any, Writer] | None:
    """What to write, with the objects read once if it is a query, and how."""
    if type(result) is Rows:
        writer = of_objects(model, result.model, True, makes_objects)
        return (result, writer) if writer else None
    if type(result) in (dict, list, str, int, float, bool) and (writer := of_data(model)):
        return result, writer
    if type(result) is dict:
        return _page(result, model, makes_objects)
    if isinstance(result, Model):
        kinds, many = {type(result)}, False
    elif isinstance(result, list | QuerySet):
        result, many = result if type(result) is list else [*result], True
        kinds = {*map(type, result)}
    else:
        return None
    if len(kinds) != 1 or not issubclass(kind := kinds.pop(), Model):
        return None
    writer = of_objects(model, kind, many, makes_objects)
    return (result, writer) if writer else None


def _answer(self: Operation, request: Any, result: Any, temporal_response: HttpResponse) -> Any:
    value, status, model = _asked(self, result)
    if model is NOT_SET or model is None:
        return _ninja(self, request, result, temporal_response)
    is_json = _writes_json(self.api, temporal_response)
    if is_json and "msgspec" in sys.modules and (content := write(model, value)) is not None:
        temporal_response.status_code = status
        temporal_response.content = content
        return temporal_response
    found = _read(value, model, self.exclude_defaults)  # a dictionary does not know its defaults
    if not found:
        return _ninja(self, request, result, temporal_response)
    value, writer = found
    context = {"request": request, "response_status": status}
    options = {
        "by_alias": self.by_alias,
        "exclude_unset": self.exclude_unset,
        "exclude_defaults": self.exclude_defaults,
        "exclude_none": self.exclude_none,
        "context": context,
    }
    data: Any = None
    try:
        if writer.plan:
            value = dictionaries(value, writer.plan)
        valid = writer.validate(value, context=context)
        content = writer.serializer.to_json(valid, **options) if is_json and writer.is_native else None
        # a null may be an infinite number, that `json` writes
        if content is None or (writer.has_floats and b"null" in content):
            # a renderer may write data without a schema in its own way
            write_loose = getattr(self.api.renderer, "ordinary", ordinary)
            content = write_loose(valid) if is_json and writer.is_loose else None
            if content is None:
                data = writer.serializer.to_python(valid, **options)
    except (AttributeError, ValidationError, PydanticSerializationError):
        # ninja's error is the one that is known
        return _ninja(self, request, result, temporal_response)
    temporal_response.status_code = status
    if content is None:
        return self.api.create_response(request, data, temporal_response=temporal_response)
    temporal_response.content = content
    return temporal_response


def apply() -> None:
    operation: Any = Operation
    operation._result_to_response = _answer
