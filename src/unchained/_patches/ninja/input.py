"""
What a request sends, checked by pydantic in one go. Replaces `ParamModel.resolve` and `HeaderModel.get_request_data`
of ninja (1.8).

What ninja does: a body is read by Python's `json`, and each object in it is wrapped in Python code that is there to
read models of Django. For each request, it also looks at all the fields to know where each parameter goes, and makes
an object of all the headers.

Why it is a problem: what a client sends has no object of Django, so this code does nothing, for each object of each
request.

How ours works: pydantic gets the same schema without ninja's code (`_Direct`), and reads the JSON by itself where that
gives what `json` then pydantic give (`_in_json`). What each parameter is made of, and where a header is, are worked
out once. A schema that is not understood keeps ninja's way, see `unchained._answers.nodes`.

What it changes: what is refused is read again by ninja, whose errors are those that are known. So the validators of
the user may run twice for a wrong request, as they have no effect but their answer.
"""

import sys
from types import NoneType, SimpleNamespace
from typing import Any, NamedTuple, get_args

from django.http import HttpRequest
from django.http.request import HttpHeaders
from ninja.operation import Operation
from ninja.params.models import BodyModel, HeaderModel, ParamModel
from ninja.parser import Parser
from pydantic import ValidationError

from ..._answers.nodes import Left, closed, is_ninja, is_simple, opened, rebuilt, understood
from ..._answers.schemas import rebuilt_validator
from ..._keeping import with_its_class
from ..._structs import read
from ..own import replace

#: What it chooses depends on what is inside: it keeps ninja's code
_UNIONS = {"union", "tagged-union"}


class _Direct:
    """A schema of pydantic, without ninja's code where it does nothing."""

    def __init__(self, core: Any) -> None:
        self.found = 0
        self.unions = False
        self.core = self.of(core)

    def of(self, node: Any) -> Any:
        if node["type"] in _UNIONS:
            self.unions = True
            return node
        if is_ninja(node) and is_simple(node["function"]["function"].__self__):
            understood(node, "serialization")
            self.found += 1
            inner = self.of(node["schema"])
            return {**inner, "ref": node["ref"]} if "ref" in node else inner
        return rebuilt(node, self.of, "serialization")  # which has nothing to do with reading


@with_its_class
def _direct(model: Any) -> _Direct | None:
    """None when the schema has something that is not understood."""
    try:
        return _Direct(model.__pydantic_core_schema__)
    except Left:
        return None


@with_its_class
def _validator(model: Any) -> Any:
    """None when it would not differ from ninja's."""
    if not model.__pydantic_complete__ or not (direct := _direct(model)):
        return None
    if not direct.found or (direct.unions and direct.core["type"] == "definitions"):
        return None
    made = rebuilt_validator(direct.core)
    return made and made.validate_python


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
    """The same schema for JSON. Raises `Left` when a part of it might be read in another way."""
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
        raise Left
    made = rebuilt(node, _in_json, "serialization")
    # what is too large is an error for `json`'s integers only
    return {**made, "allow_inf_nan": False} if kind == "float" else made


class _Body(NamedTuple):
    read: Any
    #: that of the only parameter, which is the whole body
    name: str | None


@with_its_class
def _body(model: Any) -> _Body | None:
    """How to read a body without `json`."""
    usual: Any = BodyModel
    if (
        not (issubclass(model, BodyModel) and model.__pydantic_complete__)
        or model.get_request_data.__func__ is not usual.get_request_data.__func__
        or getattr(model, "__ninja_flatten_map__", None)
        or not (direct := _direct(model))
    ):
        return None
    try:
        core, definitions = opened(_in_json(direct.core))
    except Left:
        return None
    config = None
    if name := getattr(model, "__read_from_single_attr__", None):
        if core["type"] != "model" or core["schema"]["type"] != "model-fields":
            return None
        field = core["schema"]["fields"].get(name)
        if not field or field.get("validation_alias"):
            return None
        core, config = field["schema"], core.get("config")
    made = rebuilt_validator(closed(core, [*definitions.values()]), config)
    return _Body(made.validate_json, name) if made else None


_parse_body: Any = Parser.parse_body


def _read(cls: Any, request: Any, api: Any) -> Any:
    """The parameters in a JSON body, or None when `json` has to read it. Raises pydantic's error for a wrong one."""
    how = _body(cls)
    if how is None or getattr(api.parser.parse_body, "__func__", None) is not _parse_body or not request.body:
        return None
    value = how.read(request.body, context={"request": request})
    return {how.name: value} if how.name else value


class _Places(NamedTuple):
    #: the name of each parameter, those of the objects it is in, and its name there
    of: tuple[tuple[str, tuple[str, ...], str], ...]
    #: objects that are left out when nothing of them is sent
    optional: tuple[str, ...]


_map_data_paths: Any = ParamModel._map_data_paths
_map_data_path: Any = ParamModel._map_data_path


@with_its_class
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


@with_its_class
def _in_meta(cls: Any) -> tuple[tuple[str, str], ...]:
    return tuple((name, HttpHeaders.to_wsgi_name(name)) for name in cls.__ninja_flatten_map__)


def _sent_headers(cls: Any, request: Any, api: Any, path_params: Any) -> Any:
    """
    The headers that are declared. Replaces `HeaderModel.get_request_data` of ninja (1.8).

    ninja looks for each one in `request.headers`, for which Django (5.2 to 6.1) makes a dictionary of all the headers
    of the request. Here each is read where Django keeps it, `request.META`. A request with `headers` of its own, as
    in tests, is read by ninja's function.
    """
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
    """
    The parameters of a view from one place: body, query, path... Replaces `ParamModel.resolve` of ninja (1.8).

    ninja makes Python objects of what is sent, finds the place of each parameter, then checks them with its code
    around each schema. Here msgspec or pydantic reads the body by itself when it can, and the places are known. What
    is wrong is checked by ninja's validator, whose errors are those that are known: validators then run twice.
    """
    if "msgspec" in sys.modules and (found := read(cls, request, api)) is not None:
        return _given(found)
    validate = _validator(cls)
    try:
        if (known := _read(cls, request, api)) is not None:
            return _given(known)
    except ValidationError:
        validate = None
    data = cls.get_request_data(request, api, path_params)
    if data is None:
        return _given(cls())
    data = _placed(places, data) if (places := _places(cls)) else cls._map_data_paths(data)
    context = {"request": request}
    if validate:
        try:
            return _given(validate(data, context=context))
        except ValidationError:
            pass  # ninja's error is the one that is known
    return _given(cls.model_validate(data, context=context))


def apply() -> None:
    replace(ParamModel, "resolve", classmethod(_resolve), "ninja")
    replace(HeaderModel, "get_request_data", classmethod(_sent_headers), "ninja")
