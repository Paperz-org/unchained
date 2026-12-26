"""
The text of a query is written once.

Django writes it again each time, while only its values change. It is kept for the queries whose every
part is known here: tables, joins, columns, and the usual conditions on columns. Django still makes the
parameters, and writes any other query itself.
"""

from collections.abc import Iterable
from threading import Lock
from typing import Any, NamedTuple

from django.db.models import lookups
from django.db.models.expressions import Col
from django.db.models.fields import related_lookups
from django.db.models.sql.compiler import SQLCompiler, SQLInsertCompiler
from django.db.models.sql.datastructures import BaseTable, Join
from django.db.models.sql.query import Query
from django.db.models.sql.subqueries import InsertQuery
from django.db.models.sql.where import WhereNode

_compiler: Any = SQLCompiler
_django: Any = _compiler.as_sql
MOST = 1000

#: What the key says, or what has no effect on the text.
_KNOWN = {
    *("model", "alias_map", "alias_refcount", "where", "select", "default_cols", "values_select", "selected"),
    *("low_mark", "high_mark", "order_by", "default_ordering", "standard_ordering", "extra_order_by"),
    *("distinct", "distinct_fields", "select_related", "max_depth", "deferred_loading", "extra", "extra_tables"),
    *("extra_select_mask", "alias_cols", "alias_prefix", "subq_aliases"),
    *("table_map", "used_aliases", "filter_is_sticky", "_extra_select_cache", "_annotation_select_cache"),
    *("base_table", "_lookup_joins"),
}
_COMPARED = {
    *(lookups.Exact, lookups.IExact, lookups.In, lookups.IsNull, lookups.Range),
    *(lookups.GreaterThan, lookups.GreaterThanOrEqual, lookups.LessThan, lookups.LessThanOrEqual),
    *(lookups.Contains, lookups.IContains, lookups.StartsWith, lookups.IStartsWith),
    *(lookups.EndsWith, lookups.IEndsWith),
    *(related_lookups.RelatedExact, related_lookups.RelatedIn, related_lookups.RelatedIsNull),
    *(related_lookups.RelatedGreaterThan, related_lookups.RelatedGreaterThanOrEqual),
    *(related_lookups.RelatedLessThan, related_lookups.RelatedLessThanOrEqual),
    *(
        kind
        for name, kind in vars(lookups).items()
        if name.startswith("Integer") and isinstance(kind, type) and issubclass(kind, lookups.Lookup)
    ),
}
_NULL = {lookups.IsNull, related_lookups.RelatedIsNull}
#: What a compiler knows once it has written its query.
_MADE = ("select", "klass_info", "annotation_col_map", "col_count", "has_extra_select", "_meta_ordering")


class _Other(Exception):
    """Not a query that is known here."""


class _Written(NamedTuple):
    sql: str
    made: dict[str, Any]
    #: `WHERE active` has no parameter for the `True` of `active=True`
    has_booleans: bool
    #: the tables that Django adds to the query while it writes: those of the order, of `select_related`...
    tables: dict[str, Any]
    has_base: bool
    #: the key has their `id`, which nothing else must get
    kept: list[Any]


_written: dict[Any, _Written | None] = {}
_writing = Lock()


class _Reader:
    """The key of a query, and its parameters."""

    def __init__(self, compiler: Any) -> None:
        self.compiler = compiler
        self.params: list[Any] = []
        self.booleans: list[int] = []
        self.kept: list[Any] = []

    def read(self) -> Any:
        query, connection = self.compiler.query, self.compiler.connection
        values = vars(query)
        if any(values[name] for name in values.keys() - _KNOWN):
            raise _Other
        extra = query.extra
        ordering = query.order_by or query.extra_order_by
        if not ordering and query.default_ordering:
            ordering = query.get_meta().ordering
        refcounts = query.alias_refcount
        selected = getattr(query, "selected", None)
        return (
            type(self.compiler),
            connection.alias,
            self.id(connection.settings_dict),
            self.compiler.elide_empty,
            self.id(query.model),
            (query.low_mark, query.high_mark, query.distinct, query.distinct_fields, query.max_depth),
            (query.default_cols, query.default_ordering, query.standard_ordering, query.alias_cols, query.alias_prefix),
            tuple([(self.table(alias, table), refcounts[alias] > 0) for alias, table in query.alias_map.items()]),
            self.where(query.where),
            tuple(map(self.column, query.select)),
            query.values_select,
            selected and tuple(selected.items()),
            (frozenset(query.deferred_loading[0]), query.deferred_loading[1]),
            _frozen(query.select_related),
            # Django notes whether the order is that of the model
            bool(query.order_by or query.extra_order_by),
            _texts(ordering),
            _texts(query.extra_order_by),
            query.extra_tables,
            None if query.extra_select_mask is None else frozenset(query.extra_select_mask),
            tuple([(name, self.extra(*value)) for name, value in extra.items()]) if extra else None,
        )

    def id(self, value: Any) -> int:
        self.kept.append(value)
        return id(value)

    def extra(self, sql: Any, params: Any) -> Any:
        if params:
            raise _Other
        return sql

    def table(self, alias: str, table: Any) -> Any:
        if type(table) is BaseTable:
            return alias, table.table_name, table.table_alias
        if type(table) is not Join or table.filtered_relation:
            raise _Other
        return (
            *(alias, table.table_name, table.table_alias, table.parent_alias, table.join_type, table.nullable),
            self.id(table.join_field),
        )

    def column(self, column: Any) -> Any:
        if type(column) is not Col:
            raise _Other
        return column.alias, self.id(column.target), self.id(column.output_field)

    def where(self, node: Any) -> Any:
        return node.connector, node.negated, tuple(map(self.condition, node.children))

    def condition(self, node: Any) -> Any:
        kind = type(node)
        if kind is WhereNode:
            return self.where(node)
        if kind not in _COMPARED or node.bilateral_transforms or hasattr(node.rhs, "as_sql"):
            raise _Other
        left = self.column(node.lhs)
        if kind in _NULL:
            return kind, left, node.rhs
        sql, params = node.process_rhs(self.compiler, self.compiler.connection)
        if type(node.rhs) is bool:
            self.booleans.append(len(self.params))
            sql = sql, node.rhs
        elif type(sql) is not str:
            sql = tuple(sql)
        self.params.extend(params)
        return kind, left, sql

    def all_params(self, has_booleans: bool) -> tuple[Any, ...]:
        if has_booleans or not self.booleans:
            return tuple(self.params)
        return tuple([value for place, value in enumerate(self.params) if place not in self.booleans])


