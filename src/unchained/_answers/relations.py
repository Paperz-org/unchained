"""
An answer loads the relations that its schema reads.

Without it, each object of a list asks the database for its author, then for its tags: a list of 20 makes 41
queries. What the view asked for itself is kept as it is, and `LOAD_RELATIONS = False` leaves all of it to the view.

Each relation is loaded by a query of its own, with `prefetch_related`: the query of the view does not change, so its
rows do not either. When the answer is read from rows, `plans` may turn it into a join that gives the same rows, in an
order that the database chooses if the query has none.
"""

from collections.abc import Iterator
from functools import reduce
from typing import Any, get_args

from django.conf import settings
from django.db.models import Model
from django.db.models.fields.related_descriptors import ManyToManyDescriptor
from django.db.models.query import ModelIterable
from pydantic import BaseModel

from .._keeping import with_its_class
from .._patches.django.prefetch import related
from .plans import ADDED, is_listed, is_usual, relation

#: The relations read of a model, each with those read of what it leads to
Tree = dict[str, Any]


def kinds_in(annotation: Any) -> Iterator[Any]:
    """The schemas and structs in an annotation."""
    if isinstance(annotation, type) and (issubclass(annotation, BaseModel) or hasattr(annotation, "__struct_fields__")):
        yield annotation
    for inside in get_args(annotation):
        yield from kinds_in(inside)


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
            for one in kinds_in(annotation):
                if one not in above:  # a tree of comments has no end: only the first level is loaded
                    _add(inside, one, target, (*above, one))


@with_its_class
def _read_by(kind: Any, model: Any) -> Tree:
    tree: Tree = {}
    _add(tree, kind, model, (kind,))
    return tree


def _merged(tree: Tree, other: Tree) -> Tree:
    return {**tree, **{name: _merged(tree.get(name, {}), inside) for name, inside in other.items()}}


def _read(kinds: tuple[Any, ...], model: Any) -> Tree:
    """What these schemas and structs read of a model."""
    trees = [_read_by(kind, model) for kind in kinds]
    return trees[0] if len(trees) == 1 else reduce(_merged, trees, {})


def _missing(model: Any, tree: Tree, asked: set[str], path: str = "") -> Iterator[str]:
    """The relations to load, among those of a tree."""
    for name, inside in tree.items():
        found: Any = relation(model, name)
        target, many = found
        if many and not is_listed(model, name):
            continue
        here = f"{path}{name}"
        if here not in asked:
            yield here
        yield from _missing(target, inside, asked, f"{here}__")


def _joins(related: Any, path: str = "") -> Iterator[str]:
    """The paths of `select_related`."""
    for name, inside in related.items():
        yield f"{path}{name}"
        yield from _joins(inside, f"{path}{name}__")


def _asked(lookups: Any) -> set[str]:
    paths = set()
    for lookup in lookups:
        names = getattr(lookup, "prefetch_to", lookup).split("__")
        paths |= {"__".join(names[: end + 1]) for end in range(len(names))}
    return paths


def _is_on() -> bool:
    return bool(getattr(settings, "LOAD_RELATIONS", True))


def completed(asked: Any, kinds: tuple[Any, ...]) -> Any:
    """The query with the relations that it lacks."""
    if not _is_on() or not (tree := _read(kinds, asked.model)):
        return asked
    state, related = vars(asked), asked.query.select_related
    usual: Any = is_usual  # its argument is a class, which mypy finds not hashable
    is_read = state["_result_cache"] is not None or state["_iterable_class"] is not ModelIterable
    if is_read or asked.query.combinator or not usual(type(asked)):
        return asked
    there = _asked(state["_prefetch_related_lookups"])
    there |= {*_joins(related)} if isinstance(related, dict) else set()
    there |= {field.name for field in state["_known_related_objects"]}
    if not (missing := [*_missing(asked.model, tree, there)]):
        return asked
    found = asked.prefetch_related(*missing)
    vars(found)[ADDED] = frozenset(missing)
    return found


@with_its_class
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
    return _missing(model, tree, set())


def lacking(objects: Any, kinds: tuple[Any, ...]) -> list[str]:
    """What to load before these objects are read."""
    if not (objects and _is_on() and isinstance(first := objects[0], Model) and (tree := _read(kinds, type(first)))):
        return []
    # one that is not saved has no relations to ask for
    return [] if any(getattr(one, "pk", None) is None for one in objects) else [*_lacking(objects, tree)]
