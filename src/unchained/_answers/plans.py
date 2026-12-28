"""
What an answer reads of a model, and dictionaries with just that.

They come from objects, or from the rows of a query that no one has read yet: it then makes no object. The functions
that make them are written for each plan, as `namedtuple` writes its own.

Django loads the relations of a list in two ways: a join (`select_related`), or another query for all the objects
(`prefetch_related`). Rows are read in the same ways, with as many queries, and in the same order:

- Only the columns of the answer are asked. When the order of the query does not give each row its place, the database
  chooses, and an index that has all these columns would be read in place of the table: other rows would come first.
  So a column that is in no index is asked with them (`_steady`).
- A relation that unchained added (see `relations`) becomes a join when the order gives each row its place, by its key
  or a unique column. It saves a query. It is an outer join: no row leaves because what it points to is missing.
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cached_property, wraps
from inspect import getattr_static
from operator import attrgetter
from types import SimpleNamespace
from typing import Any, Concatenate, NamedTuple, ParamSpec, TypeVar

from django.conf import settings
from django.db.models import CharField, IntegerField, QuerySet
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

from .._keeping import with_its_class
from .._patches.django.models import columns
from .._patches.django.prefetch import related

P = ParamSpec("P")
T = TypeVar("T")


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
    #: what was worked out about it, see `_with_its_plan`
    kept: dict[Any, Any] = field(default_factory=dict, repr=False)

    @cached_property
    def of_object(self) -> Callable[[Any], Any]:
        """What makes a dictionary of an object."""
        return _of_object(self)

    def models(self) -> Iterator[Any]:
        yield self.model
        for _, _, inside in (*self.ones, *self.many):
            yield from inside.models()


def _with_its_plan(function: Callable[Concatenate[Plan, P], T]) -> Callable[Concatenate[Plan, P], T]:
    """Works something out once for each plan, which holds it: both leave the memory with the schema."""

    @wraps(function)
    def asked(plan: Plan, /, *others: P.args, **named: P.kwargs) -> T:
        key = function, others
        if key not in plan.kept:
            plan.kept[key] = function(plan, *others, **named)
        found: T = plan.kept[key]
        return found

    return asked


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


@with_its_class
def is_listed(model: Any, name: str) -> bool:
    """Whether `all()` of a manager is Django's, which gives what was prefetched."""
    return bool(getattr(model, name).related_manager_cls.all is BaseManager.all)


def _of_object(plan: Plan) -> Callable[[Any], Any]:
    if plan.is_key:
        return attrgetter(plan.columns[0][1])
    known: dict[str, Any] = {"related": related}
    pairs = [f"{key!r}: o.{name}" for key, name in plan.columns]
    late = []
    for place, (key, name, inside) in enumerate((*plan.ones, *plan.many)):
        known[f"f{place}"] = inside.of_object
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

#: Relations that come with the rows themselves, each with those inside
Joins = tuple[tuple[str, "Joins"], ...]
#: Where a query keeps the relations that unchained asks for, and not the view
ADDED = "_unchained_added"


class Reading(NamedTuple):
    """How to read the rows of a query."""

    plan: Plan
    joined: Joins
    #: the joins that the view did not ask for, as `author__country`
    added: tuple[str, ...]
    #: whether the order of the query gives each row its place
    is_settled: bool


class _Places(NamedTuple):
    """Where a row has the columns of a model."""

    columns: tuple[tuple[str, int], ...]
    key: int
    #: None for a relation that has a query of its own
    ones: tuple["_Places | None", ...]


@_with_its_plan
def _of_rows(plan: Plan, places: _Places) -> Callable[..., list[dict[str, Any]]]:
    """What makes the dictionaries of rows, given related objects by key: single ones, then lists by their owner."""

    def literal(plan: Plan, places: _Places) -> str:
        if plan.is_key:
            return f"r[{places.key}]"
        found = dict(places.columns)
        pairs = [f"{key!r}: r[{found[name]}]" for key, name in plan.columns]
        for place, ((key, name, inside), its) in enumerate(zip(plan.ones, places.ones, strict=True)):
            if its:
                pairs.append(f"{key!r}: None if r[{its.key}] is None else {literal(inside, its)}")
            else:
                pairs.append(f"{key!r}: ones[{place}].get(r[{found[_foreign_key(plan.model, name).attname]}])")
        return f"{{{', '.join(pairs + lists)}}}" if plan is whole else f"{{{', '.join(pairs)}}}"

    whole = plan
    lists = [f"{key!r}: many[{place}][r[{places.key}]]" for place, (key, _, _) in enumerate(plan.many)]
    source = f"lambda rows, ones, many: [{literal(plan, places)} for r in rows]"
    made: Callable[..., list[dict[str, Any]]] = eval(source)
    return made


