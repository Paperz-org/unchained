"""The objects of Django, made from a row or from values without a detour when they can."""

from collections.abc import Callable
from functools import cache, wraps
from inspect import getattr_static
from typing import Any, NamedTuple

from django.db.models import Field, FileField, ForeignKey, Model, fields
from django.db.models.base import Deferred, ModelState
from django.db.models.fields.related_descriptors import (
    ForeignKeyDeferredAttribute,
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
)
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

_init: Any = Model.__init__
_from_db: Any = vars(Model)["from_db"].__func__
#: the default of a field that says none, and can have no value
_return_none: Any = vars(fields)["return_None"]
_STORED = {DeferredAttribute, ForeignKeyDeferredAttribute}
_RELATED = {ForwardManyToOneDescriptor, ForwardOneToOneDescriptor}


def _is_plain(kind: Any, names: list[str]) -> bool:
    """Whether setting these attributes of a model is only storing them."""
    return (
        not kind._meta.abstract
        and super(Model, kind).__init__ is object.__init__  # what Model.__init__ ends with
        and kind.__setattr__ is object.__setattr__
        and all(type(getattr_static(kind, name, None)) in _STORED for name in names)
    )


class _Start(NamedTuple):
    """What an object of a model has before it is given values."""

    #: Django makes another list when the fields change
    fields: Any
    is_plain: bool
    #: all the attributes, in the order of the fields
    empty: dict[str, Any]
    #: those that ask their field for a value
    defaults: list[tuple[str, Callable[[], Any]]]
    #: `author` gives `author_id`
    related: dict[str, str]


_starts: dict[Any, _Start] = {}


def _start(kind: Any) -> _Start:
    concrete = kind._meta.concrete_fields
    stored = [field for field in concrete if not field.generated]
    is_plain = _is_plain(kind, [field.attname for field in stored])
    empty, defaults = dict[str, Any](), []
    for field in stored if is_plain else ():
        default = _default(field)
        empty[field.attname] = "" if default is str else None
        if default is not str and default is not _return_none:
            defaults.append((field.attname, default))
    related = {
        field.name: field.attname
        for field in stored
        if field.is_relation
        and type(getattr_static(kind, field.name, None)) in _RELATED
        and not field.remote_field.parent_link  # it sets other attributes too
    }
    found = _starts[kind] = _Start(concrete, is_plain, empty, defaults, related)
    return found


def _default(field: Any) -> Any:
    """What makes the default of a field, which Django keeps too."""
    method = getattr(field.get_default, "__func__", None)
    # that of a foreign key looks for an object, which only a default can be
    is_usual = method is Field.get_default or (method is ForeignKey.get_default and not field.has_default())
    return field._get_default if is_usual else field.get_default


@wraps(_init)
def _new_init(self: Any, *args: Any, **values: Any) -> None:
    kind = type(self)
    start = _starts.get(kind)
    if start is None or start.fields is not kind._meta.concrete_fields:
        start = _start(kind)
    others = values.keys() - start.empty.keys()
    if (
        args
        or not start.is_plain
        or Deferred in {*map(type, values.values())}
        or (others and any(start.related.get(name, name) in values for name in others))
        or (pre_init.receivers and pre_init.has_listeners(kind))
        or (post_init.receivers and post_init.has_listeners(kind))
    ):
        _init(self, *args, **values)
        return
    objects = [(name, values.pop(name)) for name in start.related if name in others] if others else []
    given = {*values, *[start.related[name] for name, _ in objects]}
    stored = self.__dict__
    stored["_state"] = ModelState()
    stored.update(start.empty)
    stored.update(values)
    for name, default in start.defaults:
        if name not in given:
            stored[name] = default()
    for name, value in objects:
        setattr(self, name, value)


@cache
def is_column(kind: Any, name: str) -> bool:
    """Whether an attribute of a model is a value of its row; a file is given by its address."""
    return any(field.attname == name and not isinstance(field, FileField) for field in kind._meta.concrete_fields)


@cache
def columns(kind: Any) -> list[str] | None:
    """The attributes of a model, when making one from a row is only storing them."""
    names = [field.attname for field in kind._meta.concrete_fields]
    usual = (
        kind.__new__ is object.__new__
        and kind.__init__ is Model.__init__
        and vars(Model)["from_db"].__func__ is kind.from_db.__func__  # one's own may give deferred values
        and _is_plain(kind, names)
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
    model.__init__ = _new_init
    state: Any = ModelState
    if "__del__" in vars(ModelState):  # since 6.1
        state.__del__ = _empty
