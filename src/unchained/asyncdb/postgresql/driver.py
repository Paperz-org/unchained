"""SQLAlchemy's adapter for psycopg, with what Django expects of its cursors."""

from collections import deque
from collections.abc import Iterator
from typing import Any

from django.db.backends.postgresql import base
from psycopg import AsyncClientCursor, AsyncConnection, AsyncCursor, AsyncServerCursor
from psycopg.client_cursor import ClientCursorMixin
from sqlalchemy.dialects.postgresql.psycopg import (
    AsyncAdapt_psycopg_connection,
    AsyncAdapt_psycopg_cursor,
    AsyncAdapt_psycopg_ss_cursor,
    PGDialectAsync_psycopg,
)

from ..bridge import wait
from ..wrapper import Proxy, Streaming

Dialect = PGDialectAsync_psycopg
CURSORS: dict[Any, Any] = {base.Cursor: AsyncClientCursor, base.ServerBindingCursor: AsyncCursor}


class _Copy:
    """`with cursor.copy(...)`"""

    def __init__(self, real: Any) -> None:
        self.real = real

    def __enter__(self) -> Any:
        self.copy = wait(self.real.__aenter__())
        return self

    def __exit__(self, *error: object) -> Any:
        return wait(self.real.__aexit__(*error))

    def __iter__(self) -> Iterator[Any]:
        return self._each(self.copy)

    def rows(self) -> Iterator[Any]:
        return self._each(self.copy.rows())

    def set_types(self, types: Any) -> None:
        self.copy.set_types(types)

    @staticmethod
    def _each(given: Any) -> Iterator[Any]:
        rows = aiter(given)
        while True:
            try:
                yield wait(anext(rows))
            except StopAsyncIteration:
                return

    def __getattr__(self, name: str) -> Any:
        return lambda *args: wait(getattr(self.copy, name)(*args))


class Cursor(Proxy, AsyncAdapt_psycopg_cursor):
    def callproc(self, name: Any, args: Any = None) -> Any:
        mixin: Any = base.CursorMixin
        return mixin.callproc(self, name, args)

    def nextset(self) -> Any:
        real: Any = self._cursor
        found = real.nextset()  # not async in psycopg
        if found:
            self._rows = deque(wait(self._cursor.fetchall()) if self._cursor.description else ())
        return found

    def copy(self, *args: Any, **options: Any) -> _Copy:
        real: Any = self._cursor
        return _Copy(real.copy(*args, **options))


class ServerSideCursor(ClientCursorMixin[Any], AsyncServerCursor[Any]):
    pass


class Stream(Streaming, Proxy, AsyncAdapt_psycopg_ss_cursor):
    def __init__(self, wrapper: Any, name: str) -> None:
        self.wrapper = wrapper
        super().__init__(wrapper.connection, name)
        self.start(wrapper)

    def _make_new_cursor(self, connection: Any) -> Any:
        options = {"name": self.name, "scrollable": False, "withhold": connection.autocommit}
        if self.wrapper.settings_dict["OPTIONS"].get("server_side_binding") is True:
            return connection.cursor(**options)
        return ServerSideCursor(connection, **options)

    def close_for_good(self) -> None:
        AsyncAdapt_psycopg_ss_cursor.close(self)


class Connection(Proxy, AsyncAdapt_psycopg_connection):
    _cursor_cls = Cursor

    def cursor(self, name: Any = None, /) -> Any:
        return Cursor(self)


def connect(dbapi: Any, params: dict[str, Any]) -> Connection:
    connected: Any = AsyncConnection.connect(**params)
    return wait(Connection.create(dbapi, connected))
