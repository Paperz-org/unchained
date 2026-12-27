"""
Values as `json` and Django's encoder write them, for pydantic to write them by itself.

It has its own way for dates, and refuses less. Here its serializers are given the functions of Django where the two
differ. What is not known to be alike is left to `json`: the answer is the same, and takes longer.
"""

import marshal
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from ipaddress import IPv4Address, IPv6Address
from typing import Any
from uuid import UUID

from django.core.serializers.json import DjangoJSONEncoder
from pydantic_core import PydanticSerializationError, SchemaSerializer

from .._writing import are_keys_alike

#: The types that both write alike, once no option of a schema changes them
_ALIKE = {"int", "float", "bool", "str", "none", "date", "decimal", "uuid", "bytes"}
_django: Any = DjangoJSONEncoder().default
#: What `json` writes of an enum, by what its members are besides
_OF_ENUM: dict[Any, Any] = {object: str, str: str.__str__, int: int.__int__, float: float.__float__}
_OF_VALUE: dict[Any, Any] = {
    **dict.fromkeys((date, datetime, time, timedelta, Decimal, UUID), _django),
    **dict.fromkeys((IPv4Address, IPv6Address), str),
}


class Unknown(Exception):
    """A schema whose values may be written in another way."""


def _any(value: Any) -> Any:
    """A value of any type, or an error: `marshal` refuses what is not ordinary, see `ordinary`."""
    try:
        marshal.dumps(value)
    except ValueError:
        if type(value) is list:
            return [*map(_any, value)]
        if type(value) not in _OF_VALUE:
            raise
        return _OF_VALUE[type(value)](value)
    return value


def _by(schema: Any, function: Any) -> Any:
    """The schema with its values given to a function first."""
    returned = {"type": "any"}
    written = {"type": "function-plain", "function": function, "when_used": "unless-none", "return_schema": returned}
    return {**schema, "serialization": written}


def _config(schema: Any) -> dict[str, Any]:
    """Its options, without those that are only for the JSON of pydantic: ninja has it make Python values."""
    config = schema.get("config") or {}
    if config.get("extra_fields_behavior") == "allow" or config.get("polymorphic_serialization"):
        raise Unknown
    kept = {name: value for name, value in config.items() if not name.startswith("ser_json_")}
    return {**kept, "ser_json_inf_nan": "constants"}


def _is_any(schema: Any) -> bool:
    return schema["type"] in ("any", "function-plain") and "serialization" not in schema


def _fields(schema: Any) -> Any:
    if schema.get("extras_schema") or schema.get("extra_behavior") == "allow":
        raise Unknown
    fields = {name: {**field, "schema": _as_json(field["schema"])} for name, field in schema["fields"].items()}
    computed = [{**one, "return_schema": _as_json(one["return_schema"])} for one in schema.get("computed_fields", ())]
    return {**schema, "fields": fields, "computed_fields": computed}


def _as_json(schema: Any) -> Any:
    if written := schema.get("serialization"):
        # as with `json_encoders`: ninja does not use what is only for the JSON of pydantic
        if not written.get("when_used", "json" if written["type"] == "to-string" else "always").startswith("json"):
            raise Unknown
        schema = {name: value for name, value in schema.items() if name != "serialization"}
    match schema["type"]:
        case kind if kind in _ALIKE:
            return schema
        case "datetime" | "time" | "timedelta":
            return _by(schema, _django)
        case "any" | "function-plain":
            return _by(schema, _any)
        case "enum" if function := _OF_ENUM.get(schema["cls"]._member_type_):
            return _by(schema, function)
        case "literal" if {*map(type, schema["expected"])} <= {str, int, bool, type(None)}:
            return schema
        case "nullable" | "default" | "function-before" | "function-after" | "function-wrap":
            return {**schema, "schema": _as_json(schema["schema"])}
        case "list":
            items = schema.get("items_schema", {"type": "any"})
            return _by(schema, _any) if _is_any(items) else {**schema, "items_schema": _as_json(items)}
        case "dict" if schema.get("keys_schema", {}).get("type") == "str":
            values = _as_json(schema.get("values_schema", {"type": "any"}))
            return {**schema, "keys_schema": _as_json(schema["keys_schema"]), "values_schema": values}
        case "model":
            return {**schema, "config": _config(schema), "schema": _as_json(schema["schema"])}
        case "model-fields":
            return _fields(schema)
        case "typed-dict":
            return {**_fields(schema), "config": _config(schema)}
    raise Unknown


def serializer(core: Any, config: Any) -> Any:
    """What writes the values of a schema as `json` does, or None when some may differ."""
    make: Any = SchemaSerializer
    try:
        # the classes have serializers already, which pydantic would take for theirs
        return make(_as_json(core), _config({"config": config}), _use_prebuilt=False)
    except Unknown:
        return None


def written(serializer: Any, value: Any, options: dict[str, Any]) -> bytes | None:
    """The JSON of a value, or None when only `json` and its encoder can tell."""
    try:
        # a value that is not of its type, as a default may be, is a warning
        content: bytes = serializer.to_json(value, **options, warnings="error")
    except PydanticSerializationError:
        return None
    return content if are_keys_alike(content) else None
