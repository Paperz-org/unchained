"""
The objects of Django, read by the schemas of ninja. Replaces `DjangoGetter.__new__` of ninja (1.8).

What ninja does: each object that a schema validates is wrapped in a `DjangoGetter`, whose `__getattr__` runs for each
attribute. It finds resolvers, lists of related objects and the addresses of files.

Why it is a problem: it is Python code for each value, and most fields are plain columns, for which it does nothing.

How ours works: when each field of the schema is a column of the model, `DjangoGetter(object)` gives the object
itself, and pydantic reads it directly. Otherwise ninja's class is made as before.

What it changes: a validator that runs before, with the object as its value, would see it without its wrapper: a
schema that has one keeps ninja's way. Most answers do not come here, see `unchained._answers`: this is for those left
to ninja, and for `Schema.model_validate(an_object)`.
"""

from typing import Any

from django.db.models import Model
from ninja import schema as ninja_schema

from ..._keeping import with_its_class
from ..django.models import is_column
from ..own import replace


@with_its_class
def is_plain(schema: Any, kind: Any) -> bool:
    """
    Whether pydantic can read `kind` by itself: each field is a column of the model.

    ninja does more for the rest: `resolve_...` methods, relations, files, `Field(alias="author.name")`.
    """
    if schema._ninja_resolvers or schema.model_config.get("extra"):
        return False
    if {*schema.__pydantic_decorators__.model_validators} != {"_run_root_validator"}:
        return False  # the user's own, which may count on what ninja gives
    read = [field.validation_alias or name for name, field in schema.model_fields.items()]
    return all(isinstance(name, str) and is_column(kind, name) for name in read)


def _new(cls: Any, values: Any, schema: Any, context: Any = None) -> Any:
    """
    The object itself when its wrapper would do nothing. Replaces `DjangoGetter.__new__` of ninja (1.8).

    Python calls `DjangoGetter.__init__` on what this returns only when it is a `DjangoGetter`.
    """
    kind: Any = type(values)
    # the class is asked first: any object comes here, and only a few kinds are worth keeping an answer for
    return values if issubclass(kind, Model) and is_plain(schema, kind) else object.__new__(cls)


def apply() -> None:
    # https://github.com/vitalik/django-ninja/pull/1861 removes it: ninja then does without it by itself
    if getter := getattr(ninja_schema, "DjangoGetter", None):
        replace(getter, "__new__", _new, "ninja")
