"""
A query is prepared once by its shape.

What Django does: a query goes through the same steps each time. `Query.add_q` finds what `filter(author__name="a")`
means, `SQLCompiler.as_sql` writes the text, `QuerySet.get` and `first` copy the query a few times before both.

Why we change it: only the values are new from one request to the next. On our machine a filter took 121 microseconds to
become a text, and `get` 75 before it reached the database. Ours take 16 and 29.

How: the shape is all that the text depends on: tables, joins, columns, comparisons, the types of the values. What a step
gives is kept by the shape of what it is given. The values never are. For the next ones:

- Django's own `build_lookup` makes each condition again, and its `process_rhs` checks and converts the value. When it
  makes another kind of condition of it (`None` gives `IS NULL`), the shape is another one too;
- the place of each parameter was noted while Django wrote the text the first time: see `_tracked`.

A part of a query says what goes in the shape with `_shaped`. A query with any part that has not done so is Django's
from end to end: an expression, a subquery, a comparison of a package, a class of querysets with its own `filter`...

What it costs: a shape that was never seen takes about a third longer than with Django alone. What is kept takes up to
about 16 MB for each process, then what was not used for the longest time leaves. All of it is forgotten when a model or
a comparison is registered.
"""

import datetime
import decimal
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext, suppress
from functools import wraps
from inspect import getattr_static
from operator import attrgetter, is_
from types import NoneType
from typing import Any, NamedTuple

from django.db import models
from django.db.models import Model, Q, lookups
from django.db.models.expressions import Col
from django.db.models.fields import related_lookups
from django.db.models.options import Options
from django.db.models.query import MAX_GET_RESULTS, QuerySet
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.compiler import SQLCompiler, SQLInsertCompiler
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import InsertQuery
from django.db.models.sql.where import AND, WhereNode

from ..._keeping import UpToSize, with_its_class

_compiler: Any = SQLCompiler
_inserter: Any = SQLInsertCompiler
_query: Any = Query
_queryset: Any = QuerySet
_django_text: Any = _compiler.as_sql
_django_insert: Any = _inserter.as_sql
_django_filter: Any = _query.add_q
_django_get: Any = _queryset.get
_django_first: Any = _queryset.first

#: By shape, what was prepared, or None for what is left to Django.
_prepared = UpToSize(16_000_000)


def _size(part: Any) -> int:
    """About the bytes of a shape: those of its texts, and what Python takes for each thing."""
    if type(part) is str:
        return 50 + len(part)
    return 50 + sum(map(_size, part)) if type(part) is tuple else 40


def _keep(key: Any, new: Any) -> None:
    _prepared.keep(key, new, 2000 + _size(key) + _size(getattr(new, "sql", "")))


class _Other(Exception):
    """A part that has not told its shape."""


# The shape of each part

_SHAPES: dict[type, Callable[["_Reader", Any], Any]] = {}
_Shape = Callable[["_Reader", Any], Any]


def _shaped(*kinds: Any) -> Callable[[_Shape], _Shape]:
    def declare(shape: _Shape) -> _Shape:
        _SHAPES.update(dict.fromkeys(kinds, shape))
        return shape

    return declare


class _Reader:
    """Reads the shape of a query, and its values as parameters."""

    def __init__(self, compiler: Any) -> None:
        self.compiler = compiler
        self.params: list[Any] = []
        #: where the parameters of each comparison begin, by the `id` of the comparison
        self.places: dict[int, int] = {}
        #: the shape has their `id`, which nothing else must get
        self.kept: list[Any] = []

    def shape(self, part: Any) -> Any:
        if not (shape := _SHAPES.get(type(part))):
            raise _Other
        return shape(self, part)

    def id(self, value: Any) -> int:
        self.kept.append(value)
        return id(value)


@_shaped(Col)
def _column(reader: _Reader, column: Any) -> Any:
    return column.alias, reader.id(column.target), reader.id(column.output_field)


@_shaped(BaseTable)
def _table(_: _Reader, table: Any) -> Any:
    return table.table_name, table.table_alias


@_shaped(Join)
def _join(reader: _Reader, table: Any) -> Any:
    if table.filtered_relation:
        raise _Other
    names = table.table_name, table.table_alias, table.parent_alias, table.join_type, table.nullable
    return *names, reader.id(table.join_field)


