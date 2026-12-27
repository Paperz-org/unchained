"""
What an answer reads of a model, and dictionaries with just that.

They come from objects, or from the rows of a query that no one has read yet: it then makes no object, and asks for
no other column. The functions that make them are written for each plan, as `namedtuple` writes its own.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache
from inspect import getattr_static
from operator import attrgetter
from types import SimpleNamespace
from typing import Any, NamedTuple

from django.conf import settings
from django.db.models import QuerySet
from django.db.models.fields.related_descriptors import (
    ForwardManyToOneDescriptor,
    ForwardOneToOneDescriptor,
    ManyToManyDescriptor,
    ReverseManyToOneDescriptor,
    ReverseOneToOneDescriptor,
)
from django.db.models.manager import BaseManager
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init

from .._patches.django.models import columns
from .._patches.django.prefetch import related


@dataclass(frozen=True, eq=False)
class Plan:
    """Each part has the key of the dictionary, then the attribute of the model. There is one for each declaration."""

    model: Any
    columns: tuple[tuple[str, str], ...]
    #: one object each
    ones: tuple[tuple[str, str, "Plan"], ...] = ()
    #: a list each
    many: tuple[tuple[str, str, "Plan"], ...] = ()
    #: whether its only column is wanted by itself, and not in a dictionary
    is_key: bool = False

    def models(self) -> Iterator[Any]:
        yield self.model
        for _, _, inside in (*self.ones, *self.many):
            yield from inside.models()


class Rows(list[dict[str, Any]]):
    """Dictionaries in place of the objects of `model`."""

    model: Any


def relation(model: Any, name: str) -> tuple[Any, bool] | None:
    """The model on the other side of an attribute, and whether there are many; not of what inherits from Django's."""
    found: Any = getattr_static(model, name, None)
    if type(found) in (ForwardManyToOneDescriptor, ForwardOneToOneDescriptor):
        return found.field.remote_field.model, False
    if type(found) is ReverseOneToOneDescriptor:
        return found.related.related_model, False
    if type(found) is ManyToManyDescriptor:
        return found.rel.related_model if found.reverse else found.rel.model, True
    if type(found) is ReverseManyToOneDescriptor:
        return found.rel.related_model, True
    return None


def may_miss(model: Any, name: str) -> bool:
    """Whether Django has an error, and no None, when there is no object."""
    return type(getattr_static(model, name)) is ReverseOneToOneDescriptor


# from objects


@cache
def is_listed(model: Any, name: str) -> bool:
    """Whether `all()` of a manager is Django's, which gives what was prefetched."""
    return bool(getattr(model, name).related_manager_cls.all is BaseManager.all)


@cache
def of_object(plan: Plan) -> Callable[[Any], Any]:
    """What makes a dictionary of an object."""
    if plan.is_key:
        return attrgetter(plan.columns[0][1])
    known: dict[str, Any] = {"related": related}
    pairs = [f"{key!r}: o.{name}" for key, name in plan.columns]
    late = []
    for place, (key, name, inside) in enumerate((*plan.ones, *plan.many)):
        known[f"f{place}"] = of_object(inside)
        if place >= len(plan.ones):
            listed = f"related(o, {name!r})" if is_listed(plan.model, name) else f"o.{name}.all()"
            pairs.append(f"{key!r}: [*map(f{place}, {listed})]")
        elif may_miss(plan.model, name):
            late.append(
                f" try: x = o.{name}\n except AttributeError: pass\n"
                f" else: d[{key!r}] = None if x is None else f{place}(x)\n"
            )
        else:
            pairs.append(f"{key!r}: None if (x := o.{name}) is None else f{place}(x)")
    exec(f"def read(o):\n d = {{{', '.join(pairs)}}}\n{''.join(late)} return d", known)  # noqa: S102
    made: Callable[[Any], dict[str, Any]] = known["read"]
    return made


# from rows


class _Places(NamedTuple):
    """Where a row has the columns of a model."""

    columns: tuple[tuple[str, int], ...]
    key: int
    ones: tuple["_Places", ...]