@with_its_class
def is_usual(kind: Any) -> bool:
    """Whether a class of querysets reads its rows as Django does."""
    names = ("_fetch_all", "__iter__", "iterator", "_clone", "_chain")
    return all(getattr(kind, name) is getattr(QuerySet, name) for name in names)


def _added_columns(query: Any) -> list[str]:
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


def _foreign_key(model: Any, name: str) -> Any:
    found: Any = getattr_static(model, name)
    return found.field


def _owner(found: Any) -> Any:
    """The foreign key that tells whose each object of a list is."""
    field = found.rel.field
    if type(found) is ReverseManyToOneDescriptor:
        return field
    name = field.m2m_reverse_field_name() if found.reverse else field.m2m_field_name()
    return found.through._meta.get_field(name)


def has_usual_base(model: Any) -> bool:
    """Whether a relation to this model finds any object, as a join does: its base manager may leave some out."""
    return type(model._base_manager).get_queryset is BaseManager.get_queryset


@_with_its_plan
def _has_rows(plan: Plan) -> bool:
    """Whether rows have all that a plan reads."""
    for model in plan.models():
        if columns(model) is None or model._meta.pk not in model._meta.concrete_fields:
            return False
    if any(may_miss(plan.model, name) for _, name, _ in plan.ones):
        return False
    return all(_has_rows(inside) for _, _, inside in (*plan.ones, *plan.many))


@_with_its_plan
def _lookups(plan: Plan, joined: Joins = ()) -> frozenset[str] | None:
    """What `prefetch_related` is asked for the relations that are not joined, or None if it does more than here."""
    apart = [(name, inside) for _, name, inside in plan.ones if name not in dict(joined)]
    for name, inside in apart:
        if _foreign_key(plan.model, name).target_field is not inside.model._meta.pk or not has_usual_base(inside.model):
            return None
    for _, name, inside in plan.many:
        if _owner(getattr_static(plan.model, name)).target_field is not plan.model._meta.pk:
            return None
        if not is_listed(plan.model, name):
            return None
        if any(
            _foreign_key(inside.model, one) is _owner(getattr_static(plan.model, name)) for _, one, _ in inside.ones
        ):
            return None  # Django gives its owner to each object, and asks for nothing
        apart.append((name, inside))
    paths = set[str]()
    for name, inside in apart:
        if (more := _lookups(inside)) is None:
            return None
        paths |= {name, *(f"{name}__{one}" for one in more)}
    return frozenset(paths)


def _paths(lookup: str) -> Iterator[str]:
    names = lookup.split("__")
    return ("__".join(names[: end + 1]) for end in range(len(names)))


def _joined(plan: Plan, asked: dict[str, Any]) -> Joins | None:
    """The relations of a plan that `select_related` asks for, or None when one lacks what is read inside."""
    found = []
    for _, name, inside in plan.ones:
        if name in asked:
            its = _joined(inside, asked[name])
            if its is None or len(its) != len(inside.ones) or inside.many:
                return None
            found.append((name, its))
    return tuple(found)


@_with_its_plan
def _can_join(plan: Plan, added: frozenset[str]) -> dict[str, tuple[Joins, tuple[str, ...]]]:
    """The relations that unchained added and that a join can load, each with those inside and all their paths."""
    found = {}
    for _, name, inside in plan.ones:
        within = _can_join(inside, frozenset(one.removeprefix(f"{name}__") for one in added if one != name))
        if name in added and len(within) == len(inside.ones) and not inside.many and has_usual_base(inside.model):
            its = tuple((one, joins) for one, (joins, _) in within.items())
            found[name] = its, (name, *(f"{name}__{one}" for _, paths in within.values() for one in paths))
    return found


@with_its_class
def _unique(model: Any) -> frozenset[str]:
    """What gives each object of a model its own place when they are ordered by it."""
    fields = [one for one in model._meta.concrete_fields if one.unique and not one.null]
    return frozenset({"pk", *(name for one in fields for name in (one.name, one.attname))})


