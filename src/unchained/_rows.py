"""
Lists answered from the rows of a query, without an object of Django for each.

A view that returns a query never sees its objects: when its schema only wants columns, they are
all that is asked of the database. Anything else is left to Django: see `can_read`.
"""

from functools import cache
from typing import Any, NamedTuple, get_args, get_origin

from django.db.models import QuerySet
from django.db.models.query import ModelIterable
from django.db.models.signals import post_init, pre_init
from ninja import Schema

from ._patches import ARE_ON
from ._patches.django.models import columns, is_column
from ._patches.ninja.schemas import is_plain
from ._structs import Struct, is_struct


class Rows(list[dict[str, Any]]):
    """What would have been objects of `model`."""

    model: Any


@cache
def _is_usual(kind: Any) -> bool:
    """Whether a class of querysets reads its rows as Django does."""
    names = ("_fetch_all", "__iter__", "iterator", "_clone", "_chain")
    return all(getattr(kind, name) is getattr(QuerySet, name) for name in names)


class _Wanted(NamedTuple):
    #: the name of each column in the dictionaries
    names: dict[str, str]
    #: for the query: None for all of them
    loading: tuple[frozenset[str], bool] | None


@cache
def _wanted(kind: Any, model: Any) -> _Wanted | None:
    """The columns that `kind` reads."""
    stored = columns(model)
    if stored is None:
        return None
    if is_struct(kind):
        import msgspec

        names = {field.name: field.encode_name for field in msgspec.structs.fields(kind)}
        if kind.__struct_config__.forbid_unknown_fields or not all(is_column(model, name) for name in names):
            return None
    elif is_plain(kind, model):
        read = [str(field.validation_alias or name) for name, field in kind.model_fields.items()]
        names = dict(zip(read, read, strict=True))
    else:
        return None
    key = model._meta.pk.attname
    if key not in names:  # Django always asks for it
        if key in names.values():
            return None
        names[key] = key
    fields = [field.name for field in model._meta.concrete_fields if field.attname in names]
    return _Wanted(names, None if len(fields) == len(stored) else (frozenset(fields), False))


def listed(response: Any) -> Any:
    """The schema or the struct of a view that answers with a list of it, and nothing else."""
    if isinstance(response, dict):
        if len(response) != 1:
            return None
        [response] = response.values()
    if get_origin(response) is not list:
        return None
    kind: Any = next(iter(get_args(response)))
    marks: tuple[Any, ...] = getattr(kind, "__metadata__", ())
    if len(marks) == 1 and isinstance(marks[0], Struct):
        return kind.__origin__
    return kind if isinstance(kind, type) and issubclass(kind, Schema) and kind.model_fields else None


def can_read(result: Any, kind: Any) -> bool:
    """Whether `read` gives what the objects of this query would."""
    if not ARE_ON or kind is None or not isinstance(result, QuerySet) or not _is_usual(type(result)):
        return False
    asked, state = result.query, vars(result)
    if (
        state["_result_cache"] is not None
        or state["_iterable_class"] is not ModelIterable
        or state["_prefetch_related_lookups"]
        or not asked.default_cols
        or asked.distinct
        or asked.combinator
        or asked.annotations
        or asked.extra
        or asked.select_for_update
        or asked.deferred_loading != (frozenset(), True)
    ):
        return False
    model: Any = result.model
    if any(signal.receivers and signal.has_listeners(model) for signal in (pre_init, post_init)):
        return False
    return _wanted(kind, model) is not None


def read(result: Any, kind: Any) -> Rows:
    """As `ModelIterable`, up to the objects."""
    model: Any = result.model
    wanted = _wanted(kind, model)
    assert wanted
    query = result.query.clone()
    query.select_related = False
    if wanted.loading:
        query.deferred_loading = wanted.loading
    compiler = query.get_compiler(using=result.db)
    found = compiler.execute_sql()
    names = [wanted.names[column.target.attname] for column, *_ in compiler.select]
    rows = Rows([dict(zip(names, row, strict=True)) for row in compiler.results_iter(found)])
    rows.model = model
    return rows