@cache
def _of_rows(plan: Plan, places: _Places) -> Callable[..., list[dict[str, Any]]]:
    """What makes the dictionaries of rows, given its lists by the key of their owner."""

    def literal(plan: Plan, places: _Places) -> str:
        if plan.is_key:
            return f"r[{places.key}]"
        found = dict(places.columns)
        pairs = [f"{key!r}: r[{found[name]}]" for key, name in plan.columns]
        for (key, _, inside), its in zip(plan.ones, places.ones, strict=True):
            pairs.append(f"{key!r}: None if r[{its.key}] is None else {literal(inside, its)}")
        return f"{{{', '.join(pairs + lists)}}}" if plan is whole else f"{{{', '.join(pairs)}}}"

    whole = plan
    lists = [f"{key!r}: many[{place}][r[{places.key}]]" for place, (key, _, _) in enumerate(plan.many)]
    made: Callable[..., list[dict[str, Any]]] = eval(f"lambda rows, many: [{literal(plan, places)} for r in rows]")
    return made


@cache
def is_usual(kind: Any) -> bool:
    """Whether a class of querysets reads its rows as Django does."""
    names = ("_fetch_all", "__iter__", "iterator", "_clone", "_chain")
    return all(getattr(kind, name) is getattr(QuerySet, name) for name in names)


def _added(query: Any) -> list[str]:
    """The columns that tell whose each object is: Django moves them from `extra` to annotations in 6.2."""
    names = (*vars(query).get("extra", ()), *query.annotations)
    return [name for name in names if name.startswith("_prefetch_related_val_")]


def _is_open(asked: Any) -> bool:
    """Whether a query was not read, and gives the objects of its model with nothing more."""
    query, state = asked.query, vars(asked)
    usual: Any = is_usual  # its argument is a class, which mypy finds not hashable
    return (
        usual(type(asked))
        and state["_result_cache"] is None
        and state["_iterable_class"] is ModelIterable
        and query.default_cols
        and not (query.distinct or query.combinator or query.annotations or query.select_for_update)
        and not vars(query).get("extra")
        and query.deferred_loading == (frozenset(), True)
    )


def _owner(found: Any) -> Any:
    """The foreign key that tells whose each object of a list is."""
    field = found.rel.field
    if type(found) is ReverseManyToOneDescriptor:
        return field
    name = field.m2m_reverse_field_name() if found.reverse else field.m2m_field_name()
    return found.through._meta.get_field(name)


@cache
def _has_rows(plan: Plan) -> bool:
    """Whether rows have all that a plan reads."""
    for model in plan.models():
        if columns(model) is None or model._meta.pk not in model._meta.concrete_fields:
            return False
    if any(may_miss(plan.model, name) or inside.many for _, name, inside in plan.ones):
        return False
    for _, name, inside in plan.many:
        found = getattr_static(plan.model, name)
        if not is_listed(plan.model, name) or inside.ones:
            return False
        if _owner(found).target_field is not plan.model._meta.pk:
            return False
    return all(_has_rows(inside) for _, _, inside in (*plan.ones, *plan.many))


def _joined(plan: Plan) -> dict[str, Any]:
    return {name: _joined(inside) for _, name, inside in plan.ones}


def _is_in(joined: dict[str, Any], asked: Any) -> bool:
    return all(name in asked and _is_in(inside, asked[name]) for name, inside in joined.items())


@cache
def _lookups(plan: Plan) -> frozenset[str]:
    """What `prefetch_related` is asked for these lists."""
    return frozenset(
        path for _, name, inside in plan.many for path in (name, *(f"{name}__{more}" for more in _lookups(inside)))
    )


def _paths(lookup: str) -> Iterator[str]:
    names = lookup.split("__")
    return ("__".join(names[: end + 1]) for end in range(len(names)))


def can_read(asked: Any, plan: Plan) -> bool:
    """Whether the rows of a query give what its objects would, with as many queries."""
    if not (isinstance(asked, QuerySet) and _has_rows(plan) and _is_open(asked)):
        return False
    lookups: Any = vars(asked)["_prefetch_related_lookups"]
    if plan.ones and not (type(joined := asked.query.select_related) is dict and _is_in(_joined(plan), joined)):
        return False
    if lookups or plan.many:
        if settings.DATABASE_ROUTERS or not all(type(one) is str for one in lookups):
            return False
        if {path for one in lookups for path in _paths(one)} != _lookups(plan):
            return False
    if any(
        signal.receivers and signal.has_listeners(model) for signal in (pre_init, post_init) for model in plan.models()
    ):
        return False
    return all(_is_open(model._default_manager.all()) for model in _listed(plan))