@_shaped(WhereNode)
def _where(reader: _Reader, node: Any) -> Any:
    return node.connector, node.negated, tuple(map(reader.shape, node.children))


@_shaped(
    *(lookups.Exact, lookups.IExact, lookups.In, lookups.Range),
    *(lookups.GreaterThan, lookups.GreaterThanOrEqual, lookups.LessThan, lookups.LessThanOrEqual),
    *(lookups.Contains, lookups.IContains, lookups.StartsWith, lookups.IStartsWith),
    *(lookups.EndsWith, lookups.IEndsWith),
    *(related_lookups.RelatedExact, related_lookups.RelatedIn),
    *(related_lookups.RelatedGreaterThan, related_lookups.RelatedGreaterThanOrEqual),
    *(related_lookups.RelatedLessThan, related_lookups.RelatedLessThanOrEqual),
    *(
        kind
        for name, kind in vars(lookups).items()
        if name.startswith("Integer") and isinstance(kind, type) and issubclass(kind, lookups.Lookup)
    ),
)
def _comparison(reader: _Reader, node: Any) -> Any:
    if node.bilateral_transforms or hasattr(node.rhs, "as_sql") or type(node.lhs) is not Col:
        raise _Other
    sql, params = node.process_rhs(reader.compiler, reader.compiler.connection)
    if id(node) in reader.places:
        raise _Other  # one comparison that is there twice: two others may have this shape, with two values
    reader.places[id(node)] = len(reader.params)
    if type(node.rhs) is bool:
        sql = sql, node.rhs  # `WHERE active` for `active=True`
    elif type(sql) is not str:
        sql = tuple(sql)
    reader.params.extend(params)
    return type(node), _column(reader, node.lhs), sql


@_shaped(lookups.IsNull, related_lookups.RelatedIsNull)
def _is_null(reader: _Reader, node: Any) -> Any:
    if node.bilateral_transforms or type(node.lhs) is not Col:
        raise _Other
    return type(node), _column(reader, node.lhs), type(node.rhs), node.rhs  # `1 == True`, which Django refuses


#: What the shape of a query says, or what has no effect on its text.
_KNOWN = {
    *("model", "alias_map", "alias_refcount", "where", "select", "default_cols", "values_select", "selected"),
    *("low_mark", "high_mark", "order_by", "default_ordering", "standard_ordering", "extra_order_by"),
    *("distinct", "distinct_fields", "select_related", "max_depth", "deferred_loading", "extra", "extra_tables"),
    *("extra_select_mask", "values_select_all", "annotations", "annotation_select_mask"),
    *("alias_cols", "alias_prefix", "subq_aliases", "table_map", "used_aliases", "filter_is_sticky"),
    *("_extra_select_cache", "_annotation_select_cache", "base_table", "_lookup_joins"),
}


@_shaped(Query)
def _whole(reader: _Reader, query: Any) -> Any:
    # some are only there before Django 6.2, where reading them on the query is a warning
    values = vars(query)
    if any(values[name] for name in values.keys() - _KNOWN):
        raise _Other
    extra, extra_mask = values.get("extra"), values.get("extra_select_mask")
    extra_ordering = values.get("extra_order_by", ())
    ordering = query.order_by or extra_ordering
    if not ordering and query.default_ordering:
        ordering = query.get_meta().ordering
    selected, annotations = getattr(query, "selected", None), query.annotations
    mask = query.annotation_select_mask
    return (
        (reader.id(query.model), query.get_meta().db_table),
        (query.is_sliced, query.distinct, query.distinct_fields, query.max_depth),
        (query.default_cols, query.default_ordering, query.standard_ordering, query.alias_cols, query.alias_prefix),
        _tables(reader, query),
        _where(reader, query.where),
        tuple(map(reader.shape, query.select)),
        (query.values_select, values.get("values_select_all")),
        selected and tuple(selected.items()),
        (frozenset(query.deferred_loading[0]), query.deferred_loading[1]),
        _frozen(query.select_related),
        # Django notes whether the order is that of the model
        bool(query.order_by or extra_ordering),
        _texts(ordering),
        _texts(extra_ordering),
        query.extra_tables,
        None if extra_mask is None else frozenset(extra_mask),
        tuple([(name, _without_params(*value)) for name, value in extra.items()]) if extra else None,
        tuple([(name, reader.shape(value)) for name, value in annotations.items()]) if annotations else None,
        None if mask is None else tuple(mask),
    )


