"""
What a request sends, checked by pydantic in one go.

ninja wraps each object in Python code that is there to read models of Django. JSON, a query or
a form has none: pydantic gets the same schema without it.

It also reads a JSON body by itself, where that gives what `json` then pydantic give. Anything it
refuses is read again in the usual way, which says why.
"""

import sys
from functools import cache
from typing import Any, NamedTuple

from django.http import QueryDict
from django.utils.datastructures import MultiValueDict
from ninja import Schema
from ninja.params.models import BodyModel, ParamModel
from ninja.parser import Parser
from pydantic import ValidationError
from pydantic_core import SchemaValidator

from ._structs import read

_ninja: Any = vars(Schema)["_run_root_validator"].__func__
#: where a schema has others
_INSIDE = {"schema", "items_schema", "keys_schema", "values_schema", "extras_schema", "definitions", "steps"}


def is_ninja(node: Any) -> bool:
    """Whether this part of a schema of pydantic is the code that ninja puts around each of its own."""
    return node["type"] == "function-wrap" and getattr(node["function"]["function"], "__func__", None) is _ninja


def is_simple(schema: Any) -> bool:
    """Whether ninja's code gives pydantic what is in the object, and nothing else."""
    if schema._ninja_resolvers or schema.model_config.get("extra") or schema.model_config.get("validate_assignment"):
        return False
    validators = schema.__pydantic_decorators__.model_validators
    # one that runs before may count on what ninja gives
    if any(one.info.mode != "after" for name, one in validators.items() if name != "_run_root_validator"):
        return False
    return all(isinstance(field.validation_alias, str | None) for field in schema.model_fields.values())


class _Direct:
    """A schema of pydantic, without ninja's code where it does nothing."""

    def __init__(self, core: Any) -> None:
        self.found = 0
        self.unions = False
        self.core = self.of(core)

    def of(self, node: Any) -> Any:
        if isinstance(node, list | tuple):
            return type(node)(map(self.of, node))
        if not isinstance(node, dict):
            return node
        kind = node.get("type")
        if kind in ("union", "tagged-union"):
            self.unions = True  # what it chooses depends on what is inside
            return node
        if kind == "function-wrap" and is_ninja(node) and is_simple(node["function"]["function"].__self__):
            self.found += 1
            inner = self.of(node["schema"])
            return {**inner, "ref": node["ref"]} if "ref" in node else inner
        return {
            name: {key: self.of(field) for key, field in value.items()}
            if name == "fields" and isinstance(value, dict)
            else self.of(value)
            if name in _INSIDE
            else value
            for name, value in node.items()
        }


#: pydantic takes the validator a class already has, with ninja's code, unless told otherwise
_CAN_REBUILD = "_use_prebuilt" in (SchemaValidator.__text_signature__ or "")


def validator(core: Any) -> Any:
    make: Any = SchemaValidator
    return make(core, _use_prebuilt=False).validate_python if _CAN_REBUILD else None


@cache
def _validator(model: Any) -> Any:
    """None when it would not differ from ninja's."""
    if not model.__pydantic_complete__:
        return None
    direct = _Direct(model.__pydantic_core_schema__)
    if not direct.found or (direct.unions and direct.core["type"] == "definitions"):
        return None
    return validator(direct.core)


#: What pydantic reads alike in JSON and in what `json` makes of it. Not a union, which may choose another way
_ALIKE = {
    *("any", "bool", "bytes", "date", "datetime", "enum", "float", "int", "literal", "none", "str", "time"),
    *("timedelta", "uuid", "default", "definition-ref", "definitions", "dict", "frozenset", "list", "model"),
    *("model-field", "model-fields", "nullable", "set", "tuple", "function-before", "function-after"),
    "function-wrap",
}


#: Options that count more, or in another way, in JSON
_CHANGES = {"strict", "coerce_numbers_to_str", "val_json_bytes"}


