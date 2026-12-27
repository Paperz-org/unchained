"""
What a request sends, checked by pydantic in one go.

ninja wraps each object in Python code that is there to read models of Django. JSON, a query or
a form has none: pydantic gets the same schema without it.

It also reads a JSON body by itself, where that gives what `json` then pydantic give. Anything it
refuses is read again in the usual way, which says why.

What each parameter is made of, and where a header is, are worked out once.
"""

import sys
from functools import cache
from types import NoneType, SimpleNamespace
from typing import Any, NamedTuple, get_args

from django.http import HttpRequest
from django.http.request import HttpHeaders
from ninja import Schema
from ninja.operation import Operation
from ninja.params.models import BodyModel, HeaderModel, ParamModel
from ninja.parser import Parser
from pydantic import ValidationError
from pydantic_core import SchemaValidator

from ..._structs import read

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


class _Places(NamedTuple):
    #: the name of each parameter, those of the objects it is in, and its name there
    of: tuple[tuple[str, tuple[str, ...], str], ...]
    #: objects that are left out when nothing of them is sent
    optional: tuple[str, ...]


_map_data_paths: Any = ParamModel._map_data_paths
_map_data_path: Any = ParamModel._map_data_path


@cache
def _places(cls: Any) -> _Places | None:
    """Where each parameter goes: ninja looks at all the fields for each request."""
    paths = getattr(cls, "__ninja_flatten_map__", None)
    if (
        not paths
        or cls._map_data_paths.__func__ is not _map_data_paths.__func__
        or cls._map_data_path.__func__ is not _map_data_path.__func__
    ):
        return None
    fields = {field.alias or name: field.annotation for name, field in cls.model_fields.items()}
    optional = (name for name, kind in fields.items() if NoneType in get_args(kind))
    return _Places(tuple((key, tuple(path[:-1]), path[-1]) for key, path in paths.items()), tuple(optional))


def _placed(places: _Places, sent: Any) -> dict[str, Any]:
    found: dict[str, Any] = {}
    empty = {*places.optional}
    for key, above, name in places.of:
        value = sent.get(key)
        inside = found
        for one in above:
            inside = inside.setdefault(one, {})
        if value is not None:
            inside[name] = value
            empty.discard(above[0] if above else name)
    for name in empty:
        found.pop(name, None)
    return found


_headers: Any = vars(HeaderModel)["get_request_data"].__func__


@cache
def _in_meta(cls: Any) -> tuple[tuple[str, str], ...]:
    return tuple((name, HttpHeaders.to_wsgi_name(name)) for name in cls.__ninja_flatten_map__)


def _sent_headers(cls: Any, request: Any, api: Any, path_params: Any) -> Any:
    """Those that are declared, from where Django keeps them: `request.headers` makes an object of all of them."""
    if "headers" in vars(request) or getattr(type(request), "headers", None) is not HttpRequest.headers:
        return _headers(cls, request, api, path_params)
    sent = request.META
    return {name: sent[place] for name, place in _in_meta(cls) if place in sent}


def _reads_objects() -> bool:
    """Whether ninja reads the `__dict__` of what is returned here, and not the object as a mapping."""
    operation: Any = Operation
    return "__dict__" in operation._get_values.__code__.co_names


def _given(found: Any) -> Any:
    """
    The parameters by name. ninja gives them to `dict.update`, for which a model of pydantic makes a pair of each.

    https://github.com/vitalik/django-ninja/pull/1859 makes it read the `__dict__`: nothing is left to do then.
    """
    if _READS_OBJECTS:
        return SimpleNamespace(**found) if type(found) is dict else found
    return found if type(found) is dict or found.__pydantic_extra__ else vars(found)


_READS_OBJECTS = _reads_objects()


def _resolve(cls: Any, request: Any, api: Any, path_params: Any) -> Any:
    if "msgspec" in sys.modules and (found := read(cls, request, api)) is not None:
        return _given(found)
    if (known := _read(cls, request, api)) is not None:
        return _given(known)
    data = cls.get_request_data(request, api, path_params)
    if data is None:
        return _given(cls())
    data = _placed(places, data) if (places := _places(cls)) else cls._map_data_paths(data)
    context = {"request": request}
    if validate := _validator(cls):
        try:
            return _given(validate(data, context=context))
        except ValidationError:
            pass  # ninja's error is the one that is known
    return _given(cls.model_validate(data, context=context))


def apply() -> None:
    model: Any = ParamModel
    model.resolve = classmethod(_resolve)
    headers: Any = HeaderModel
    headers.get_request_data = classmethod(_sent_headers)