def _tables(reader: _Reader, query: Any) -> Any:
    counts = query.alias_refcount
    return tuple([(alias, reader.shape(table), counts[alias]) for alias, table in query.alias_map.items()])


def _names(query: Any) -> Any:
    """What the next conditions do with the tables that are there."""
    if not query.alias_map and not query.table_map and not query.used_aliases:
        return query.filter_is_sticky
    names = tuple([(name, tuple(aliases)) for name, aliases in query.table_map.items()])
    return query.filter_is_sticky, names, frozenset(query.used_aliases)


def _without_params(sql: Any, params: Any) -> Any:
    if params:
        raise _Other
    return sql


def _frozen(related: Any) -> Any:
    if isinstance(related, dict):
        return tuple([(name, _frozen(inside)) for name, inside in related.items()])
    return related


def _texts(names: Iterable[Any]) -> tuple[str, ...]:
    if any(type(name) is not str for name in names):
        raise _Other
    return tuple(names)


# The shape of a condition before Django reads it, `Q(id=5)`

_PLAIN = {str, int, float, decimal.Decimal, uuid.UUID, datetime.datetime, datetime.date, datetime.time, bytes}
_SEVERAL = {list, tuple, set, frozenset}


def _value(value: Any) -> Any:
    kind = type(value)
    if kind is bool:
        return value  # `isnull=True` has other joins than `isnull=False`
    if kind in _PLAIN:
        if value == "":  # NULL for some databases
            raise _Other
        return kind
    if kind in _SEVERAL:
        inside = {*map(type, value)}
        if not inside or not all(one in _PLAIN or issubclass(one, Model) for one in inside):
            raise _Other
        return kind, frozenset(inside)
    if isinstance(value, Model):
        return kind
    raise _Other


def _asked(children: Iterable[Any], values: list[Any]) -> Any:
    """The shape of conditions, once their values are in the list."""
    names = list[Any]()
    for child in children:
        if type(child) is tuple:
            name, value = child
            names.append((name, _value(value)))
            values.append(value)
        elif type(child) is Q:
            names.append((child.connector, child.negated, _asked(child.children, values)))
        else:
            raise _Other
    return tuple(names)


class _Condition(NamedTuple):
    """A condition without its value, which Django's own function puts back."""

    name: str
    lhs: Any
    kind: type

    def of(self, value: Any) -> Any:
        """
        The condition on another value, as `Query.build_lookup` makes it.

        That is where Django decides what a value means: `None` gives `IS NULL`, or an error. When it makes something
        else of this value than of the first one, the query has another shape, and Django makes all of it.
        """
        # Django reads the items of a list, for what it is not here: it gets a copy
        made = _build(None, [self.name], self.lhs, value.copy() if type(value) is list else value)
        if type(made) is not self.kind:
            raise _Other
        return made


_build: Any = _query.build_lookup


def _condition(leaf: Any) -> _Condition:
    if type(leaf) not in _SHAPES or type(leaf.lhs) is not Col:
        raise _Other
    return _Condition(leaf.lookup_name, leaf.lhs, type(leaf))


def _without_values(node: Any) -> Any:
    """The same conditions, without what was asked the first time: it may be private."""
    if type(node) is not WhereNode:
        return _condition(node)
    return node.connector, node.negated, [*map(_without_values, node.children)]


def _again(node: Any, values: Iterator[Any]) -> Any:
    if type(node) is _Condition:
        return node.of(next(values))
    connector, negated, children = node
    return WhereNode([_again(child, values) for child in children], connector, negated)


def _leaves(node: Any) -> list[Any]:
    return [leaf for child in node.children for leaf in (_leaves(child) if type(child) is WhereNode else [child])]


def _is_same(one: Any, other: Any) -> bool:
    return vars(one).keys() == vars(other).keys() and type(one.rhs) is type(other.rhs) and bool(one.rhs == other.rhs)


def _conditions(leaves: list[Any], values: list[Any]) -> list[_Condition]:
    """What Django made of the values, one condition for each: it keeps their order."""
    found = [*map(_condition, leaves)]
    if len(found) != len(values) or not all(map(_is_same, leaves, map(_Condition.of, found, values))):
        raise _Other
    return found