def _in_json(node: Any) -> Any:
    """The same schema for JSON, or None when a part of it might be read in another way."""
    kind, function = node["type"], node.get("function")
    if (
        kind not in _ALIKE
        or node.get("strict")  # a date is then a text in JSON, and never one otherwise
        or node.get("coerce_numbers_to_str")
        or node.get("custom_init")
        or any((node.get("config") or {}).get(option) for option in _CHANGES)
        or (function and function["type"] != "no-info")  # it can tell whether it is JSON
        or not isinstance(node.get("validation_alias"), str | None)
    ):
        return None
    found = {**node}
    if kind == "float":
        found["allow_inf_nan"] = False  # what is too large is an error for `json`'s integers only
    for name in _INSIDE & node.keys():
        many = isinstance(node[name], list | tuple)
        inside = [_in_json(one) for one in (node[name] if many else [node[name]])]
        if None in inside:
            return None
        found[name] = inside if many else inside[0]
    if "fields" in node:
        found["fields"] = {name: _in_json(field) for name, field in node["fields"].items()}
        if None in found["fields"].values():
            return None
    return found


class _Body(NamedTuple):
    read: Any
    #: that of the only parameter, which is the whole body
    name: str | None


@cache
def _body(model: Any) -> _Body | None:
    """How to read a body without `json`."""
    usual: Any = BodyModel
    if (
        not (issubclass(model, BodyModel) and model.__pydantic_complete__ and _CAN_REBUILD)
        or model.get_request_data.__func__ is not usual.get_request_data.__func__
        or getattr(model, "__ninja_flatten_map__", None)
        or (core := _in_json(_Direct(model.__pydantic_core_schema__).core)) is None
    ):
        return None
    if name := getattr(model, "__read_from_single_attr__", None):
        inner, definitions = core, None
        if core["type"] == "definitions":
            inner, definitions = core["schema"], core["definitions"]
        if inner["type"] != "model" or inner["schema"]["type"] != "model-fields":
            return None
        field = inner["schema"]["fields"].get(name)
        if not field or field.get("validation_alias"):
            return None
        core, config = field["schema"], inner.get("config")
        if definitions:
            core = {"type": "definitions", "schema": core, "definitions": definitions}
    else:
        config = None
    make: Any = SchemaValidator
    return _Body(make(core, config, _use_prebuilt=False).validate_json, name)


_parse_body: Any = Parser.parse_body


def _read(cls: Any, request: Any, api: Any) -> Any:
    """The parameters in a JSON body, or None to read it in the usual way."""
    how = _body(cls)
    if how is None or getattr(api.parser.parse_body, "__func__", None) is not _parse_body or not request.body:
        return None
    try:
        value = how.read(request.body, context={"request": request})
    except ValidationError:
        return None
    return {how.name: value} if how.name else value


_map_data_paths: Any = ParamModel._map_data_paths


@cache
def _flat(cls: Any) -> dict[str, str] | None:
    """The names of parameters that are not in a schema."""
    paths = getattr(cls, "__ninja_flatten_map__", None)
    if not paths or cls._map_data_paths.__func__ is not _map_data_paths.__func__ or max(map(len, paths.values())) > 1:
        return None
    return {key: path[0] for key, path in paths.items()}


def _resolve(cls: Any, request: Any, api: Any, path_params: Any) -> Any:
    if "msgspec" in sys.modules and (found := read(cls, request, api)) is not None:
        return found
    if (known := _read(cls, request, api)) is not None:
        return known
    data = cls.get_request_data(request, api, path_params)
    if data is None:
        return cls()
    if names := _flat(cls):
        data = {name: value for key, name in names.items() if (value := data.get(key)) is not None}
    else:
        data = cls._map_data_paths(data)
    context = {"request": request}
    if validate := _validator(cls):
        try:
            return validate(data, context=context)
        except ValidationError:
            pass  # ninja's error is the one that is known
    return cls.model_validate(data, context=context)


_appendlist: Any = QueryDict.appendlist


def _append(self: Any, key: Any, value: Any) -> None:
    """Django's, without what it does for bytes and for classes that change its other methods."""
    if type(key) is str and type(value) is str and type(self) is QueryDict and self._mutable:
        lists: Any = MultiValueDict
        if key in self:
            lists._getlist(self, key).append(value)
        else:
            lists.setlist(self, key, [value])
    else:
        _appendlist(self, key, value)


def ask_directly() -> None:
    query: Any = QueryDict
    query.appendlist = _append
    model: Any = ParamModel
    model.resolve = classmethod(_resolve)
