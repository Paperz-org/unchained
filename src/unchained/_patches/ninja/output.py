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
from ninja.responses import NinjaJSONEncoder, Status

from ..._answers.plans import Rows, dictionaries
from ..._answers.schemas import Writer, of_data, of_objects, of_page, of_values
from ..._answers.values import written
from ..._answers.views import Page
from ..._structs import write
from ..._writing import ordinary
from ...routing import Encoder

_ninja: Any = Operation._result_to_response
_ninja_item: Any = Operation._validate_stream_item
#: as ninja writes the items of a stream, which makes an encoder for each
_item_encoder = NinjaJSONEncoder()
#: What tells the encoders that write as Django does
_USUAL = (Encoder.default, NinjaJSONEncoder.default)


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


def _written(renderer: Any, writer: Writer, valid: Any, options: dict[str, Any]) -> Any:
    """The JSON that needs no encoder, or None."""
    if getattr(renderer.render, "direct", False):  # it has its own way for the rest
        if writer.is_native:
            return writer.serializer.to_json(valid, **options)
        return renderer.ordinary(valid) if writer.is_loose else None
    if not writer.is_native and renderer.encoder_class.default not in _USUAL:
        return None
    if writer.is_loose:
        return ordinary(valid)
    return written(writer.as_json, valid, options) if writer.as_json else None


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
    if type(result) is Page:
        (attribute,) = (key for key, value in result.items() if type(value) is list)
        found = of_page(model, ((attribute, result.model),), makes_objects)
        return (result, found[0]) if found else None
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
    if type(result) in (dict, Page) and (page := _page(result, model, makes_objects)):
        return page
    if isinstance(result, Model):
        kinds, many = {type(result)}, False
    elif isinstance(result, list | QuerySet):
        result, many = result if type(result) is list else [*result], True
        kinds = {*map(type, result)}
    else:
        kinds, many = {type(result)}, False
    if not any(issubclass(kind, Model) for kind in kinds):
        writer = of_values(model) if type(result) in (dict, list, Page) else None
        return (result, writer) if writer else None
    if len(kinds) != 1:
        return None
    kind = kinds.pop()
    writer = of_objects(model, kind, many, makes_objects)
    return (result, writer) if writer else None


def _item(self: Any, item: Any, request: Any) -> str:
    """The JSON of an item in a stream."""
    model = self.stream_item_model
    if found := _read(item, model, self.exclude_defaults):
        value, writer = found
        context = {"request": request, "response_status": 200}
        try:
            if writer.plan:
                value = dictionaries(value, writer.plan)
            valid = writer.validate(value, context=context)
            data = writer.serializer.to_python(valid, **_options(self, context))
        except (AttributeError, ValueError):
            return str(_ninja_item(self, item, request))
        return _item_encoder.encode(data)
    return str(_ninja_item(self, item, request))


def _options(operation: Any, context: dict[str, Any]) -> dict[str, Any]:
    names = ("by_alias", "exclude_unset", "exclude_defaults", "exclude_none")
    return {**{name: getattr(operation, name) for name in names}, "context": context}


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
    options = _options(self, context)
    data: Any = None
    try:
        if writer.plan:
            value = dictionaries(value, writer.plan)
        valid = writer.validate(value, context=context)
        content = _written(self.api.renderer, writer, valid, options) if is_json else None
        if content is None:
            data = writer.serializer.to_python(valid, **options)
    except (AttributeError, ValueError):  # those of pydantic are values that are wrong too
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
    operation._validate_stream_item = _item