def _are_apart(leaves: list[Any]) -> bool:
    """Django drops a condition that is there twice: that depends on the values."""
    return len({(type(leaf), leaf.lhs) for leaf in leaves}) == len(leaves)


# A filter

#: What a filter changes in a query.
_CHANGED = {"alias_map", "alias_refcount", "table_map", "used_aliases", "where", "base_table", "_lookup_joins"}


class _Filter(NamedTuple):
    aliases: dict[str, Any]
    refcounts: dict[str, int]
    tables: dict[str, list[str]]
    used: set[str]
    others: dict[str, Any]
    #: what is added to the conditions of the query, without its values
    clause: Any
    kept: list[Any]


class _Adding:
    """In place of the conditions of a query, to see what is added to them."""

    clause: Any = None

    def __init__(self, where: Any) -> None:
        self.where = where

    def add(self, clause: Any, connector: str) -> None:
        self.clause = clause
        self.where.add(clause, connector)


def _filter_shape(reader: _Reader, query: Any, asked: Any, values: list[Any]) -> Any:
    if (
        type(query) is not _query
        or query.model is None
        or type(asked) is not Q
        or query.annotations
        or query._filtered_relations
        or type(query.where) is not WhereNode
    ):
        raise _Other
    tables = _tables(reader, query), _names(query), query.alias_prefix, query.alias_cols
    return reader.id(query.model), query.model._meta.db_table, tables, _asked([asked], values)


def _add_q(self: Any, q_object: Any, reuse_all: bool = False) -> Any:
    """
    In place of `Query.add_q`, which `filter` and `exclude` call.

    Django looks up each name (`author__name`), adds the tables it needs and makes a condition for each value. Ours
    does it once by shape. Later it adds the same tables, and has `build_lookup` make the conditions of the new values.
    """
    reader, values = _Reader(None), list[Any]()
    try:
        key = "filter", reuse_all, _filter_shape(reader, self, q_object, values)
        found = _prepared.get(key, ...)
        clause = _again(found.clause, iter(values)) if found and found is not ... else None
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error
        return _django_filter(self, q_object, reuse_all)
    if found is None:
        return _django_filter(self, q_object, reuse_all)
    if found is ...:
        before, where = {**vars(self)}, self.where
        self.where = adding = _Adding(where)
        try:
            _django_filter(self, q_object, reuse_all)
        finally:
            self.where = where
        return _keep(key, _filter(self, before, adding.clause, values, reader.kept))
    self.where.add(clause, AND)
    self.alias_map = {**found.aliases}
    self.alias_refcount = {**found.refcounts}
    self.table_map = {name: [*aliases] for name, aliases in found.tables.items()}
    self.used_aliases = {*found.used}
    vars(self).update(found.others)
    return None


def _filter(query: Any, before: dict[str, Any], clause: Any, values: list[Any], kept: list[Any]) -> _Filter | None:
    after = vars(query)
    if type(clause) is not WhereNode or any(after[name] is not before.get(name) for name in after.keys() - _CHANGED):
        return None
    leaves = _leaves(clause)
    try:
        _conditions(leaves, values)
    except Exception:  # noqa: BLE001 - this value means something else to Django, which has just used it
        return None
    if not _are_apart(leaves):
        return None
    return _Filter(
        {**query.alias_map},
        {**query.alias_refcount},
        {name: [*aliases] for name, aliases in query.table_map.items()},
        {*query.used_aliases},
        {name: after[name] for name in ("base_table", "_lookup_joins") if name in after},
        _without_values(clause),
        kept,
    )


# The text of a query

#: What a compiler knows once it has written its query.
_MADE = ("select", "klass_info", "annotation_col_map", "col_count", "has_extra_select", "_meta_ordering")


class _Text(NamedTuple):
    #: without `LIMIT 20 OFFSET 40`, which is not a value for a database: it chooses how to read with it
    sql: str
    made: dict[str, Any]
    #: the place of each of its parameters among those that the shape was read with; None when they are the same
    places: tuple[int, ...] | None
    #: the tables that Django adds to the query while it writes: those of the order, of `select_related`...
    tables: dict[str, Any]
    has_base: bool
    kept: list[Any]


