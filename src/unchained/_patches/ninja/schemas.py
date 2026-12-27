"""
The objects of Django, read by the schemas of ninja.

ninja wraps each object it validates in a DjangoGetter, here only when it helps. It stays the class that
other packages import. Most answers have none, see `unchained._answers`: this is for those left to ninja, and for
`Schema.model_validate(an_object)`.
"""

from functools import cache
from typing import Any

from django.db.models import Model
from ninja import schema as ninja_schema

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
    # https://github.com/vitalik/django-ninja/pull/1861 removes it: ninja then does without it by itself
    if getter := getattr(ninja_schema, "DjangoGetter", None):
        getter.__new__ = _new
