"""
A query is prepared once by its shape.

The shape is all that the text of a query depends on: tables, joins, columns, comparisons, the kinds of the values.
Django works out what `filter(id=5)` means and writes the text again each time, while only the values change. Here
each step is kept by the shape of what it is given: a filter, a whole query, `get`, `first`, an `INSERT`. The values
are then put in their places by the classes of Django, which check and convert them.

A part tells what goes in the shape with `_shaped`. A query with any other part is Django's.
"""

import datetime
import decimal
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import nullcontext, suppress
from functools import wraps
from operator import attrgetter, is_
from threading import Lock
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

_compiler: Any = SQLCompiler
_inserter: Any = SQLInsertCompiler
_query: Any = Query
_queryset: Any = QuerySet
_django_text: Any = _compiler.as_sql
_django_insert: Any = _inserter.as_sql
_django_filter: Any = _query.add_q
_django_get: Any = _queryset.get
_django_first: Any = _queryset.first

#: The oldest one leaves.
MOST = 2000

#: By shape, what was prepared, or None for what is left to Django.
_prepared: dict[Any, Any] = {}
_preparing = Lock()


def _keep(key: Any, new: Any) -> None:
    with _preparing:
        if len(_prepared) >= MOST:
            del _prepared[next(iter(_prepared))]
        _prepared[key] = new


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
        self.booleans: list[int] = []
        #: the shape has their `id`, which nothing else must get
        self.kept: list[Any] = []

    def shape(self, part: Any) -> Any:
        if not (shape := _SHAPES.get(type(part))):
            raise _Other
        return shape(self, part)

    def id(self, value: Any) -> int:
        self.kept.append(value)
        return id(value)

    def all_params(self, has_booleans: bool) -> tuple[Any, ...]:
        if has_booleans or not self.booleans:
            return tuple(self.params)
        return tuple([value for place, value in enumerate(self.params) if place not in self.booleans])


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
    if type(node.rhs) is bool:
        reader.booleans.append(len(reader.params))
        sql = sql, node.rhs
    elif type(sql) is not str:
        sql = tuple(sql)
    reader.params.extend(params)
    return type(node), _column(reader, node.lhs), sql


@_shaped(lookups.IsNull, related_lookups.RelatedIsNull)
def _is_null(reader: _Reader, node: Any) -> Any:
    if node.bilateral_transforms or type(node.lhs) is not Col:
        raise _Other
    return type(node), _column(reader, node.lhs), node.rhs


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
        reader.id(query.model),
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


def _asked(asked: Any, values: list[Any]) -> Any:
    """The shape, once the values are in the list."""
    names = []
    for child in asked.children:
        if type(child) is tuple:
            name, value = child
            names.append((name, _value(value)))
            values.append(value)
        elif type(child) is Q:
            names.append(_asked(child, values))
        else:
            raise _Other
    return asked.connector, asked.negated, tuple(names)


def _again(node: Any, values: Iterator[Any]) -> Any:
    """The same conditions with other values, which Django's classes check and convert."""
    if type(node) is not WhereNode:
        return _with(node, next(values))
    return WhereNode([_again(child, values) for child in node.children], node.connector, node.negated)


def _with(leaf: Any, value: Any) -> Any:
    # Django reads the items of a list, for what it is not here: it gets a copy
    return type(leaf)(leaf.lhs, value.copy() if type(value) is list else value)


def _leaves(node: Any) -> list[Any]:
    return [leaf for child in node.children for leaf in (_leaves(child) if type(child) is WhereNode else [child])]


def _is_same(one: Any, other: Any) -> bool:
    return vars(one).keys() == vars(other).keys() and type(one.rhs) is type(other.rhs) and bool(one.rhs == other.rhs)


def _are_places(leaves: list[Any], values: list[Any]) -> bool:
    """Whether each condition is what its value makes, in their order."""
    return (
        len(leaves) == len(values)
        and all(type(leaf) in _SHAPES and type(leaf.lhs) is Col for leaf in leaves)
        and all(map(_is_same, leaves, map(_with, leaves, values)))
    )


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
    #: what is added to the conditions of the query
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
    return reader.id(query.model), query.model._meta.db_table, tables, _asked(asked, values)


def _add_q(self: Any, q_object: Any, reuse_all: bool = False) -> Any:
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
    if not (_are_places(leaves, values) and _are_apart(leaves)):
        return None
    return _Filter(
        {**query.alias_map},
        {**query.alias_refcount},
        {name: [*aliases] for name, aliases in query.table_map.items()},
        {*query.used_aliases},
        {name: after[name] for name in ("base_table", "_lookup_joins") if name in after},
        clause.clone(),
        kept,
    )


# The text of a query

