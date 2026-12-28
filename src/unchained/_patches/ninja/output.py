"""
Answers become JSON in one go. Replaces `Operation._result_to_response` and `Operation._validate_stream_item` of
ninja (1.8), for an answer and for each item of a stream.

What ninja does: it wraps the answer and each object inside in Python code (`DjangoGetter`), that pydantic calls for
each attribute. pydantic makes objects of the schemas, `model_dump` turns these into dictionaries, and Python's `json`
writes them.

Why it is a problem: a list of 100 objects is read, made and copied several times, one attribute at a time. This is
most of the time of such a request, once its query is done.

How ours works: a schema is prepared once for what a view returns (`unchained._answers`). Then each answer takes two
steps, checking and writing, and pydantic does each in one call: `to_json` writes the text directly. An answer that is
not understood is checked by ninja's code, and written in the same way.

What it changes:

- Dates, durations and the like have the formats of pydantic, not those of Django.
- pydantic knows that it writes JSON: a serializer with `when_used="json"` runs, as in FastAPI, and not with ninja.
- Code of the user runs once to write an answer. When a check fails, ninja checks again to give the error that is
  known, so validators may run twice for a wrong answer.
- An API or a renderer that has its own `create_response` or `render` gets values, as with ninja.
"""

import sys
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

from ..._answers.plans import Rows
from ..._answers.schemas import Refused, Writer, holds_data, of_objects, of_page, of_values
from ..._answers.views import Page
from ..._keeping import with_its_class
from ..._structs import write
from ...routing import OURS, Encoder, Renderer
from ..own import replace

_ninja: Any = Operation._result_to_response
_fallback = Encoder().default
#: What pydantic reads as ninja does; a subclass may have its own way to give what is inside
_VALUES = {dict, list, str, int, float, bool, Page}
_OPTIONS = ("by_alias", "exclude_unset", "exclude_defaults", "exclude_none")


def _is_ours(renderer: Any) -> bool:
    """Whether a renderer writes JSON as unchained does. It is asked as it is now: one can be changed at any time."""
    return (
        getattr(renderer.render, "__func__", None) in OURS
        and renderer.encoder_class is Encoder
        and not renderer.json_dumps_params
    )


def _is_direct(api: Any, charset: str = "utf-8") -> bool:
    """Whether the JSON is the whole answer: an API can put something around it."""
    is_usual = getattr(api.create_response, "__func__", None) is NinjaAPI.create_response
    return is_usual and charset == "utf-8" and _is_ours(api.renderer)


@with_its_class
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
    return Writer(None, validate, TypeAdapter(annotated[kind, field]).serializer, holds_data(model))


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


def _page(result: Any, model: Any, makes_objects: bool) -> tuple[Any, Writer] | None:
    """The same for a dictionary that holds lists of objects."""
    if type(result) is Page:
        (attribute,) = (key for key, value in result.items() if type(value) is list)
        writer = of_page(model, ((attribute, result.model),), makes_objects)
        return (result, writer) if writer else None
    lists = {key: [*value] for key, value in result.items() if isinstance(value, list | QuerySet) and value}
    held = {key: kinds.pop() for key, value in lists.items() if len(kinds := {*map(type, value)}) == 1}
    held = {key: kind for key, kind in held.items() if issubclass(kind, Model)}
    found = of_page(model, tuple(held.items()), makes_objects) if held else None
    return ({**result, **lists}, found) if found else None


def _read(result: Any, model: Any, makes_objects: bool) -> tuple[Any, Writer] | None:
    """What to write, with the objects read once if it is a query, and how."""
    if type(result) is Rows:
        writer = of_objects(model, result.model, True, makes_objects)
        return (result, writer) if writer else None
    if isinstance(result, QuerySet):
        result = [*result]
    many = type(result) is list
    kinds = {*map(type, result)} if many else {type(result)}
    kind: Any = kinds.pop() if len(kinds) == 1 else None
    if kind and issubclass(kind, Model):
        writer = of_objects(model, kind, many, makes_objects)
        return (result, writer) if writer else None
    if any(issubclass(one, Model) for one in kinds):
        return None
    writer = of_values(model) if type(result) in _VALUES else None
    may_hold = type(result) in (dict, Page) and not (writer and writer.is_data)
    if may_hold and (page := _page(result, model, makes_objects)):
        return page
    return (result, writer) if writer else None


def _checked(self: Any, value: Any, model: Any, context: dict[str, Any]) -> tuple[Any, Writer]:
    """What to write, and how. A wrong value is checked again by ninja, for its error is the one that is known."""
    if found := _read(value, model, self.exclude_defaults):  # a dictionary does not know its defaults
        ready, writer = found
        try:
            return writer.checked(ready, context), writer
        except Refused:
            pass
    writer = _by_ninja(model)
    return writer.validate(value, context=context), writer


def _written(self: Any, request: Any, value: Any, writer: Writer, context: dict[str, Any], is_direct: bool) -> Any:
    """The JSON, or values when something else than unchained does more with them. This runs once: it may run code."""
    api, serializer = self.api, writer.serializer
    has_options = self.by_alias or self.exclude_unset or self.exclude_defaults or self.exclude_none
    # values without a schema have the formats of the renderer; pydantic writes schemas, whatever the renderer
    if is_direct and writer.is_data and not has_options and api.renderer.render.__func__ is not Renderer.render:
        return api.renderer.render(request, value, response_status=context["response_status"])
    options: dict[str, Any] = {"by_alias": self.by_alias, "context": context, "fallback": _fallback}
    if has_options:
        options |= {name: getattr(self, name) for name in _OPTIONS}
    if is_direct:
        return serializer.to_json(value, **options)
    mode = "json" if not writer.is_data and _is_ours(api.renderer) else "python"
    return serializer.to_python(value, mode=mode, **options)


def _item(self: Any, item: Any, request: Any) -> str:
    """
    The JSON of an item in a stream. Replaces `Operation._validate_stream_item` of ninja (1.8).

    ninja makes an object of the schema for each item, then a dictionary, that `json` writes. Here an item is an answer
    like any other. Its text has no spaces after `:` and `,`, and characters are not escaped.
    """
    is_direct = _is_direct(self.api)
    context = {"request": request, "response_status": 200}
    made = _written(self, request, *_checked(self, item, self.stream_item_model, context), context, is_direct)
    return made.decode() if is_direct else _serialize_item(made)


def _answer(self: Operation, request: Any, result: Any, temporal_response: HttpResponse) -> Any:
    """
    The response of a view. Replaces `Operation._result_to_response` of ninja (1.8).

    ninja checks the value in Python code that runs for each attribute, dumps it, and gives it to its renderer. Here it
    is checked by pydantic alone when its schema allows it, and written in one call. What has no declared response, and
    responses of Django, are still for ninja's function. See above for what changes.
    """
    value, status, model = _asked(self, result)
    if model is NOT_SET or model is None:
        return _ninja(self, request, result, temporal_response)
    is_direct = _is_direct(self.api, temporal_response.charset)
    content = write(model, value) if is_direct and "msgspec" in sys.modules else None
    if content is None:
        context = {"request": request, "response_status": status}
        content = _written(self, request, *_checked(self, value, model, context), context, is_direct)
    temporal_response.status_code = status
    if not is_direct:
        return self.api.create_response(request, content, temporal_response=temporal_response)
    temporal_response.content = content
    return temporal_response


def apply() -> None:
    replace(Operation, "_result_to_response", _answer, "ninja")
    replace(Operation, "_validate_stream_item", _item, "ninja")