def _database(reader: _Reader) -> Any:
    compiler = reader.compiler
    connection = compiler.connection
    return type(compiler), connection.alias, reader.id(connection.settings_dict), compiler.elide_empty


def _limits(compiler: Any) -> str:
    query = compiler.query
    return f" {compiler.connection.ops.limit_offset_sql(query.low_mark, query.high_mark)}" if query.is_sliced else ""


def _fill(compiler: Any, text: _Text) -> None:
    vars(compiler).update(text.made)
    compiler.where, compiler.having, compiler.qualify = compiler.query.where, None, None


class _Placed(NamedTuple):
    """A parameter on its way through Django's code, with where it comes from."""

    place: int
    value: Any


def _tracked(compiler: Any, reader: _Reader) -> tuple[str, tuple[Any, ...], tuple[int, ...] | None]:
    """
    What Django writes, and the place of each parameter in `reader.params`: None if one comes from somewhere else.

    Every part of a query is written by `compiler.compile`. Here it also says which comparison each parameter is from,
    and Django carries that to the end. So nothing is guessed from the values, which may be equal by accident.
    """
    usual = compiler.compile

    def compiling(node: Any) -> Any:
        sql, params = usual(node)
        start = reader.places.get(id(node))
        if start is None or not _same(params, reader.params[start : start + len(params)]):
            return sql, params
        return sql, [_Placed(start + place, value) for place, value in enumerate(params)]

    compiler.compile = compiling
    try:
        sql, params = _django_text(compiler)
    finally:
        del compiler.compile
    is_known = all(type(one) is _Placed for one in params)
    values = tuple([one.value if type(one) is _Placed else one for one in params])
    return sql, values, tuple([one.place for one in params]) if is_known else None


def _write(self: Any, with_limits: bool = True, with_col_aliases: bool = False) -> Any:
    """
    In place of `SQLCompiler.as_sql`, which writes the text of a query and lists its parameters.

    Django writes it again for each query. Ours asks each condition for its parameters, as Django does, which also gives
    the shape. A known shape has its text; `LIMIT` and `OFFSET` are added at the end.
    """
    if not with_limits or with_col_aliases:
        return _django_text(self, with_limits, with_col_aliases)
    reader = _Reader(self)
    try:
        key = "text", _database(reader), reader.shape(self.query)
        found = _prepared.get(key, ...)
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error: an empty list, a wrong type...
        return _django_text(self)
    if found is None:
        return _django_text(self)
    if found is not ...:
        _fill(self, found)
        _add_tables(self.query, found)
        return found.sql + _limits(self), _placed(reader, found)
    before = {*self.query.alias_map}
    sql, params, places = _tracked(self, reader)
    _keep(key, _text(self, sql, places, reader, before))
    return sql, params


def _placed(reader: _Reader, text: _Text) -> tuple[Any, ...]:
    params = reader.params
    return tuple(params if text.places is None else [params[place] for place in text.places])


def _text(compiler: Any, sql: str, places: tuple[int, ...] | None, reader: _Reader, before: set[str]) -> _Text | None:
    """What to keep of a text that Django has just written."""
    query, limits = compiler.query, _limits(compiler)
    if places is None or not sql.endswith(limits):
        return None
    return _Text(
        sql.removesuffix(limits),
        {name: getattr(compiler, name) for name in _MADE},
        None if places == (*range(len(reader.params)),) else places,
        {alias: table for alias, table in query.alias_map.items() if alias not in before},
        "base_table" in vars(query),
        reader.kept,
    )


def _add_tables(query: Any, text: _Text) -> None:
    for alias, table in text.tables.items():
        query.alias_map[alias] = table
        query.alias_refcount[alias] = 0
        query.table_map.setdefault(table.table_name, []).append(alias)
    if text.has_base:
        query.base_table  # noqa: B018 - it is kept once read


def _same(one: Any, other: Any) -> bool:
    return len(one) == len(other) and all(
        type(a) is type(b) and (a is b or a == b) for a, b in zip(one, other, strict=True)
    )


# `get` and `first`: a query made of another one, and read at once


class _Made(NamedTuple):
    #: without its conditions, whose values may be private
    query: Any
    text: _Text
    sql: str
    #: the conditions that are added, and their shapes
    conditions: list[_Condition]
    shapes: list[Any]