def _frozen(related: Any) -> Any:
    if isinstance(related, dict):
        return tuple([(name, _frozen(inside)) for name, inside in related.items()])
    return related


def _texts(names: Iterable[Any]) -> tuple[str, ...]:
    if any(type(name) is not str for name in names):
        raise _Other
    return tuple(names)


def _add_tables(query: Any, written: _Written) -> None:
    for alias, table in written.tables.items():
        query.alias_map[alias] = table
        query.alias_refcount[alias] = 0
        query.table_map.setdefault(table.table_name, []).append(alias)
    if written.has_base:
        query.base_table  # noqa: B018 - it is kept once read


def _write(self: Any, with_limits: bool = True, with_col_aliases: bool = False) -> Any:
    if not with_limits or with_col_aliases or type(self.query) is not Query:
        return _django(self, with_limits, with_col_aliases)
    reader = _Reader(self)
    try:
        key = reader.read()
        written = _written.get(key, ...)
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error: an empty list, a wrong type...
        return _django(self)
    if written is None:
        return _django(self)
    if written is not ...:
        vars(self).update(written.made)
        self.where, self.having, self.qualify = self.query.where, None, None
        _add_tables(self.query, written)
        return written.sql, reader.all_params(written.has_booleans)
    before = {*self.query.alias_map}
    sql, params = _django(self)
    tables = {alias: table for alias, table in self.query.alias_map.items() if alias not in before}
    new = None
    for has_booleans in (True, False):
        if _same(params, reader.all_params(has_booleans)):
            new = _Written(
                sql,
                {name: getattr(self, name) for name in _MADE},
                has_booleans,
                tables,
                "base_table" in vars(self.query),
                reader.kept,
            )
            break
    with _writing:
        if len(_written) >= MOST:
            del _written[next(iter(_written))]
        _written[key] = new
    return sql, params


def _same(one: Any, other: Any) -> bool:
    return len(one) == len(other) and all(
        type(a) is type(b) and (a is b or a == b) for a, b in zip(one, other, strict=True)
    )


# `INSERT`: the values are those of the object, in the order of the fields

_inserter: Any = SQLInsertCompiler
_django_insert: Any = _inserter.as_sql

_inserted: dict[Any, tuple[str, Any] | None] = {}


def _insert_key(compiler: Any) -> Any:
    connection, query = compiler.connection, compiler.query
    exact: Any = InsertQuery
    if (
        type(query) is not exact
        or len(query.objs) != 1
        or not query.fields
        or query.on_conflict is not None
        or connection.vendor == "oracle"  # it changes the values with `modify_insert_params`
    ):
        return None, []
    kept = [connection.settings_dict, query.model, *query.fields, *(compiler.returning_fields or ())]
    key = type(compiler), connection.alias, query.get_meta().db_table, len(query.fields), tuple(map(id, kept))
    return key, kept


def _insert(self: Any) -> Any:
    key, kept = _insert_key(self)
    written = _inserted.get(key, ...) if key else None
    if written is None:
        return _django_insert(self)
    query = self.query
    fields, (obj,) = query.fields, query.objs
    # once only: this saves the files, and takes the time of `auto_now`
    given = [self.pre_save_val(field, obj) for field in fields]
    plain = not any(hasattr(value, "resolve_expression") for value in given)
    if plain and written is not ...:
        values = [self.prepare_value(field, value) for field, value in zip(fields, given, strict=True)]
        if not any(hasattr(value, "as_sql") for value in values):
            sql, _ = written
            self.returning_params = ()
            return [(sql, tuple(values))]
    found = dict(zip(map(id, fields), given, strict=True))
    self.pre_save_val = lambda field, obj: found[id(field)]
    try:
        statements = _django_insert(self)
    finally:
        del self.pre_save_val
    if plain and written is ...:
        ((sql, params),) = statements
        values = [self.prepare_value(field, value) for field, value in zip(fields, given, strict=True)]
        # a field may write more than `%s`: its text can depend on the value
        usual = not any(hasattr(field, name) for field in fields for name in ("get_placeholder", "get_placeholder_sql"))
        known = usual and not self.returning_params and _same(params, values)
        with _writing:
            if len(_inserted) >= MOST:
                del _inserted[next(iter(_inserted))]
            _inserted[key] = (sql, kept) if known else None
    return statements


def write_once() -> None:
    _compiler.as_sql = _write
    _inserter.as_sql = _insert
