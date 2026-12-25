"""
The objects of Django as JSON, in one go when pydantic can read them by itself.

ninja calls Python code for each object, then makes dictionaries, then JSON.
"""

import json
from functools import cache
from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import Model, QuerySet
from django.http import HttpResponse
from ninja import NinjaAPI, Schema
from ninja.operation import Operation
from ninja.renderers import JSONRenderer
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError, SchemaSerializer, SchemaValidator

from ._reading import is_plain

_ninja: Any = Operation._result_to_response
_NATIVE = {"int", "float", "bool", "str"}


class Direct(NamedTuple):
    schema: Any
    many: bool
    validate: Any
    serializer: Any
    #: whether `json` and pydantic write its values alike: they don't for dates
    native: bool
    floats: bool


def _types(schema: Any) -> set[str]:
    """Those of the values in a field."""
    if "serialization" in schema:
        return {"any"}
    match schema["type"]:
        case "nullable" | "default":
            return _types(schema["schema"])
        case "list":
            return _types(schema.get("items_schema", {"type": "any"}))
    return {schema["type"]}


@cache
def _direct(response_model: Any) -> Direct | None:
    """For a response declared as a schema or a list of it."""
    field = response_model.model_fields["response"]
    many = get_origin(field.annotation) is list
    schema: Any = get_args(field.annotation)[0] if many else field.annotation
    if field.metadata or not (isinstance(schema, type) and issubclass(schema, Schema)):
        return None
    core: Any = schema.__pydantic_core_schema__
    if not schema.__pydantic_complete__ or core["type"] != "function-wrap" or "serialization" in core:
        return None
    # without ninja's own validator, that `is_plain` finds useless
    model = core["schema"]
    if model["type"] != "model" or model["schema"]["type"] != "model-fields":
        return None
    fields: Any = model["schema"]
    types = set[str]().union(*(_types(one["schema"]) for one in fields["fields"].values()))
    native = "serialization" not in model and not fields.get("computed_fields") and types <= _NATIVE
    whole: Any = {"type": "list", "items_schema": model} if many else model
    return Direct(
        schema, many, SchemaValidator(whole).validate_python, SchemaSerializer(whole), native, "float" in types
    )


@cache
def _is_usual(api: Any, renderer: Any) -> bool:
    """Whether the API writes JSON as `json` does, but for the types it doesn't know."""
    encoder = getattr(renderer, "encoder_class", object)
    return (
        api.create_response is NinjaAPI.create_response
        and renderer.render is JSONRenderer.render
        and all(
            getattr(encoder, name) is getattr(json.JSONEncoder, name) for name in ("__init__", "encode", "iterencode")
        )
    )


def _answer(self: Operation, request: Any, result: Any, temporal_response: HttpResponse) -> Any:
    models: Any = self.response_models
    if len(models) == 1 and isinstance(result, Model | list | QuerySet):
        [(status, model)] = models.items()
        direct = _direct(model) if isinstance(status, int) and isinstance(model, type) else None
        if direct and direct.many is not isinstance(result, Model):
            values: Any = result if isinstance(result, Model) else [*result]
            kinds: list[Any] = [*{*map(type, values)}] if direct.many else [type(result)]
            if len(kinds) == 1 and is_plain(direct.schema, kinds[0]):
                context = {"request": request, "response_status": status}
                options = {
                    "by_alias": self.by_alias,
                    "exclude_unset": self.exclude_unset,
                    "exclude_defaults": self.exclude_defaults,
                    "exclude_none": self.exclude_none,
                    "context": context,
                }
                renderer: Any = self.api.renderer
                usual: Any = _is_usual  # its arguments are classes, which mypy finds not hashable
                to_json = (
                    direct.native
                    and usual(type(self.api), type(renderer))
                    and not renderer.json_dumps_params
                    and temporal_response.charset == "utf-8"
                )
                try:
                    valid = direct.validate(values, context=context)
                    content = direct.serializer.to_json(valid, **options) if to_json else None
                    # a null may be an infinite number, that `json` writes
                    if content is None or (direct.floats and b"null" in content):
                        to_json = False
                        content = direct.serializer.to_python(valid, **options)
                except (ValidationError, PydanticSerializationError):
                    pass  # ninja's error is the one that is known
                else:
                    temporal_response.status_code = status
                    if not to_json:
                        return self.api.create_response(request, content, temporal_response=temporal_response)
                    temporal_response.content = content
                    return temporal_response
            result = values
    return _ninja(self, request, result, temporal_response)


def answer_directly() -> None:
    operation: Any = Operation
    operation._result_to_response = _answer