class _Ready:
    """A query for the classes of Django that make objects: its compiler has its text and its values."""

    def __init__(self, query: Any, compiler: Any) -> None:
        self.query, self.compiler = query, compiler

    def get_compiler(self, using: Any = None, connection: Any = None, elide_empty: bool = True) -> Any:
        return self.compiler

    def __getattr__(self, name: str) -> Any:
        return getattr(self.query, name)


def keeps(kind: Any, base: Any, *others: str) -> bool:
    """Whether a class runs the code of its base, but for the methods that are named. New names change nothing."""
    return all(
        getattr_static(kind, name, None) is value
        for name, value in [*vars(base).items()]  # another thread may keep something in the class
        if hasattr(value, "__get__") and name not in {"__dict__", "__weakref__", *others}
    )


#: What `get`, `first` and a prefetch never use.
_WRITING = (
    *("create", "acreate", "update", "aupdate", "delete", "adelete", "_raw_delete", "_update", "_insert"),
    *("get_or_create", "aget_or_create", "update_or_create", "aupdate_or_create"),
    *("bulk_create", "abulk_create", "bulk_update", "abulk_update", "_batched_insert"),
)


@with_its_class
def is_usual(kind: Any) -> bool:
    """Whether a class of querysets reads as Django's: its own methods, if it has any, are new names or only write."""
    return keeps(kind, QuerySet, *_WRITING)


def _read(self: Any, method: Any, args: tuple[Any, ...], named: dict[str, Any]) -> list[Any] | None:
    """The objects that `get` or `first` reads; None when it is for Django."""
    state, values = vars(self), list[Any]()
    if state["_result_cache"] is not None or state["_sticky_filter"] or not is_usual(type(self)):
        return None
    try:
        query, db = self.query, self.db
        where = query.where
        if query.is_sliced or where.connector != AND or where.negated:
            return None
        compiler = query.get_compiler(using=db)
        # as when it runs: a compiler can write otherwise what is only for its driver
        with getattr(compiler, "compiling", nullcontext)():
            reader = _Reader(compiler)
            asked = _asked([*args, *sorted(named.items())], values)  # the order of `Q`
            key = method, _database(reader), reader.shape(query), _names(query), asked
            found = _prepared.get(key, ...)
            if found is ...:
                found = _make(_query_of(self, method, args, named), db, reader, len(where.children), values)
                _keep(key, found)
                if not found:
                    return None
            elif not found or [*map(reader.shape, map(_Condition.of, found.conditions, values))] != found.shapes:
                return None
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error
        return None
    compiler.query = found.query
    _fill(compiler, found.text)
    written = found.sql, _placed(reader, found.text)
    compiler.as_sql = lambda *_, **__: written
    clone: Any = object.__new__(type(self))
    # the database is chosen once: a router may give another one each time
    vars(clone).update(state, _db=db, _query=_Ready(found.query, compiler))
    clone._fetch_all()
    objects: list[Any] = clone._result_cache
    return objects


def _query_of(self: Any, method: Any, args: tuple[Any, ...], named: dict[str, Any]) -> Any:
    """The query that Django makes for a method and what it is given, which finds nothing instead of reading it."""
    clone, seen = self._chain(), list[Any]()

    def read(queryset: Any, *_: Any, **__: Any) -> list[Any]:
        seen.append(queryset.query)
        return []

    clone._iterable_class = read
    with suppress(self.model.DoesNotExist):
        method(clone, *args, **named)
    return seen[0]


def _make(query: Any, db: str, reader: _Reader, before: int, values: list[Any]) -> _Made | None:
    leaves = _leaves(WhereNode(query.where.children[before:], AND))
    if type(query) is not _query or not _are_apart(_leaves(query.where)):
        return None
    try:
        conditions = _conditions(leaves, values)
    except _Other:
        return None
    shapes = [*map(reader.shape, leaves)]
    compiler = query.get_compiler(using=db)
    sql, _, places = _tracked(compiler, reader)
    text = _text(compiler, sql, places, reader, set())
    query.where = WhereNode()
    return text and _Made(query, text, sql, conditions, shapes)


