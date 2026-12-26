"""
The objects of Django as JSON, in one go when pydantic can read them by itself.

ninja calls Python code for each object, then makes dictionaries, then JSON.
"""

import json
import sys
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
from pydantic_core import PydanticSerializationError, SchemaSerializer, SchemaValidator

from ..._rows import Rows
from ..._structs import write
from ..._writing import ordinary
from ..django.models import columns, is_column
from ..django.prefetch import list_of
from .input import is_ninja, is_simple, validator

_ninja: Any = Operation._result_to_response
_NATIVE = {"int", "float", "bool", "str"}


class Direct(NamedTuple):
    validate: Any
    serializer: Any
    #: the same for the values of a row alone, when the answer has nothing else
    row: tuple[Any, Any] | None
    #: whether `json` and pydantic write its values alike: they don't for dates
    native: bool
    floats: bool
    #: whether it may hold values of any type
    is_loose: bool = False


def _types(schema: Any) -> set[str]:
    """Those of the values in a field."""
    if "serialization" in schema:
        return {"any"}
    match schema["type"]:
        case "nullable" | "default" | "function-before":
            return _types(schema["schema"])
        case "list":
            return _types(schema.get("items_schema", {"type": "any"}))
        case "dict" if schema.get("keys_schema", {"type": "any"})["type"] == "str":
            return _types(schema.get("values_schema", {"type": "any"}))
        case "model":
            inside = schema["schema"]
            if inside["type"] != "model-fields" or inside.get("computed_fields"):
                return {"any"}
            return set[str]().union(*(_types(field["schema"]) for field in inside["fields"].values()))
    return {schema["type"]}


def _listed(found: Any) -> list[Any]:
    return found if type(found) is list else list(found.all())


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
            name: self.read(field, kind, field.get("validation_alias", name))
            for name, field in inside["fields"].items()
        }
        # what is used twice is written twice
        return {name: value for name, value in model.items() if name != "ref"} | {
            "schema": {**inside, "fields": fields}
        }

    def read(self, field: Any, kind: Any, name: str) -> Any:
        read = {**field, "schema": self.field(field["schema"], kind, name)}
        if isinstance(getattr_static(kind, name, None), ReverseManyToOneDescriptor) and (found := list_of(kind, name)):
            read["validation_alias"] = found
        return read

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
        return {"type": "function-before", "function": {"type": "no-info", "function": _listed}, "schema": items}


@cache
def _declared(response_model: Any) -> tuple[Any, bool] | None:
    """The schema of a response, and whether it is a list of it."""
    field = response_model.model_fields["response"]
    many = get_origin(field.annotation) is list
    schema: Any = get_args(field.annotation)[0] if many else field.annotation
    if field.metadata or not (isinstance(schema, type) and issubclass(schema, Schema)):
        return None
    return (schema, many) if schema.__pydantic_complete__ else None


def _row(model: Any, kind: Any, many: bool) -> tuple[Any, Any] | None:
    """
    To read the dictionary where an object of Django has its columns, and make no object of the schema.

    One that is not loaded is missing there: the object is then read as usual, which loads it.
    """
    if (
        columns(kind) is None
        or kind.__getattribute__ is not object.__getattribute__
        or model["type"] != "model"
        or any(model.get(option) for option in ("custom_init", "post_init", "serialization"))
        or model["schema"].get("computed_fields")
    ):
        return None
    fields = {}
    for name, field in model["schema"]["fields"].items():
        inside = field["schema"]
        # one that writes itself may be a method, and gets the object
        if not is_column(kind, field.get("validation_alias", name)) or "'serialization'" in repr(inside):
            return None
        if inside["type"] == "default":
            if inside.get("on_error", "raise") != "raise":
                return None
            inside = inside["schema"]
        fields[name] = {
            **{option: value for option, value in field.items() if option != "frozen"},
            "type": "typed-dict-field",
            "schema": inside,
            "required": True,
        }
    whole: Any = {"type": "typed-dict", "fields": fields}
    if "config" in model:
        whole["config"] = model["config"]
    if many:
        whole = {"type": "list", "items_schema": whole}
    read: Any = SchemaValidator
    write: Any = SchemaSerializer
    return read(whole).validate_python, write(whole)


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
    return Direct(validate, SchemaSerializer(whole), _row(model, kind, many), types <= _NATIVE, "float" in types)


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


#: What pydantic treats alike whether ninja is there or not.
_PLAIN = {"any", "bool", "date", "datetime", "decimal", "float", "int", "none", "str", "time", "timedelta", "uuid"}


