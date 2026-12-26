"""
The objects of Django, read by the schemas of ninja.

ninja wraps each object it validates in a DjangoGetter, here only when it helps. It stays the class that
other packages import.
"""

from functools import cache
from typing import Any

from django.db.models import Model
from ninja.schema import DjangoGetter

from ..django.models import is_column


@cache
def is_plain(schema: Any, kind: Any) -> bool:
    """
    Whether pydantic can read `kind` by itself: each field is a column of the model.

    ninja does more for the rest: `resolve_...` methods, relations, files, `Field(alias="author.name")`.
    """
    if not issubclass(kind, Model) or schema._ninja_resolvers or schema.model_config.get("extra"):
        return False
    if {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"}:
        return False  # the user's own, which may count on what ninja gives
    read = [field.validation_alias or name for name, field in schema.model_fields.items()]
    return all(isinstance(name, str) and is_column(kind, name) for name in read)


def _new(cls: Any, values: Any, schema: Any, context: Any = None) -> Any:
    kind: Any = type(values)
    return values if is_plain(schema, kind) else object.__new__(cls)


def apply() -> None:
    getter: Any = DjangoGetter
    getter.__new__ = _new