@wraps(_django_get)
def _get(self: Any, *args: Any, **values: Any) -> Any:
    """
    In place of `QuerySet.get`, which copies the query twice, adds the conditions and a limit, then writes the text.

    Ours has the text at once from the query, the names and the kinds of values. The errors are those of Django.
    """
    found = _read(self, _django_get, args, values) if args or values else None
    if found is None:
        return _django_get(self, *args, **values)
    if len(found) == 1:
        return found[0]
    name = self.model._meta.object_name
    if not found:
        raise self.model.DoesNotExist(f"{name} matching query does not exist.")
    many = len(found) if len(found) < MAX_GET_RESULTS else f"more than {MAX_GET_RESULTS - 1}"
    raise self.model.MultipleObjectsReturned(f"get() returned more than one {name} -- it returned {many}!")


@wraps(_django_first)
def _first(self: Any) -> Any:
    """In place of `QuerySet.first`, which copies the query three times, to order it and to limit it. As for `get`."""
    found = _read(self, _django_first, (), {})
    return _django_first(self) if found is None else next(iter(found), None)


# `INSERT`: the values are those of the objects, in the order of the fields


#: What prepares the value of a field to be saved.
_PREPARING = ("get_db_prep_save", "get_db_prep_value", "get_prep_value", "to_python")


def _function(method: Any) -> Any:
    return getattr(method, "__func__", method)


def _preparing_of(field: Any) -> tuple[Any, ...]:
    return tuple([_function(getattr(field, name)) for name in _PREPARING])


#: By what prepares them, the values that Django gives to the database as they are, or through a method of `ops`.
_AS_THEY_ARE: dict[tuple[Any, ...], tuple[type, str]] = {
    _preparing_of(kind): (value, adapt)
    for kind, value, adapt in (
        (models.CharField, str, ""),
        (models.TextField, str, ""),
        (models.BooleanField, bool, ""),
        (models.FloatField, float, ""),
        (models.UUIDField, uuid.UUID, ""),
        (models.IntegerField, int, "adapt_integerfield_value"),
        (models.AutoField, int, "validate_autopk_value"),
        (models.DateField, datetime.date, "adapt_datefield_value"),
        (models.TimeField, datetime.time, "adapt_timefield_value"),
    )
}


class _Saved(NamedTuple):
    """How the values of a field are read and prepared, a column at a time."""

    #: None when the field does something on saving, as `auto_now` does
    read: Callable[[Any], Any] | None
    #: the exact types of the values that need no call to the field
    kinds: frozenset[type]
    adapt: str
    options: tuple[Any, ...]


def _saved(field: Any, connection: Any) -> _Saved:
    read = attrgetter(field.attname) if _function(field.pre_save) is models.Field.pre_save else None
    target, foreign = field, models.ForeignKey.get_db_prep_save
    while _function(target.get_db_prep_save) is foreign:
        target = target.target_field
    kind, adapt = _AS_THEY_ARE.get(_preparing_of(target), (None, ""))
    if (
        kind is None
        or (kind is str and target is not field)  # an empty key can be NULL
        or (kind is uuid.UUID and not connection.features.has_native_uuid_field)
    ):
        return _Saved(read, frozenset(), "", ())
    options = (target.get_internal_type(),) if adapt == "adapt_integerfield_value" else ()
    return _Saved(read, frozenset((kind, NoneType)), adapt, options)


class _Insert(NamedTuple):
    sql: str
    columns: list[_Saved]
    kept: list[Any]


def _insert_shape(compiler: Any, kept: list[Any]) -> Any:
    connection, query, kind = compiler.connection, compiler.query, type(compiler)
    exact: Any = InsertQuery
    if (
        type(query) is not exact
        or not query.objs
        or not query.fields
        or query.on_conflict is not None
        or connection.vendor == "oracle"  # it changes the values with `modify_insert_params`
        or kind.pre_save_val is not _inserter.pre_save_val
        or kind.prepare_value is not _inserter.prepare_value
    ):
        return None
    # several rows have a list for each column, whatever their number: see `UNNEST` in Django
    are_many = len(query.objs) > 1
    if are_many and not (connection.vendor == "postgresql" and compiler.returning_fields):
        return None
    kept += [connection.settings_dict, query.model, *query.fields, *(compiler.returning_fields or ())]
    names = kind, connection.alias, query.get_meta().db_table
    return "insert", *names, are_many, len(query.fields), tuple(map(id, kept))