def _is_plain(schema: Any) -> bool:
    if "serialization" in schema:
        return False
    inside = [schema[name] for name in ("schema", "items_schema", "keys_schema", "values_schema") if name in schema]
    return schema["type"] in _PLAIN | {"nullable", "list", "dict"} and all(map(_is_plain, inside))


@cache
def _plain(response_model: Any) -> Direct | None:
    """For a response declared without a schema: `dict`, `list[int]`, `str`..."""
    core = response_model.__pydantic_core_schema__
    while core["type"] != "model":
        if not is_ninja(core):
            return None
        core = core["schema"]
    schema, config = core["schema"]["fields"]["response"]["schema"], core.get("config")
    if response_model.model_fields["response"].metadata or not _is_plain(schema):
        return None
    types = _types(schema)
    make: Any = SchemaValidator
    return Direct(
        make(schema, config).validate_python,
        SchemaSerializer(schema, config),
        None,
        types <= _NATIVE,
        "float" in types,
        not types.isdisjoint({"any", "dict"}),
    )


def _for(result: Any, status: Any, model: Any) -> tuple[Any, Direct] | None:
    """What to write, read once if it is a query, and how."""
    if not (isinstance(status, int) and isinstance(model, type)):
        return None
    if type(result) in (dict, list, str, int, float, bool) and (direct := _plain(model)):
        return result, direct
    if not isinstance(result, Model | list | QuerySet):
        return None
    declared = _declared(model)
    if not declared or declared[1] is isinstance(result, Model):
        return None
    if type(result) is Rows:
        direct = _direct(declared[0], True, result.model)
        return (result, direct) if direct else None
    values: Any = result if isinstance(result, Model) else [*result]
    kinds: list[Any] = [type(result)] if isinstance(result, Model) else [*{*map(type, values)}]
    direct = _direct(*declared, kinds[0]) if len(kinds) == 1 and issubclass(kinds[0], Model) else None
    return (values, direct) if direct else None


def _writes_json(api: Any, temporal_response: HttpResponse) -> bool:
    renderer: Any = api.renderer
    usual: Any = _is_usual  # its arguments are classes, which mypy finds not hashable
    return usual(type(api), type(renderer)) and not renderer.json_dumps_params and temporal_response.charset == "utf-8"


def _as_rows(values: Any) -> Any:
    if type(values) is Rows:
        return values
    return [*map(vars, values)] if type(values) is list else vars(values)


def _answer(self: Operation, request: Any, result: Any, temporal_response: HttpResponse) -> Any:
    models: Any = self.response_models
    [(status, model), *others] = models.items()
    content: Any = None
    if (
        "msgspec" in sys.modules
        and isinstance(status, int)
        and not others
        and _writes_json(self.api, temporal_response)
        and (content := write(model, result)) is not None
    ):
        temporal_response.status_code = status
        temporal_response.content = content
        return temporal_response
    found = None if others else _for(result, status, model)
    if not found:
        return _ninja(self, request, result, temporal_response)
    values, direct = found
    context = {"request": request, "response_status": status}
    options = {
        "by_alias": self.by_alias,
        "exclude_unset": self.exclude_unset,
        "exclude_defaults": self.exclude_defaults,
        "exclude_none": self.exclude_none,
        "context": context,
    }
    to_json = direct.native and _writes_json(self.api, temporal_response)
    try:
        serializer = direct.serializer
        valid = None
        if direct.row and not self.exclude_defaults:
            validate, serializer = direct.row
            try:
                valid = validate(_as_rows(values), context=context)
            except ValidationError:
                serializer = direct.serializer
        if valid is None:
            valid = direct.validate(values, context=context)
        content = serializer.to_json(valid, **options) if to_json else None
        # a null may be an infinite number, that `json` writes
        if content is None or (direct.floats and b"null" in content):
            to_json = False
            if direct.is_loose and _writes_json(self.api, temporal_response) and (content := ordinary(valid)):
                to_json = True
            else:
                content = serializer.to_python(valid, **options)
    except (ValidationError, PydanticSerializationError):
        # ninja's error is the one that is known
        return _ninja(self, request, result, temporal_response)
    temporal_response.status_code = status
    if not to_json:
        return self.api.create_response(request, content, temporal_response=temporal_response)
    temporal_response.content = content
    return temporal_response


def apply() -> None:
    operation: Any = Operation
    operation._result_to_response = _answer
