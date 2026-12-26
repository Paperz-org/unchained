"""
What a request sends, checked by pydantic in one go.

ninja wraps each object in Python code that is there to read models of Django. JSON, a query or
a form has none: pydantic gets the same schema without it.
"""

import sys
from functools import cache
from typing import Any

from ninja import Schema
from ninja.params.models import ParamModel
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


def _resolve(cls: Any, request: Any, api: Any, path_params: Any) -> Any:
    if "msgspec" in sys.modules and (found := read(cls, request, api)) is not None:
        return found
    data = cls.get_request_data(request, api, path_params)
    if data is None:
        return cls()
    data = cls._map_data_paths(data)
    context = {"request": request}
    if validate := _validator(cls):
        try:
            return validate(data, context=context)
        except ValidationError:
            pass  # ninja's error is the one that is known
    return cls.model_validate(data, context=context)


def ask_directly() -> None:
    model: Any = ParamModel
    model.resolve = classmethod(_resolve)