def _insert(self: Any) -> Any:
    """
    In place of `SQLInsertCompiler.as_sql`, which `save`, `create` and `bulk_create` call.

    Django writes the text of an `INSERT` each time and calls several methods of the field for each value. Ours keeps the
    text by model and fields. The methods of a field are only skipped when they are those of Django and are known to
    give back a value of that type: a field with code of its own is asked for each value.
    """
    kept: list[Any] = []
    key = _insert_shape(self, kept)
    found = _prepared.get(key, ...) if key else None
    if found is None:
        return _django_insert(self)
    fields, objects = self.query.fields, self.query.objs
    columns = [_saved(field, self.connection) for field in fields] if found is ... else found.columns
    # once only: this saves the files, and takes the time of `auto_now`. A column at a time, as Django
    given = [
        [*map(column.read, objects)] if column.read else [self.pre_save_val(field, one) for one in objects]
        for field, column in zip(fields, columns, strict=True)
    ]
    are_known = [{*map(type, values)} <= column.kinds for values, column in zip(given, columns, strict=True)]
    is_plain = not any(
        hasattr(value, "resolve_expression")
        for values, is_known in zip(given, are_known, strict=True)
        if not is_known
        for value in values
    )
    if is_plain and found is not ...:
        params = _insert_params(self, columns, given, are_known)
        if params is not None:
            self.returning_params = ()
            return [(found.sql, params)]
    known = {id(field): iter(values) for field, values in zip(fields, given, strict=True)}
    prepared: dict[int, list[Any]] = {id(field): [] for field in fields}

    def prepare(field: Any, value: Any) -> Any:
        made = _inserter.prepare_value(self, field, value)
        prepared[id(field)].append(made)
        return made

    self.pre_save_val = lambda field, _: next(known[id(field)])
    self.prepare_value = prepare
    try:
        statements = _django_insert(self)
    finally:
        del self.pre_save_val, self.prepare_value
    if is_plain and found is ...:
        # a field may write more than `%s`: its text can depend on the value
        own = any(hasattr(field, name) for field in fields for name in ("get_placeholder", "get_placeholder_sql"))
        new = None
        if not own and not self.returning_params and len(statements) == 1:
            ((sql, written),) = statements
            if _are_those(written, [*prepared.values()], len(objects) > 1):
                new = _Insert(sql, columns, kept)
        _keep(key, new)
    return statements


def _insert_params(
    compiler: Any, columns: list[_Saved], given: list[list[Any]], are_known: list[bool]
) -> tuple[Any, ...] | None:
    """The parameters, or None when a field makes an expression of a value."""
    connection, params = compiler.connection, list[Any]()
    for field, column, values, is_known in zip(compiler.query.fields, columns, given, are_known, strict=True):
        if not is_known:
            save = field.get_db_prep_save
            values = [save(value, connection=connection) for value in values]
            if any(hasattr(value, "as_sql") for value in values):
                return None
        elif column.adapt:
            adapt = getattr(connection.ops, column.adapt)
            values = [adapt(value, *column.options) for value in values]
        params.append(values)
    return tuple(params if len(compiler.query.objs) > 1 else [value for (value,) in params])


def _are_those(written: Any, prepared: list[list[Any]], are_many: bool) -> bool:
    """Whether the parameters are the prepared values themselves: some, as those of JSON, are never equal."""
    params = written if are_many else [[value] for value in written]
    return len(params) == len(prepared) and all(
        type(values) is list and len(values) == len(column) and all(map(is_, values, column))
        for values, column in zip(params, prepared, strict=True)
    )


def _forgetting(change: Any) -> Any:
    """What a name means can change with this."""

    @wraps(change)
    def changed(*args: Any, **options: Any) -> Any:
        try:
            return change(*args, **options)
        finally:
            _prepared.clear()

    return changed


def apply() -> None:
    _compiler.as_sql = _write
    _inserter.as_sql = _insert
    _query.add_q = _add_q
    _queryset.get = _get
    _queryset.first = _first
    options: Any = Options
    options._expire_cache = _forgetting(options._expire_cache)
    registry: Any = RegisterLookupMixin
    registry._clear_cached_class_lookups = classmethod(
        _forgetting(vars(registry)["_clear_cached_class_lookups"].__func__)
    )
