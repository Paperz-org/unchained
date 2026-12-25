"""ninja's schemas, reading the objects of Django without a detour when they can."""

from functools import cache
from typing import Any

from django.db.models import FileField, Model
from ninja.schema import DjangoGetter


@cache
def _is_plain(schema: Any, kind: Any) -> bool:
    """
    Whether pydantic can read `kind` by itself: each field is a column of the model.

    ninja does more for the rest: `resolve_...` methods, relations, files, `Field(alias="author.name")`.
    """
    if not issubclass(kind, Model) or schema._ninja_resolvers or schema.model_config.get("extra"):
        return False
    if {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"}:
        return False  # the user's own, which may count on what ninja gives
    columns = {field.attname for field in kind._meta.concrete_fields if not isinstance(field, FileField)}
    read = [field.validation_alias or name for name, field in schema.model_fields.items()]
    return all(isinstance(name, str) and name in columns for name in read)


def _new(cls: Any, values: Any, schema: Any, context: Any = None) -> Any:
    kind: Any = type(values)
    return values if _is_plain(schema, kind) else object.__new__(cls)


def read_directly() -> None:
    """For all the schemas: ninja wraps each object it validates in a DjangoGetter, now only when it helps.

    It stays the class that other packages import."""
    getter: Any = DjangoGetter
    getter.__new__ = _new
