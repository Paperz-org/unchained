"""The objects of Django, made from a row and read by ninja's schemas without a detour when they can."""

from functools import cache
from inspect import getattr_static
from typing import Any

from django.conf import LazySettings
from django.db.models import FileField, Model
from django.db.models.base import ModelState
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init
from ninja.schema import DjangoGetter


@cache
def is_column(kind: Any, name: str) -> bool:
    """Whether an attribute of a model is a value of its row; a file is given by its address."""
    return any(field.attname == name and not isinstance(field, FileField) for field in kind._meta.concrete_fields)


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


_from_db: Any = vars(Model)["from_db"].__func__
_STORED = {DeferredAttribute, ForeignKeyDeferredAttribute}


@cache
def _columns(kind: Any) -> list[str] | None:
    """The attributes of a model, when making one from a row is only storing them."""
    names = [field.attname for field in kind._meta.concrete_fields]
    usual = (
        not kind._meta.abstract
        and kind.__new__ is object.__new__
        and kind.__init__ is Model.__init__
        and super(Model, kind).__init__ is object.__init__  # what Model.__init__ ends with
        and kind.__setattr__ is object.__setattr__
        and vars(Model)["from_db"].__func__ is kind.from_db.__func__  # one's own may give deferred values
        and all(type(getattr_static(kind, name)) in _STORED for name in names)
    )
    return names if usual else None


def _new_from_db(cls: Any, db: Any, field_names: Any, values: Any, **options: Any) -> Any:
    names = _columns(cls)
    if (
        names is None
        or len(values) != len(names)
        or (pre_init.receivers and pre_init.has_listeners(cls))
        or (post_init.receivers and post_init.has_listeners(cls))
    ):
        return _from_db(cls, db, field_names, values, **options)
    new = object.__new__(cls)
    stored = new.__dict__
    state: Any = ModelState()
    stored["_state"] = state
    state.adding = False
    state.db = db
    if (mode := options.get("fetch_mode")) is not None:
        state.fetch_mode = mode
    stored.update(zip(names, values, strict=True))
    return new


def _empty(state: Any) -> None:
    """Django makes the cache of a state that has none, to empty it."""
    if fields_cache := vars(state).get("fields_cache"):
        fields_cache.clear()


def read_directly() -> None:
    """
    For all the schemas, the models and the settings.

    ninja wraps each object it validates in a DjangoGetter, now only when it helps. It stays the
    class that other packages import.
    """
    getter: Any = DjangoGetter
    getter.__new__ = _new
    model: Any = Model
    from_db: Any = _new_from_db
    model.from_db = classmethod(from_db)
    state: Any = ModelState
    if "__del__" in vars(ModelState):  # since 6.1
        state.__del__ = _empty
    # Django checks whether each setting is a method of its lazy object: none is
    lazy: Any = LazySettings
    lazy.__getattribute__ = object.__getattribute__
