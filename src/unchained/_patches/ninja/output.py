"""
Answers become JSON in one go: what is in them, then what pydantic or msgspec makes of it. See `unchained._answers`.

ninja calls Python code for each object, then makes dictionaries, then JSON.
"""

import sys
from contextlib import suppress
from functools import cache
from typing import Annotated, Any

from django.db.models import Model, QuerySet
from django.http import HttpResponse
from django.http.response import HttpResponseBase
from ninja import NinjaAPI
from ninja.constants import NOT_SET
from ninja.operation import Operation, ResponseObject
from ninja.responses import Status
from ninja.streaming import _serialize_item
from pydantic import BaseModel, TypeAdapter

from ..._answers.plans import Rows, dictionaries
from ..._answers.schemas import Writer, of_data, of_objects, of_page, of_values
from ..._answers.views import Page
from ..._structs import write
from ...routing import Encoder, Renderer

_ninja: Any = Operation._result_to_response
_fallback = Encoder().default
_OPTIONS = ("by_alias", "exclude_unset", "exclude_defaults", "exclude_none")


@cache
def _is_known(api: Any, renderer: Any) -> bool:
    """Whether pydantic or msgspec writes the answers of an API: another renderer has its own way."""
    render = renderer.render
    return api.create_response is NinjaAPI.create_response and (
        render is Renderer.render or getattr(render, "is_known", False)
    )


def _writes_json(api: Any, charset: str = "utf-8") -> bool:
    renderer: Any = api.renderer
    known: Any = _is_known  # its arguments are classes, which mypy finds not hashable
    return (
        known(type(api), type(renderer))
        and renderer.encoder_class is Encoder
        and not renderer.json_dumps_params
        and charset == "utf-8"
    )


@cache
def _by_ninja(model: Any) -> Writer:
    """For what only ninja's code can read."""
    field: Any = model.model_fields["response"]
    kind: Any = field.annotation
    is_schema = not field.metadata and isinstance(kind, type) and issubclass(kind, BaseModel)

    def validate(value: Any, context: Any) -> Any:
        if is_schema and isinstance(value, kind):
            return value
        return model.model_validate(ResponseObject(value), context=context).response

    annotated: Any = Annotated
    return Writer(None, validate, TypeAdapter(annotated[kind, field]).serializer, False)


def _asked(self: Operation, result: Any) -> tuple[Any, int, Any]:
    """The answer, its status and what is declared for it, as ninja finds them; nothing for what ninja answers itself."""
    # a redirect, or a status with its body
    if isinstance(result, HttpResponseBase) or (isinstance(result, tuple) and len(result) == 2):
        return result, 200, NOT_SET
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


def _made(self: Any, request: Any, value: Any, writer: Writer, context: dict[str, Any], is_known: bool) -> Any:
    """The JSON, by pydantic or by msgspec when the API is set to it; or the values, when they are for ninja to write."""
    if writer.plan:
        value = dictionaries(value, writer.plan)
    valid = writer.validate(value, context=context)
    options = {name: getattr(self, name) for name in _OPTIONS}
    renderer = self.api.renderer
    if is_known and type(renderer).render is Renderer.render:
        return writer.serializer.to_json(valid, **options, context=context, fallback=_fallback)
    if not (is_known and writer.is_loose and not any(options.values())):  # else msgspec takes it as it is
        valid = writer.serializer.to_python(valid, **options, context=context)
    return renderer.render(request, valid, response_status=context["response_status"]) if is_known else valid


def _found(self: Any, request: Any, value: Any, status: int, model: Any, is_known: bool) -> Any:
    context = {"request": request, "response_status": status}
    if found := _read(value, model, self.exclude_defaults):  # a dictionary does not know its defaults
        # a wrong value, for pydantic too, has the error of ninja's code
        with suppress(AttributeError, ValueError):
            return _made(self, request, *found, context, is_known)
    return _made(self, request, value, _by_ninja(model), context, is_known)


def _item(self: Any, item: Any, request: Any) -> str:
    """The JSON of an item in a stream."""
    is_known = _writes_json(self.api)
    made = _found(self, request, item, 200, self.stream_item_model, is_known)
    return made.decode() if is_known else _serialize_item(made)


def _answer(self: Operation, request: Any, result: Any, temporal_response: HttpResponse) -> Any:
    value, status, model = _asked(self, result)
    if model is NOT_SET or model is None:
        return _ninja(self, request, result, temporal_response)
    is_known = _writes_json(self.api, temporal_response.charset)
    content = write(model, value) if is_known and "msgspec" in sys.modules else None
    if content is None:
        content = _found(self, request, value, status, model, is_known)
    temporal_response.status_code = status
    if not is_known:
        return self.api.create_response(request, content, temporal_response=temporal_response)
    temporal_response.content = content
    return temporal_response


def apply() -> None:
    operation: Any = Operation
    operation._result_to_response = _answer
    operation._validate_stream_item = _item
