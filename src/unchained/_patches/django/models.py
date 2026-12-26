"""The objects of Django, made from a row without a detour when they can."""

from functools import cache
from inspect import getattr_static
from typing import Any

from django.db.models import FileField, Model
from django.db.models.base import ModelState
from django.db.models.fields.related_descriptors import ForeignKeyDeferredAttribute
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init


@cache
def is_column(kind: Any, name: str) -> bool:
    """Whether an attribute of a model is a value of its row; a file is given by its address."""
    return any(field.attname == name and not isinstance(field, FileField) for field in kind._meta.concrete_fields)


_from_db: Any = vars(Model)["from_db"].__func__
_STORED = {DeferredAttribute, ForeignKeyDeferredAttribute}


@cache
def columns(kind: Any) -> list[str] | None:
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
    names = columns(cls)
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


def apply() -> None:
    model: Any = Model
    from_db: Any = _new_from_db
    model.from_db = classmethod(from_db)
    state: Any = ModelState
    if "__del__" in vars(ModelState):  # since 6.1
        state.__del__ = _empty