def _is_settled(query: Any) -> bool:
    """Whether the order of a query leaves nothing to the database: one of its columns is unique."""
    ordering = query.order_by or (query.get_meta().ordering if query.default_ordering else ())
    # Django follows an `extra(order_by=...)` before any other
    return not query.extra_order_by and any(
        type(one) is str and one.removeprefix("-") in _unique(query.model) for one in ordering
    )


def reading(asked: Any, plan: Plan) -> Reading | None:
    """How rows give what the objects of a query would, or None when they do not."""
    if not (isinstance(asked, QuerySet) and _has_rows(plan) and _is_open(asked)):
        return None
    query, state = asked.query, vars(asked)
    lookups: Any = state["_prefetch_related_lookups"]
    related: Any = query.select_related or {}
    # `select_related()` alone follows what it finds
    joined = (None if related is True else _joined(plan, related)) if plan.ones else ()
    if joined is None:
        return None
    if (known := state["_known_related_objects"]) and not {one.name for one in known}.isdisjoint(
        name for _, name, _ in plan.ones
    ):
        return None  # objects that the view has already, and may have changed
    if lookups or plan.many or len(joined) != len(plan.ones):
        if settings.DATABASE_ROUTERS or not all(type(one) is str for one in lookups):
            return None
        wanted = _lookups(plan, joined)
        if wanted is None or wanted != {path for one in lookups for path in _paths(one)}:
            return None
    listened = [signal for signal in (pre_init, post_init) if signal.receivers]
    if listened and any(signal.has_listeners(model) for signal in listened for model in plan.models()):
        return None
    if not all(_is_open(model._default_manager.all()) for model in _listed(plan)):
        return None
    added: tuple[str, ...] = ()
    is_settled = _is_settled(query)
    if (mine := state.get(ADDED)) and is_settled:
        for name, (its, paths) in _can_join(plan, mine).items():
            joined, added = (*joined, (name, its)), (*added, *paths)
    return Reading(plan, joined, added, is_settled)


@_with_its_plan
def _listed(plan: Plan) -> tuple[Any, ...]:
    """The models with a manager of their own, which may ask for more."""
    models = {model for _, _, inside in plan.many for model in (inside.model, *_listed(inside))}
    models |= {model for _, _, inside in plan.ones for model in _listed(inside)}
    return tuple(model for model in models if type(model._default_manager).get_queryset is not BaseManager.get_queryset)


def _as_asked(joined: Joins) -> dict[str, Any]:
    """As `select_related` keeps them."""
    return {name: _as_asked(inside) for name, inside in joined}


@with_its_class
def _steady(model: Any) -> frozenset[str]:
    """The columns that are in no index that Django knows; none when one is made of expressions, which may use any."""
    options = model._meta
    indexes = [*options.indexes, *options.constraints]
    if any(getattr(one, "expressions", ()) for one in indexes):
        return frozenset()
    names = {name for one in indexes for name in (*getattr(one, "fields", ()), *getattr(one, "include", ()))}
    names = {name.removeprefix("-") for name in names} | {name for group in options.unique_together for name in group}
    fields = options.concrete_fields
    return frozenset(one.name for one in fields if not (one.unique or one.db_index or one.name in names))


def _steadied(model: Any, names: set[str]) -> set[str]:
    """These columns, and what it takes for the database to read the table for them."""
    fields = {one.name: one for one in model._meta.concrete_fields}
    steady = [name for name in fields if name in _steady(model)]
    if not steady:
        return {*fields}
    if not names.isdisjoint(steady):
        return names
    # one that is short, and that Django does not convert
    return names | {min(steady, key=lambda name: not isinstance(fields[name], CharField | IntegerField))}


@_with_its_plan
def _loading(plan: Plan, joined: Joins, by: str, is_settled: bool) -> tuple[frozenset[str], bool]:
    """The columns to ask for, as `only()` says it. Django adds the key."""
    read = {name for _, name in plan.columns}
    names = {field.name for field in plan.model._meta.concrete_fields if field.attname in read}
    names |= {by} if by else set()
    names |= {name for _, name, _ in plan.ones}  # the key of the object, wherever it is
    names = names if is_settled else _steadied(plan.model, names)
    if not joined and len(names | {plan.model._meta.pk.name}) == len(plan.model._meta.concrete_fields):
        return frozenset(), True
    for _, name, inside in plan.ones:
        if name in dict(joined):
            inner, _ = _loading(inside, dict(joined)[name], "", is_settled)
            names |= {f"{name}__{one}" for one in inner or {field.name for field in inside.model._meta.concrete_fields}}
    return frozenset(names or {plan.model._meta.pk.name}), False


