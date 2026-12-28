"""
The objects of Django, made from a row or from values without a detour when they can.

What Django does: `Model.from_db` calls `Model.__init__`, which goes through the fields one by one, sets each attribute
with `setattr` and sends two signals.

Why we change it: this is done for each object of a list, and for most models it ends as a copy of the row in the
`__dict__` of the object.

How: `_is_plain` says once for each model whether setting its attributes is only that. The attributes are then stored
together. A model is Django's when it has code that would see the difference: an `__init__`, `__new__`, `__setattr__` or
`__getattribute__` of its own, a field with its own descriptor, a receiver of `pre_init` or `post_init`.

What it costs: what was worked out is forgotten when any model changes, so `ModelBase.__setattr__` is replaced as well:
a tracker of changes may put a descriptor on a model at any time.
"""

from collections.abc import Callable
from functools import wraps
from inspect import getattr_static
from typing import Any, NamedTuple

from django.db.models import Field, FileField, ForeignKey, Model, fields
from django.db.models.base import Deferred, ModelBase, ModelState
from django.db.models.fields.related_descriptors import (
    ForeignKeyDeferredAttribute,
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
)
from django.db.models.options import Options
from django.db.models.query_utils import DeferredAttribute
from django.db.models.signals import post_init, pre_init

from ..own import is_own, replace

_init: Any = Model.__init__
_from_db: Any = vars(Model)["from_db"].__func__
#: the default of a field that says none, and can have no value
_return_none: Any = vars(fields)["return_None"]
_STORED = {DeferredAttribute, ForeignKeyDeferredAttribute}
_RELATED = {ForwardManyToOneDescriptor, ForwardOneToOneDescriptor}


#: What was worked out about each model, by what it is about. Nothing stays of it when a model changes.
_known: dict[Any, Any] = {}


def _forgetting(change: Any) -> Any:
    """A method of a model or of its options that changes them: a new attribute, a new field."""

    @wraps(change)
    def changed(*args: Any, **options: Any) -> Any:
        try:
            return change(*args, **options)
        finally:
            _known.clear()

    return changed


def _is_plain(kind: Any, names: list[str]) -> bool:
    """Whether reading and setting these attributes of a model is only what its `__dict__` does."""
    return (
        not kind._meta.abstract
        and super(Model, kind).__init__ is object.__init__  # what Model.__init__ ends with
        and kind.__setattr__ is object.__setattr__
        and kind.__getattribute__ is object.__getattribute__
        and all(type(getattr_static(kind, name, None)) in _STORED for name in names)
    )


class _Start(NamedTuple):
    """What an object of a model has before it is given values."""

    is_plain: bool
    #: all the attributes, in the order of the fields
    empty: dict[str, Any]
    #: those that ask their field for a value
    defaults: list[tuple[str, Callable[[], Any]]]
    #: `author` gives `author_id`
    related: dict[str, str]


def _start(kind: Any) -> _Start:
    stored = [field for field in kind._meta.concrete_fields if not field.generated]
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
    found = _known[kind, "start"] = _Start(is_plain, empty, defaults, related)
    return found


def _default(field: Any) -> Any:
    """What makes the default of a field, which Django keeps too."""
    method = getattr(field.get_default, "__func__", None)
    # that of a foreign key looks for an object, which only a default can be
    is_usual = method is Field.get_default or (method is ForeignKey.get_default and not field.has_default())
    return field._get_default if is_usual else field.get_default


@wraps(_init)
def _new_init(self: Any, *args: Any, **values: Any) -> None:
    """In place of `Model.__init__`: the defaults are copied at once, then the values that were given."""
    kind = type(self)
    start = _known.get((kind, "start")) or _start(kind)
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


def is_column(kind: Any, name: str) -> bool:
    """Whether an attribute of a model is a value of its row; a file is given by its address."""
    return any(field.attname == name and not isinstance(field, FileField) for field in kind._meta.concrete_fields)


def columns(kind: Any) -> list[str] | None:
    """The attributes of a model, when making one from a row is only storing them."""
    found = _known.get(kind, ...)
    if found is ...:
        found = _known[kind] = _columns(kind)
    names: list[str] | None = found
    return names


def _columns(kind: Any) -> list[str] | None:
    names = [field.attname for field in kind._meta.concrete_fields]
    usual = (
        kind.__new__ is object.__new__
        and kind.__init__ is Model.__init__
        and vars(Model)["from_db"].__func__ is kind.from_db.__func__  # one's own may give deferred values
        and is_own(Model.__init__)
        and is_own(Model.from_db)
        and _is_plain(kind, names)
    )
    return names if usual else None


def _new_from_db(cls: Any, db: Any, field_names: Any, values: Any, **options: Any) -> Any:
    """In place of `Model.from_db`, for a row that has all the columns: they become the attributes at once."""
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
    """In place of `ModelState.__del__` of Django 6.1, which makes the cache of a state that has none, to empty it."""
    if fields_cache := vars(state).get("fields_cache"):
        fields_cache.clear()


def apply() -> None:
    model: Any = Model
    from_db: Any = _new_from_db
    replace(model, "from_db", classmethod(from_db))
    replace(model, "__init__", _new_init)
    for owner, name in ((ModelBase, "__setattr__"), (ModelBase, "__delattr__"), (Options, "_expire_cache")):
        setattr(owner, name, _forgetting(getattr(owner, name)))
    state: Any = ModelState
    if "__del__" in vars(ModelState):  # since 6.1
        state.__del__ = _empty
