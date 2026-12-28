"""
What `prefetch_related` found stays a list until some code asks for its manager.

What Django does: `prefetch_one_level` reads all the related objects at once, then makes a manager and a queryset for
each object, and puts its related objects in them.

Why we change it: an answer only reads the list. The manager and the queryset are most of the time of a prefetch.

How: Django is told that the objects go in a list, as with `to_attr`. The cache of the object makes the queryset of a
relation, with the code of Django, the first time something reads it: `author.book_set.all()`.

What it costs: `_prefetched_objects_cache` is another class of dictionary. A manager or a queryset with code of its own is
made at once, as by Django, since that code can depend on the moment: these relations gain nothing.
"""

from collections.abc import Iterator
from threading import get_ident
from typing import Any

from django.db.models import query
from django.db.models.fields.related_descriptors import ReverseManyToOneDescriptor
from django.db.models.manager import BaseManager

from ..._keeping import with_its_class
from ..own import keeps, replace
from .queries import is_usual

_query: Any = query  # its stubs lack what is used here
_django = _query.prefetch_one_level
_LIST = "_unchained_prefetched"
_CACHE = "_prefetched_objects_cache"


class _Found:
    """The objects related to one, for the query that Django would have made."""

    def __init__(self, instance: Any, attribute: str, queryset: Any, objects: list[Any]) -> None:
        self.instance = instance
        self.attribute = attribute
        self.queryset = queryset
        self.objects = objects
        self.making = set[int]()

    def make(self) -> Any:
        me = get_ident()
        self.making.add(me)
        try:
            # as at the end of `prefetch_one_level`
            manager: Any = getattr(self.instance, self.attribute)
            if self.queryset is None:
                found: Any = manager.get_queryset()
            else:  # Django 6.1 filters the one it gets
                found = manager._apply_rel_filters(self.queryset._chain())
        finally:
            self.making.discard(me)
        found._result_cache = self.objects
        found._prefetch_done = True
        return found


class Prefetched(dict[str, Any]):
    """The cache of an object, that makes a query the first time it is read."""

    def __getitem__(self, name: str) -> Any:
        found = super().__getitem__(name)
        if type(found) is _Found:
            if get_ident() in found.making:
                raise KeyError(name)  # its manager asks, to make the query
            found = self[name] = found.make()
        return found

    def get(self, name: Any, default: Any = None, /) -> Any:
        if name not in self:
            return default
        return self[name]

    def pop(self, name: Any, /, *default: Any) -> Any:
        if name in self:
            found = self[name]
            del self[name]
            return found
        return super().pop(name, *default)

    def popitem(self) -> tuple[str, Any]:
        name = next(reversed(self))
        return name, self.pop(name)

    def setdefault(self, name: str, default: Any = None) -> Any:
        return self[name] if name in self else super().setdefault(name, default)

    # `dict(...)` reads the values by itself without this one
    def __iter__(self) -> Iterator[str]:
        return super().__iter__()

    def copy(self) -> dict[str, Any]:
        return {name: self[name] for name in self}

    def values(self) -> Any:
        return self.copy().values()

    def items(self) -> Any:
        return self.copy().items()

    def __eq__(self, other: object) -> bool:
        return self.copy() == other

    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = None

    def __repr__(self) -> str:
        return repr(self.copy())

    def __reduce_ex__(self, protocol: Any) -> Any:
        return dict, (self.copy(),)


def _once(convert: Any, manager: Any) -> Any:
    """What tells the object that a result is for: the same few values come with many results."""
    try:
        (field,) = manager.through._meta.get_field(manager.source_field_name).local_related_fields
    except (AttributeError, ValueError):
        return convert  # not a relation through a table, or one with several columns
    name = f"_prefetch_related_val_{field.attname}"
    known: dict[Any, Any] = {}

    def converted(result: Any) -> Any:
        value = vars(result).get(name)
        try:
            return known[value]
        except KeyError:
            found = known[value] = convert(result)
            return found
        except TypeError:  # it has no hash
            return convert(result)

    return converted


class _Asking:
    """The manager that finds the related objects, to know where Django would keep them."""

    single = True
    name = ""

    def __init__(self, prefetcher: Any) -> None:
        self.prefetcher = prefetcher

    def get_prefetch_querysets(self, instances: Any, querysets: Any = None) -> Any:
        found = self.prefetcher.get_prefetch_querysets(instances, querysets)
        self.single, self.name = found[3], found[4]
        return found[0], _once(found[1], self.prefetcher), *found[2:]


class _Lookup:
    """What is asked, as if it were with a `to_attr`: Django then keeps a list."""

    def __init__(self, lookup: Any, asking: _Asking) -> None:
        self.lookup = lookup
        self.asking = asking

    def __getattr__(self, name: str) -> Any:
        return getattr(self.lookup, name)

    def get_current_to_attr(self, level: int) -> tuple[str, bool]:
        return self.lookup.get_current_to_attr(level) if self.asking.single else (_LIST, True)


@with_its_class
def _is_usual_manager(kind: Any) -> bool:
    return keeps(kind, BaseManager) and is_usual(kind._queryset_class)


def _can_wait(relation: Any, prefetcher: Any, queryset: Any) -> bool:
    """
    Whether the manager of a relation can be made later: when that only runs code of Django.

    Code of the project may depend on the moment, as a manager that only shows the objects of the current customer.
    """
    return (
        isinstance(relation, ReverseManyToOneDescriptor)
        and hasattr(prefetcher, "get_prefetch_querysets")
        and _is_usual_manager(type(prefetcher).__mro__[1])  # the first is made by Django, for this relation
        and (queryset is None or is_usual(type(queryset)))
    )


def _prefetch(instances: Any, prefetcher: Any, lookup: Any, level: int) -> Any:
    """In place of `prefetch_one_level`, which is called for each relation of `prefetch_related`."""
    attribute, is_list = lookup.get_current_to_attr(level)
    kind: Any = type(instances[0]) if instances else None
    is_last = len(lookup.prefetch_through.split("__")) - 1 == level
    queryset = lookup.queryset if is_last else None
    # a model with its own `__setattr__` would see the list
    if (
        is_list
        or kind.__setattr__ is not object.__setattr__
        or not _can_wait(getattr(kind, attribute, None), prefetcher, queryset)
    ):
        return _django(instances, prefetcher, lookup, level)
    asking = _Asking(prefetcher)
    result = _django(instances, asking, _Lookup(lookup, asking), level)
    if not asking.single:
        for instance in instances:
            attributes = vars(instance)
            # none left for one that is there twice
            if (objects := attributes.pop(_LIST, None)) is not None:
                cache = attributes[_CACHE]
                if type(cache) is not Prefetched:
                    cache = attributes[_CACHE] = Prefetched(cache)
                cache[asking.name] = _Found(instance, attribute, queryset, objects)
    return result


def related(instance: Any, attribute: str) -> list[Any]:
    """The objects of `instance.attribute.all()`."""
    cache = vars(instance).get(_CACHE)
    if type(cache) is Prefetched:
        for found in dict.values(cache):
            if type(found) is _Found and found.attribute == attribute and found.instance is instance:
                return found.objects
    return list(getattr(instance, attribute).all())


def apply() -> None:
    replace(_query, "prefetch_one_level", _prefetch)