#: What a compiler knows once it has written its query.
_MADE = ("select", "klass_info", "annotation_col_map", "col_count", "has_extra_select", "_meta_ordering")


class _Text(NamedTuple):
    #: without `LIMIT 20 OFFSET 40`, which is not a value for a database: it chooses how to read with it
    sql: str
    made: dict[str, Any]
    #: `WHERE active` has no parameter for the `True` of `active=True`
    has_booleans: bool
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


def _write(self: Any, with_limits: bool = True, with_col_aliases: bool = False) -> Any:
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
        return found.sql + _limits(self), reader.all_params(found.has_booleans)
    before = {*self.query.alias_map}
    sql, params = _django_text(self)
    _keep(key, _text(self, sql, params, reader, before))
    return sql, params


def _text(compiler: Any, sql: str, params: Any, reader: _Reader, before: set[str]) -> _Text | None:
    """What to keep of a text that Django has just written."""
    query, limits = compiler.query, _limits(compiler)
    if not sql.endswith(limits):
        return None
    for has_booleans in (True, False):
        if _same(params, reader.all_params(has_booleans)):
            return _Text(
                sql.removesuffix(limits),
                {name: getattr(compiler, name) for name in _MADE},
                has_booleans,
                {alias: table for alias, table in query.alias_map.items() if alias not in before},
                "base_table" in vars(query),
                reader.kept,
            )
    return None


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
    query: Any
    text: _Text
    sql: str
    #: the conditions that are added, and their shapes
    leaves: list[Any]
    shapes: list[Any]


class _Ready:
    """A query for the classes of Django that make objects: its compiler has its text and its values."""

    def __init__(self, query: Any, compiler: Any) -> None:
        self.query, self.compiler = query, compiler

    def get_compiler(self, using: Any = None, connection: Any = None, elide_empty: bool = True) -> Any:
        return self.compiler

    def __getattr__(self, name: str) -> Any:
        return getattr(self.query, name)


#: What a class of querysets has of its own may do anything.
_USUAL = (
    *("filter", "_filter_or_exclude", "_filter_or_exclude_inplace", "order_by", "ordered", "query", "db"),
    *("_fetch_all", "_clone", "_chain", "__getitem__", "__iter__", "__len__"),
)
_usual: dict[type, bool] = {}


def _is_usual(kind: Any) -> bool:
    if (found := _usual.get(kind)) is None:
        found = _usual[kind] = all(getattr(kind, name) is getattr(QuerySet, name) for name in _USUAL)
    return found


def _read(self: Any, method: Any, asked: Any) -> list[Any] | None:
    """The objects that `get` or `first` reads; None when it is for Django."""
    state, values = vars(self), list[Any]()
    if state["_result_cache"] is not None or state["_sticky_filter"] or not _is_usual(type(self)):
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
            key = method, _database(reader), reader.shape(query), _names(query), _asked(asked, values)
            found = _prepared.get(key, ...)
            if found is ...:
                found = _make(_query_of(self, method, asked), db, reader, len(where.children), values)
                _keep(key, found)
                if not found:
                    return None
            elif not found or [*map(reader.shape, map(_with, found.leaves, values))] != found.shapes:
                return None
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error
        return None
    compiler.query = found.query
    _fill(compiler, found.text)
    written = found.sql, reader.all_params(found.text.has_booleans)
    compiler.as_sql = lambda *_, **__: written
    clone: Any = object.__new__(type(self))
    vars(clone).update(state, _query=_Ready(found.query, compiler))
    clone._fetch_all()
    objects: list[Any] = clone._result_cache
    return objects


def _query_of(self: Any, method: Any, asked: Any) -> Any:
    """The query that Django makes for a method, which finds nothing instead of reading it."""
    clone, seen = self._chain(), list[Any]()

    def read(queryset: Any, *_: Any, **__: Any) -> list[Any]:
        seen.append(queryset.query)
        return []

    clone._iterable_class = read
    with suppress(self.model.DoesNotExist):
        method(clone, *([asked] if asked else []))
    return seen[0]


def _make(query: Any, db: str, reader: _Reader, before: int, values: list[Any]) -> _Made | None:
    leaves = _leaves(WhereNode(query.where.children[before:], AND))
    if type(query) is not _query or not (_are_places(leaves, values) and _are_apart(_leaves(query.where))):
        return None
    shapes = [*map(reader.shape, leaves)]
    compiler = query.get_compiler(using=db)
    sql, params = _django_text(compiler)
    text = _text(compiler, sql, params, reader, set())
    return text and _Made(query, text, sql, leaves, shapes)


@wraps(_django_get)
def _get(self: Any, *args: Any, **values: Any) -> Any:
    found = _read(self, _django_get, Q(*args, **values)) if args or values else None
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
    found = _read(self, _django_first, Q())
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
            with _preparing:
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
