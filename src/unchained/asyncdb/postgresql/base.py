"""PostgreSQL, with the async side of psycopg 3."""

from importlib.util import find_spec
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db.backends.postgresql import base
from django.db.backends.postgresql.psycopg_any import is_psycopg3

from ..wrapper import Bridged

psycopg: Any = base  # what Django takes from the version there is, unknown to django-stubs


class DatabaseWrapper(Bridged, base.DatabaseWrapper):
    has_driver = is_psycopg3 and find_spec("sqlalchemy") is not None

    @property
    def pool(self) -> Any:
        # Django's own is for its sync connections
        return None if self.is_async else super().pool

    def _dialect(self) -> Any:
        from .driver import Dialect

        return Dialect(dbapi=Dialect.import_dbapi())

    def _connect(self, dialect: Any) -> Any:
        from .driver import CURSORS, connect

        params = {**self.get_connection_params(), "autocommit": True}
        params["cursor_factory"] = CURSORS[params["cursor_factory"]]
        level = self.settings_dict["OPTIONS"].get("isolation_level")
        if level is not None:
            try:
                level = psycopg.IsolationLevel(level)
            except ValueError as error:
                raise ImproperlyConfigured(
                    f"Invalid transaction isolation level {level} specified. "
                    "Use one of the psycopg.IsolationLevel values."
                ) from error
        connection = connect(dialect.dbapi, params)
        if level is not None:
            connection.set_isolation_level(level)
        return connection

    def _is_idle(self) -> bool:
        from psycopg.pq import TransactionStatus

        return bool(self.connection.info.transaction_status == TransactionStatus.IDLE)

    def create_cursor(self, name: str | None = None) -> Any:
        if not self.is_async or not name:
            return super().create_cursor(name)
        from .driver import Stream

        cursor = Stream(self, name)
        psycopg.register_tzloader(self.timezone, cursor)
        return cursor
