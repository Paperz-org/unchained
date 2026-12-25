"""
The objects of Django as JSON, in one go when pydantic can read them by itself.

ninja calls Python code for each object, then makes dictionaries, then JSON.
"""

import json
from functools import cache
from inspect import getattr_static
from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import Model, QuerySet
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.http import HttpResponse
from ninja import NinjaAPI, Schema
from ninja.operation import Operation
from ninja.renderers import JSONRenderer
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError, SchemaSerializer

from ._asking import is_ninja, is_simple, validator
from ._reading import is_column

_ninja: Any = Operation._result_to_response
_NATIVE = {"int", "float", "bool", "str"}


class Direct(NamedTuple):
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
        case "nullable" | "default" | "function-before":
            return _types(schema["schema"])
        case "list":
            return _types(schema.get("items_schema", {"type": "any"}))
        case "model":
            inside = schema["schema"]
            if inside["type"] != "model-fields" or inside.get("computed_fields"):
                return {"any"}
            return set[str]().union(*(_types(field["schema"]) for field in inside["fields"].values()))
    return {schema["type"]}


def _all(manager: Any) -> list[Any]:
    return list(manager.all())


class _Left(Exception):
    """What ninja does and this does not: a method of the schema, a property, a relation of another package..."""


class _Reader:
    """The schema of an answer, for pydantic to read models of Django without ninja's code around each."""

    def __init__(self, definitions: Any) -> None:
        self.definitions = {one["ref"]: one for one in definitions}
        self.open: list[str] = []

    def object(self, node: Any, kind: Any) -> Any:
        """A schema of ninja, for an object of `kind`."""
        if node["type"] == "definition-ref":
            ref = node["schema_ref"]
            if ref in self.open or "serialization" in node:
                raise _Left
            self.open.append(ref)
            try:
                return self.object(self.definitions[ref], kind)
            finally:
                self.open.pop()
        if node["type"] in ("nullable", "default"):
            return {**node, "schema": self.object(node["schema"], kind)}
        if not is_ninja(node) or "serialization" in node:
            raise _Left
        schema, model = node["function"]["function"].__self__, node["schema"]
        validators = {*schema.__pydantic_decorators__.model_validators}
        if validators != {"_run_root_validator"} or not is_simple(schema):
            raise _Left
        if model["type"] != "model" or model["schema"]["type"] != "model-fields":
            raise _Left
        inside = model["schema"]
        fields = {
            name: {**field, "schema": self.field(field["schema"], kind, field.get("validation_alias", name))}
            for name, field in inside["fields"].items()
        }
        # what is used twice is written twice
        return {name: value for name, value in model.items() if name != "ref"} | {
            "schema": {**inside, "fields": fields}
        }

    def field(self, node: Any, kind: Any, name: str) -> Any:
        if is_column(kind, name):
            if self.definitions and "definition-ref" in repr(node):
                raise _Left
            return node
        relation: Any = getattr_static(kind, name, None)
        # not what inherits from them, which may give something else
        if type(relation) in (ForwardManyToOneDescriptor, ForwardOneToOneDescriptor):
            return self.object(node, relation.field.remote_field.model)
        if type(relation) is ReverseOneToOneDescriptor:
            return self.object(node, relation.related.related_model)
        if type(relation) is ManyToManyDescriptor:
            return self.many(node, relation.rel.related_model if relation.reverse else relation.rel.model)
        if type(relation) is ReverseManyToOneDescriptor:
            return self.many(node, relation.rel.related_model)
        raise _Left

    def many(self, node: Any, kind: Any) -> Any:
        if node["type"] in ("nullable", "default"):
            return {**node, "schema": self.many(node["schema"], kind)}
        if node["type"] != "list" or "items_schema" not in node or "serialization" in node:
            raise _Left
        items = {**node, "items_schema": self.object(node["items_schema"], kind)}
        return {"type": "function-before", "function": {"type": "no-info", "function": _all}, "schema": items}


@cache
def _declared(response_model: Any) -> tuple[Any, bool] | None:
    """The schema of a response, and whether it is a list of it."""
    field = response_model.model_fields["response"]
    many = get_origin(field.annotation) is list
    schema: Any = get_args(field.annotation)[0] if many else field.annotation
    if field.metadata or not (isinstance(schema, type) and issubclass(schema, Schema)):
        return None
    return (schema, many) if schema.__pydantic_complete__ else None


@cache
def _direct(schema: Any, many: bool, kind: Any) -> Direct | None:
    """How to answer with objects of a model."""
    core: Any = schema.__pydantic_core_schema__
    definitions = core["definitions"] if core["type"] == "definitions" else []
    try:
        model = _Reader(definitions).object(core["schema"] if definitions else core, kind)
    except _Left:
        return None
    whole: Any = {"type": "list", "items_schema": model} if many else model
    if (validate := validator(whole)) is None:
        return None
    types = _types(model)
    return Direct(validate, SchemaSerializer(whole), types <= _NATIVE, "float" in types)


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
        declared = _declared(model) if isinstance(status, int) and isinstance(model, type) else None
        if declared and declared[1] is not isinstance(result, Model):
            values: Any = result if isinstance(result, Model) else [*result]
            kinds: list[Any] = [type(result)] if isinstance(result, Model) else [*{*map(type, values)}]
            direct = _direct(*declared, kinds[0]) if len(kinds) == 1 and issubclass(kinds[0], Model) else None
            if direct:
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
    return _ninja(self, request, result, temporal_response)


def answer_directly() -> None:
    operation: Any = Operation
    operation._result_to_response = _answer