@cache
def _listed(plan: Plan) -> tuple[Any, ...]:
    """The models with a manager of their own, which may ask for more."""
    models = {model for _, _, inside in plan.many for model in (inside.model, *_listed(inside))}
    return tuple(model for model in models if type(model._default_manager).get_queryset is not BaseManager.get_queryset)


@cache
def _loading(plan: Plan, by: str) -> tuple[frozenset[str], bool]:
    """The columns to ask for, as `only()` says it. Django adds the key."""
    read = {name for _, name in plan.columns}
    names = {field.name for field in plan.model._meta.concrete_fields if field.attname in read}
    names |= {by} if by else set()
    if not plan.ones and len(names | {plan.model._meta.pk.name}) == len(plan.model._meta.concrete_fields):
        return frozenset(), True
    for _, name, inside in plan.ones:
        inner, _ = _loading(inside, "")
        names |= {
            name,
            *(f"{name}__{one}" for one in inner or {field.name for field in inside.model._meta.concrete_fields}),
        }
    return frozenset(names or {plan.model._meta.pk.name}), False


def _placed(plan: Plan, info: Any, select: Any) -> _Places:
    found = {select[place][0].target.attname: place for place in info["select_fields"]}
    inside = {one["field"].name: one for one in info.get("related_klass_infos", ())}
    return _Places(
        tuple(found.items()),
        found[plan.model._meta.pk.attname],
        tuple(_placed(one, inside[name], select) for _, name, one in plan.ones),
    )


def _related_query(model: Any, name: str, key: Any, keys: list[Any], db: str) -> tuple[Any, str, Any]:
    """The query of `prefetch_related` for the objects with these keys, the column that tells whose they are, and how."""
    found: Any = getattr_static(model, name)
    manager = getattr(model.from_db(db, [key], keys[:1]), name)
    without_owner: Any = super(type(manager), manager)
    asked = without_owner.get_queryset()
    asked = asked.using(asked._db or db)
    if type(found) is ManyToManyDescriptor:
        asked, owner_of, owned_by, *_ = manager.get_prefetch_querysets(keys, [asked])
        (column,) = _added(asked.query)
        # Django compares what the database has, which may be a text for a UUID
        owners = {owned_by(SimpleNamespace(**{key: one})): one for one in keys}
        return asked, column, lambda value: owners[owner_of(SimpleNamespace(**{column: value}))]
    field = found.rel.field
    return asked.filter(**{f"{field.name}__in": keys}), field.name, None


def _read(asked: Any, plan: Plan, by: str = "") -> tuple[list[dict[str, Any]], list[Any]]:
    """The dictionaries, and the value of a column for each."""
    query = asked.query.clone()
    query.select_related = _joined(plan) or False
    is_added = by in _added(query)
    query.deferred_loading = _loading(plan, "" if is_added else by)
    compiler = query.get_compiler(using=asked.db)
    rows: list[Any] = [*compiler.results_iter(compiler.execute_sql())]
    if not rows:
        return [], []
    places = _placed(plan, compiler.klass_info, compiler.select)
    many = [_many(plan, name, inside, [row[places.key] for row in rows], asked.db) for _, name, inside in plan.many]
    values = []
    if by:
        attribute = "" if is_added else plan.model._meta.get_field(by).attname
        place = compiler.annotation_col_map[by] if is_added else dict(places.columns)[attribute]
        values = [row[place] for row in rows]
    return _of_rows(plan, places)(rows, many), values


def _many(plan: Plan, name: str, inside: Plan, keys: list[Any], db: str) -> dict[Any, list[dict[str, Any]]]:
    """The dictionaries of related objects, by the key of their owner."""
    asked, by, owner = _related_query(plan.model, name, plan.model._meta.pk.attname, keys, db)
    found, owners = _read(asked, inside, by)
    if owner:
        known = {value: owner(value) for value in {*owners}}
        owners = [known[value] for value in owners]
    grouped: dict[Any, list[dict[str, Any]]] = {key: [] for key in keys}
    for one, key in zip(found, owners, strict=True):
        grouped[key].append(one)
    return grouped


def read(asked: Any, plan: Plan) -> Rows:
    rows = Rows(_read(asked, plan)[0])
    rows.model = plan.model
    return rows


def dictionaries(value: Any, plan: Plan) -> Any:
    """Of an object, or of each in a list."""
    if type(value) is Rows:
        return value
    make = of_object(plan)
    return [*map(make, value)] if type(value) is list else make(value)