def _placed(plan: Plan, joined: Joins, info: Any, select: Any) -> _Places:
    found = {select[place][0].target.attname: place for place in info["select_fields"]}
    inside = {one["field"].name: one for one in info.get("related_klass_infos", ())}
    joins = dict(joined)
    return _Places(
        tuple(found.items()),
        found[plan.model._meta.pk.attname],
        tuple(_placed(one, joins[name], inside[name], select) if name in joins else None for _, name, one in plan.ones),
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
        (column,) = _added_columns(asked.query)
        # Django compares what the database has, which may be a text for a UUID
        owners = {owned_by(SimpleNamespace(**{key: one})): one for one in keys}
        return asked, column, lambda value: owners[owner_of(SimpleNamespace(**{column: value}))]
    field = found.rel.field
    return asked.filter(**{f"{field.name}__in": keys}), field.name, None


def _join(query: Any, path: str) -> None:
    """Adds the tables of a relation, for `select_related` to use. Rows stay when there is nothing on the other side."""
    start = query.get_initial_alias()
    before = {*query.alias_map}
    for alias in query.setup_joins(path.split("__"), query.get_meta(), start).joins:
        if alias not in before:
            query.alias_map[alias] = query.alias_map[alias].promote()


def _read(asked: Any, how: Reading, by: str = "") -> tuple[list[dict[str, Any]], list[Any]]:
    """The dictionaries, and the value of a column for each."""
    plan = how.plan
    query = asked.query.clone()
    is_added = by in _added_columns(query)
    query.select_related = _as_asked(how.joined) or False
    query.deferred_loading = _loading(plan, how.joined, "" if is_added else by, how.is_settled)
    for path in how.added:
        _join(query, path)
    compiler = query.get_compiler(using=asked.db)
    rows: list[Any] = [*compiler.results_iter(compiler.execute_sql())]
    if not rows:
        return [], []
    places = _placed(plan, how.joined, compiler.klass_info, compiler.select)
    columns = dict(places.columns)
    ones: list[Any] = []
    for (_, name, inside), its in zip(plan.ones, places.ones, strict=True):
        key = None if its else columns[_foreign_key(plan.model, name).attname]
        ones.append(None if key is None else _ones(plan, name, inside, [row[key] for row in rows], asked.db))
    many = [_many(plan, name, inside, [row[places.key] for row in rows], asked.db) for _, name, inside in plan.many]
    values = []
    if by:
        attribute = "" if is_added else plan.model._meta.get_field(by).attname
        place = compiler.annotation_col_map[by] if is_added else columns[attribute]
        values = [row[place] for row in rows]
    return _of_rows(plan, places)(rows, ones, many), values


def _ones(plan: Plan, name: str, inside: Plan, keys: list[Any], db: str) -> dict[Any, dict[str, Any]]:
    """The dictionaries of the objects with these keys, by key."""
    if not (wanted := [*dict.fromkeys(key for key in keys if key is not None)]):
        return {}
    key = _foreign_key(plan.model, name).target_field.name
    asked = inside.model._base_manager.using(db).filter(**{f"{key}__in": wanted})
    found, owners = _read(asked, Reading(inside, (), (), True), key)
    return dict(zip(owners, found, strict=True))


def _many(plan: Plan, name: str, inside: Plan, keys: list[Any], db: str) -> dict[Any, list[dict[str, Any]]]:
    """The dictionaries of related objects, by the key of their owner."""
    asked, by, owner = _related_query(plan.model, name, plan.model._meta.pk.attname, keys, db)
    found, owners = _read(asked, Reading(inside, (), (), _is_settled(asked.query)), by)
    if owner:
        known = {value: owner(value) for value in {*owners}}
        owners = [known[value] for value in owners]
    grouped: dict[Any, list[dict[str, Any]]] = {key: [] for key in keys}
    for one, key in zip(found, owners, strict=True):
        grouped[key].append(one)
    return grouped


def read(asked: Any, how: Reading) -> Rows:
    rows = Rows(_read(asked, how)[0])
    rows.model = how.plan.model
    return rows


def dictionaries(value: Any, plan: Plan) -> Any:
    """Of an object, or of each in a list."""
    if type(value) is Rows:
        return value
    return [*map(plan.of_object, value)] if type(value) is list else plan.of_object(value)
