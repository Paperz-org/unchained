"""PostgreSQL, with asyncpg when it is installed, or the async side of psycopg 3."""

from functools import cache, wraps
from importlib import import_module
from importlib.util import find_spec
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.postgresql import base
from django.db.backends.postgresql.psycopg_any import is_psycopg3
from django.db.models import AutoField, BigAutoField, SmallAutoField, lookups
from django.db.models.fields import AutoFieldMixin, related_lookups
from django.utils.functional import cached_property

from ..wrapper import Bridged

psycopg: Any = base  # what Django takes from the version there is, unknown to django-stubs
DRIVERS = ("asyncpg", "psycopg")
#: What Django adds to the options, and what is not for the connection.
_OF_DJANGO = {"client_encoding", "context", "cursor_factory", "prepare_threshold"}


class _Compiled:
    """What Django compiles is made for parameters whose types are told, unlike some SQL written by hand."""

    connection: Any

    def execute_sql(self, *args: Any, **options: Any) -> Any:
        above: Any = super()
        connection = self.connection
        before, connection.is_compiled = connection.is_compiled, True
        try:
            return above.execute_sql(*args, **options)
        finally:
            connection.is_compiled = before

    def compiling(self) -> "_Compiling":
        return _Compiling(self.connection)


class _Compiling:
    """What is written meanwhile is for asyncpg only, and not to be shown or run elsewhere."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def __enter__(self) -> None:
        self.before, self.connection.is_compiled = self.connection.is_compiled, True

    def __exit__(self, *_: object) -> None:
        self.connection.is_compiled = self.before


@cache
def _compiler(kind: type) -> type:
    return type(kind.__name__, (_Compiled, kind), {})


class Several(list[Any]):
    """The values of `IN`, as one parameter: the text of the query is the same for any number of them."""

    def __init__(self, values: Any, is_indexed: bool = False) -> None:
        super().__init__(values)
        self.is_indexed = is_indexed


#: those whose text is `IN` and what `process_rhs` gives: another one may do anything with it
_LISTS = {lookups.In, related_lookups.RelatedIn}
_KEYS = {SmallAutoField: "SmallIntegerField", AutoField: "IntegerField", BigAutoField: "BigIntegerField"}


def _write_once() -> None:
    """With asyncpg, the text of a query does not depend on how many values it has, or how large they are."""
    lookup: Any = lookups.In
    field: Any = AutoFieldMixin
    process, prepare = lookup.process_rhs, field.get_db_prep_value

    @wraps(process)
    def process_rhs(self: Any, compiler: Any, connection: Any) -> Any:
        is_compiled = getattr(connection, "is_compiled", False)
        # one value is an equality, for which PostgreSQL has better plans
        if not (is_compiled and type(self) in _LISTS and type(self.rhs) is list and len(self.rhs) > 1):
            return process(self, compiler, connection)
        connection.is_compiled = False  # the driver finds the type of a list, not of each value
        try:
            text, values = process(self, compiler, connection)
        finally:
            connection.is_compiled = True
        if len(values) > 1 and text == f"({', '.join(['%s'] * len(values))})":
            column = getattr(self.lhs, "target", None)
            return "%s", (Several(values, bool(column and (column.db_index or column.unique))),)
        return text, values  # with an expression, or a single value left

    @wraps(prepare)
    def get_db_prep_value(self: Any, value: Any, connection: Any, prepared: bool = False) -> Any:
        """Django tells the type of the column for all integers but these."""
        value = value if prepared else prepare(self, value, connection, prepared)
        if type(value) is int and getattr(connection, "is_compiled", False) and (kind := _KEYS.get(type(self))):
            least, most = connection.ops.integer_field_range(kind)
            if least <= value <= most:  # a larger one is in no row, and not an error
                return connection.ops.integerfield_type_map[kind](value)
        return value

    lookup.process_rhs = process_rhs
    field.get_db_prep_value = get_db_prep_value


_write_once()


class DatabaseFeatures(psycopg.DatabaseWrapper.features_class):  # type: ignore[misc]
    @cached_property
    def uses_server_side_binding(self) -> bool:
        return self.connection.uses_asyncpg or bool(super().uses_server_side_binding)


class DatabaseOperations(psycopg.DatabaseWrapper.ops_class):  # type: ignore[misc]
    def compiler(self, compiler_name: str) -> Any:
        found = super().compiler(compiler_name)
        return _compiler(found) if self.connection.uses_asyncpg else found

    def compose_sql(self, sql: str, params: Any) -> Any:
        if not self.connection.uses_asyncpg:
            return super().compose_sql(sql, params)
        self.connection.ensure_connection()
        return self.connection.connection.literal(sql, params)


class DatabaseIntrospection(psycopg.DatabaseWrapper.introspection_class):  # type: ignore[misc]
    def get_table_description(self, cursor: Any, table_name: str) -> Any:
        found = super().get_table_description(cursor, table_name)
        if not self.connection.uses_asyncpg:
            return found
        # asyncpg keeps the sizes of the columns for itself
        query = "SELECT attname, atttypmod, attlen FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0"
        cursor.execute(query, [self.connection.ops.quote_name(table_name)])
        sizes = {name: sizes for name, *sizes in cursor.fetchall()}
        types = cursor.adapters.types
        return [self._sized(line, types.get(line.type_code), *sizes[line.name]) for line in found]

    @staticmethod
    def _sized(line: Any, kind: Any, modifier: int, length: int) -> Any:
        size = length if length >= 0 else None
        if kind is None:
            return line._replace(display_size=size, internal_size=size)
        shown = kind.get_display_size(modifier)
        return line._replace(
            display_size=size if shown is None else shown,
            internal_size=size,
            precision=kind.get_precision(modifier),
            scale=kind.get_scale(modifier),
        )


class DatabaseWrapper(Bridged, base.DatabaseWrapper):
    has_driver = is_psycopg3 and find_spec("sqlalchemy") is not None
    features_class = DatabaseFeatures
    introspection_class = DatabaseIntrospection
    ops_class = DatabaseOperations

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.is_compiled = False
        self.uses_asyncpg = self.is_async and self._driver() == "asyncpg"

    def _driver(self) -> str:
        options = self.settings_dict["OPTIONS"]
        driver = options.get("driver")
        if driver is not None:
            if driver not in DRIVERS:
                raise ImproperlyConfigured(f"The driver {driver!r} is not one of {', '.join(DRIVERS)}.")
            return str(driver)
        if find_spec("asyncpg") is None:
            return "psycopg"
        from .asyncpg_driver import OPTIONS

        given = {*options} - {"pool", "isolation_level", "assume_role", "server_side_binding", "prepare_threshold"}
        return "psycopg" if self._is_pooled() or given - OPTIONS else "asyncpg"

    def _is_pooled(self) -> bool:
        """Whether a pooler may give each transaction another connection: nothing prepared can stay."""
        is_never_prepared = self.settings_dict["OPTIONS"].get("prepare_threshold", 0) is None
        return is_never_prepared or bool(self.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS"))

    def get_connection_params(self) -> dict[str, Any]:
        params: dict[str, Any] = super().get_connection_params()
        params.pop("driver", None)
        return params

    @property
    def pool(self) -> Any:
        # Django's own is for its sync connections
        return None if self.is_async else super().pool

    def _dialect(self) -> Any:
        driver: Any = import_module(".asyncpg_driver" if self.uses_asyncpg else ".driver", __package__)
        return driver.Dialect(dbapi=driver.Dialect.import_dbapi())

    def _isolation_level(self) -> Any:
        level = self.settings_dict["OPTIONS"].get("isolation_level")
        if level is None:
            return None
        try:
            return psycopg.IsolationLevel(level)
        except ValueError as error:
            raise ImproperlyConfigured(
                f"Invalid transaction isolation level {level} specified. Use one of the psycopg.IsolationLevel values."
            ) from error

    def _connect(self, dialect: Any) -> Any:
        level = self._isolation_level()
        params = self.get_connection_params()
        if self.uses_asyncpg:
            from . import asyncpg_driver as asyncpg

            if unknown := {*params} - _OF_DJANGO - asyncpg.OPTIONS:
                raise ImproperlyConfigured(f"asyncpg does not have these OPTIONS: {', '.join(sorted(unknown))}.")
            found: Any = asyncpg.connect(params, self.timezone_name, self._is_pooled())
            found.isolation_level = level
            return found
        from .driver import CURSORS, connect

        params["autocommit"] = True
        params["cursor_factory"] = CURSORS[params["cursor_factory"]]
        connection = connect(dialect.dbapi, params)
        if level is not None:
            connection.set_isolation_level(level)
        return connection

    def _is_idle(self) -> bool:
        from psycopg.pq import TransactionStatus

        return bool(self.connection.info.transaction_status == TransactionStatus.IDLE)

    def create_cursor(self, name: str | None = None) -> Any:
        if not self.is_async:
            return super().create_cursor(name)
        if self.uses_asyncpg:
            from . import asyncpg_driver as asyncpg

            self.connection.use(self.timezone)
            if name:
                return asyncpg.Stream(self, name)
            is_told = self.settings_dict["OPTIONS"].get("server_side_binding") is True
            return asyncpg.Cursor(self.connection, self.is_compiled or is_told)
        if not name:
            return super().create_cursor(name)
        from .driver import Stream

        cursor = Stream(self, name)
        psycopg.register_tzloader(self.timezone, cursor)
        return cursor
