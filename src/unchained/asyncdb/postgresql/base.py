"""PostgreSQL, with asyncpg when it is installed, or the async side of psycopg 3."""

from functools import cache
from importlib import import_module
from importlib.util import find_spec
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.postgresql import base
from django.db.backends.postgresql.psycopg_any import is_psycopg3
from django.utils.functional import cached_property

from ..wrapper import Bridged

psycopg: Any = base  # what Django takes from the version there is, unknown to django-stubs
DRIVERS = ("asyncpg", "psycopg")
#: What Django adds to the options, and what is not for the connection.
_OF_DJANGO = {"client_encoding", "context", "cursor_factory", "prepare_threshold"}


@cache
def _compiler(kind: Any) -> Any:
    """What Django compiles is made for parameters whose types are told, unlike some SQL written by hand."""

    class Compiler(kind):  # type: ignore[misc]
        def execute_sql(self, *args: Any, **kwargs: Any) -> Any:
            self.connection.is_compiled = True
            try:
                return super().execute_sql(*args, **kwargs)
            finally:
                self.connection.is_compiled = False

    return Compiler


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


class DatabaseWrapper(Bridged, base.DatabaseWrapper):
    has_driver = is_psycopg3 and find_spec("sqlalchemy") is not None
    features_class = DatabaseFeatures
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

        # with these settings, a pooler may give each query another connection, which statements prepared
        # by asyncpg do not stand
        is_pooled = self.settings_dict.get("DISABLE_SERVER_SIDE_CURSORS")
        given = {*options} - {"driver", "pool", "isolation_level", "assume_role", "server_side_binding"}
        return "psycopg" if is_pooled or given - OPTIONS else "asyncpg"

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
            found: Any = asyncpg.connect(params, self.timezone, self.timezone_name)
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
