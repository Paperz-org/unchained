"""
What Django makes of `filter(id=5)`, worked out once.

For each request it looks for the field, its joins and its comparison again, while only the values change.
Kept: names with plain values, on a query that has no condition yet. The rest is Django's.
"""

import datetime
import decimal
import uuid
from threading import Lock
from typing import Any, NamedTuple

from django.db.models import Model, Q
from django.db.models.expressions import Col
from django.db.models.options import Options
from django.db.models.query_utils import RegisterLookupMixin
from django.db.models.sql.query import Query
from django.db.models.sql.where import AND, WhereNode

from ._compiling import _COMPARED

#: The filters that are kept, the oldest one leaves.
MOST = 1000

_query: Any = Query
_django = _query.add_q

_PLAIN = {str, int, float, decimal.Decimal, uuid.UUID, datetime.datetime, datetime.date, datetime.time, bytes}
_SEVERAL = {list, tuple, set, frozenset}
#: What a filter changes in a query that has none.
_CHANGED = {"alias_map", "alias_refcount", "table_map", "used_aliases", "where", "base_table", "_lookup_joins"}


class _Described(NamedTuple):
    aliases: dict[str, Any]
    refcounts: dict[str, int]
    tables: dict[str, list[str]]
    used: set[str]
    others: dict[str, Any]
    where: Any


_described: dict[Any, _Described | None] = {}
_describing = Lock()


class _Other(Exception):
    """Not a filter that is known here."""


def _shape(value: Any) -> Any:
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


def _key(query: Any, asked: Any) -> Any:
    where, model = query.where, query.model
    if (
        type(query) is not _query
        or model is None
        or type(asked) is not Q
        or asked.negated
        or asked.connector != AND
        or query.alias_map
        or query.table_map
        or query.used_aliases
        or query.annotations
        or query._filtered_relations
        or type(where) is not WhereNode
        or where.children
        or where.negated
        or where.connector != AND
    ):
        raise _Other
    names = []
    for child in asked.children:
        if type(child) is not tuple:
            raise _Other
        name, value = child
        names.append((name, _shape(value)))
    return model, model._meta.db_table, query.alias_prefix, query.alias_cols, tuple(names)


def _again(node: Any, values: Any) -> Any:
    """The same conditions with other values, which Django's classes check and convert."""
    if type(node) is not WhereNode:
        value = next(values)
        # Django reads the items of a list, for what it is not here: it gets a copy
        return type(node)(node.lhs, type(value)(value) if type(value) is list else value)
    return WhereNode([_again(child, values) for child in node.children], node.connector, node.negated)


def _leaves(node: Any) -> list[Any]:
    return [leaf for child in node.children for leaf in (_leaves(child) if type(child) is WhereNode else [child])]


def _is_same(one: Any, other: Any) -> bool:
    return vars(one).keys() == vars(other).keys() and type(one.rhs) is type(other.rhs) and bool(one.rhs == other.rhs)


def _learn(query: Any, before: dict[str, Any], values: list[Any]) -> _Described | None:
    after = vars(query)
    if any(after[name] is not before.get(name) for name in after.keys() - _CHANGED):
        return None
    leaves = _leaves(query.where)
    known = all(type(leaf) in _COMPARED and type(leaf.lhs) is Col for leaf in leaves)
    # Django drops a condition that is there twice: that depends on the values
    if not known or len(leaves) != len(values) or len({(type(one), one.lhs) for one in leaves}) != len(leaves):
        return None
    if not all(map(_is_same, leaves, _leaves(_again(query.where, iter(values))))):
        return None
    return _Described(
        {**query.alias_map},
        {**query.alias_refcount},
        {name: [*aliases] for name, aliases in query.table_map.items()},
        {*query.used_aliases},
        {name: after[name] for name in ("base_table", "_lookup_joins") if name in after},
        query.where.clone(),
    )


def _add_q(self: Any, q_object: Any, reuse_all: bool = False) -> None:
    try:
        key = reuse_all, _key(self, q_object)
        described = _described.get(key, ...)
    except Exception:  # noqa: BLE001 - Django meets it again if it is an error
        return _django(self, q_object, reuse_all)  # type: ignore[no-any-return]
    if described is None:
        return _django(self, q_object, reuse_all)  # type: ignore[no-any-return]
    values = [value for _, value in q_object.children]
    if described is ...:
        before = {**vars(self)}
        _django(self, q_object, reuse_all)
        new = _learn(self, before, values)
        with _describing:
            if len(_described) >= MOST:
                del _described[next(iter(_described))]
            _described[key] = new
        return None
    self.where = _again(described.where, iter(values))
    self.alias_map = {**described.aliases}
    self.alias_refcount = {**described.refcounts}
    self.table_map = {name: [*aliases] for name, aliases in described.tables.items()}
    self.used_aliases = {*described.used}
    vars(self).update(described.others)
    return None


def _forgetting(change: Any) -> Any:
    """What a name means can change with this."""

    def changed(*args: Any, **options: Any) -> Any:
        try:
            return change(*args, **options)
        finally:
            with _describing:
                _described.clear()

    return changed


def describe_once() -> None:
    _query.add_q = _add_q
    options: Any = Options
    options._expire_cache = _forgetting(options._expire_cache)
    lookups: Any = RegisterLookupMixin
    lookups._clear_cached_class_lookups = classmethod(
        _forgetting(vars(lookups)["_clear_cached_class_lookups"].__func__)
    )
