"""
An answer loads the relations that its schema reads.

Without it, each object of a list asks the database for its author, then for its tags: a list of 20 makes 41
queries. What the view asked for itself is kept as it is, and `LOAD_RELATIONS = False` leaves all of it to the view.
"""

from collections.abc import Iterator
from functools import cache
from typing import Any, get_args

from django.conf import settings
from django.db.models import Model
from django.db.models.fields.related_descriptors import ManyToManyDescriptor, ReverseOneToOneDescriptor
from django.db.models.manager import BaseManager
from django.db.models.query import ModelIterable
from pydantic import BaseModel

from .._patches.django.prefetch import related
from .plans import is_listed, is_usual, relation

#: The relations read of a model, each with those read of what it leads to
Tree = dict[str, Any]


def _kinds(annotation: Any) -> Iterator[Any]:
    """The schemas and structs in an annotation."""
    if isinstance(annotation, type) and (issubclass(annotation, BaseModel) or hasattr(annotation, "__struct_fields__")):
        yield annotation
    for inside in get_args(annotation):
        yield from _kinds(inside)


def _fields(kind: Any) -> Iterator[tuple[str, Any]]:
    """The attributes that are read, as `author` or `author.name`, and what they should be."""
    if issubclass(kind, BaseModel):
        written = getattr(kind, "_ninja_resolvers", {})
        for name, field in kind.model_fields.items():
            if name not in written and isinstance(read := field.validation_alias or name, str):
                yield read, field.annotation
    else:
        import msgspec

        for one in msgspec.structs.fields(kind):
            yield one.name, one.type


def _add(tree: Tree, kind: Any, model: Any, above: tuple[Any, ...]) -> None:
    for read, annotation in _fields(kind):
        inside, target = tree, model
        for name in read.split("."):
            if not (found := relation(target, name)):
                break
            inside, target = inside.setdefault(name, {}), found[0]
        else:
            for one in _kinds(annotation):
                if one not in above:  # a tree of comments has no end: only the first level is loaded
                    _add(inside, one, target, (*above, one))


@cache
def _read(kind: Any, model: Any) -> Tree:
    tree: Tree = {}
    for one in _kinds(kind):
        _add(tree, one, model, (one,))
    return tree


read: Any = _read  # its arguments are classes, which mypy finds not hashable


@cache
def _can_join(model: Any, name: str) -> bool:
    """Whether a join gives what the attribute would: its manager may leave some objects out."""
    descriptor: Any = vars(next(one for one in model.__mro__ if name in vars(one)))[name]
    if type(descriptor) is ReverseOneToOneDescriptor and descriptor.related.field.related_query_name() != name:
        return False
    target: Any = relation(model, name)
    return type(target[0]._base_manager).get_queryset is BaseManager.get_queryset


def _missing(
    model: Any, tree: Tree, asked: set[str], joined: dict[str, Any] | None, path: str = ""
) -> Iterator[tuple[str, bool]]:
    """The relations to load, and whether with a join; `joined` has those there are, or None when there can be none."""
    for name, inside in tree.items():
        found: Any = relation(model, name)
        target, many = found
        here = f"{path}{name}"
        after = None
        if many and not is_listed(model, name):
            continue
        if not many and joined is not None and here not in asked and (name in joined or _can_join(model, name)):
            after = joined.get(name, {})
            if name not in joined:
                yield here, True
        elif here not in asked:
            yield here, False
        yield from _missing(target, inside, asked, after, f"{here}__")


def _asked(lookups: Any) -> set[str]:
    paths = set()
    for lookup in lookups:
        names = getattr(lookup, "prefetch_to", lookup).split("__")
        paths |= {"__".join(names[: end + 1]) for end in range(len(names))}
    return paths


def _is_on() -> bool:
    return bool(getattr(settings, "LOAD_RELATIONS", True))


def completed(asked: Any, kind: Any) -> Any:
    """The query with the relations that it lacks: with a join, or with another query when it could change this one."""
    if not _is_on() or not (tree := read(kind, asked.model)):
        return asked
    state, query = vars(asked), asked.query
    usual: Any = is_usual  # its argument is a class, which mypy finds not hashable
    is_read = state["_result_cache"] is not None or state["_iterable_class"] is not ModelIterable
    if is_read or query.combinator or not usual(type(asked)):
        return asked
    is_simple = not (query.distinct or query.group_by or query.select_for_update or settings.DATABASE_ROUTERS)
    can_join = is_simple and query.select_related is not True and query.deferred_loading == (frozenset(), True)
    selected: Any = query.select_related or {}
    joined = selected if can_join else None
    missing = [*_missing(asked.model, tree, _asked(state["_prefetch_related_lookups"]), joined)]
    if joins := [path for path, is_join in missing if is_join]:
        asked = asked.select_related(*joins)
    if others := [path for path, is_join in missing if not is_join]:
        asked = asked.prefetch_related(*others)
    return asked


@cache
def _cached_as(model: Any, name: str) -> str:
    """The name under which an object keeps the list of `prefetch_related`."""
    descriptor: Any = getattr(model, name)
    field = descriptor.rel.field
    if type(descriptor) is not ManyToManyDescriptor:
        return str(field.remote_field.cache_name)
    return str(field.related_query_name() if descriptor.reverse else field.name)


def _lacking(objects: list[Any], tree: Tree, path: str = "") -> Iterator[str]:
    """The relations that some of these objects do not have yet."""
    model: Any = type(objects[0]) if objects else None
    if not all(type(one) is model for one in objects):
        return
    for name, inside in tree.items():
        here = f"{path}{name}"
        if not (found := relation(model, name)):  # an object of another kind than the relation says
            continue
        if found[1]:
            if not is_listed(model, name):
                continue
            key = _cached_as(model, name)
            is_there = all(key in getattr(one, "_prefetched_objects_cache", ()) for one in objects)
        else:
            is_there = all(map(getattr(model, name).is_cached, objects))
        if not is_there:
            yield here
            yield from (f"{here}__{below}" for below in _paths(found[0], inside))
        elif inside:
            each = (related(one, name) if found[1] else [getattr(one, name, None)] for one in objects)
            yield from _lacking([one for several in each for one in several if one is not None], inside, f"{here}__")


def _paths(model: Any, tree: Tree) -> Iterator[str]:
    return (path for path, _ in _missing(model, tree, set(), None))


def lacking(objects: Any, kind: Any) -> list[str]:
    """What to load before these objects are read."""
    if not (objects and _is_on() and isinstance(first := objects[0], Model) and (tree := read(kind, type(first)))):
        return []
    # one that is not saved has no relations to ask for
    return [] if any(getattr(one, "pk", None) is None for one in objects) else [*_lacking(objects, tree)]
