"""SQLAlchemy's adapter for psycopg, with what Django expects of its cursors."""

import asyncio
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

from ..bridge import is_bridged, spawn, wait
from ..pools import open_streams
from ..wrapper import Proxy

Dialect = PGDialectAsync_psycopg
CURSORS: dict[Any, Any] = {base.Cursor: AsyncClientCursor, base.ServerBindingCursor: AsyncCursor}
_background: set[asyncio.Task[None]] = set()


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
        rows = aiter(self.copy)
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

    def copy(self, *args: Any, **options: Any) -> _Copy:
        real: Any = self._cursor
        return _Copy(real.copy(*args, **options))


class ServerSideCursor(ClientCursorMixin[Any], AsyncServerCursor[Any]):
    pass


class Stream(Proxy, AsyncAdapt_psycopg_ss_cursor):
    """A cursor on the server: its connection is given back once it is read, not after each part."""

    def __init__(self, wrapper: Any, name: str) -> None:
        self.wrapper = wrapper
        self.loop = asyncio.get_running_loop()
        super().__init__(wrapper.connection, name)
        wrapper.is_streaming = True
        self.open_streams = open_streams()
        self.open_streams.add(self)

    def _make_new_cursor(self, connection: Any) -> Any:
        options = {"name": self.name, "scrollable": False, "withhold": connection.autocommit}
        if self.wrapper.settings_dict["OPTIONS"].get("server_side_binding") is True:
            return connection.cursor(**options)
        return ServerSideCursor(connection, **options)

    def close(self) -> None:
        if not self.wrapper.is_streaming:
            return
        if is_bridged():
            self.end()
        else:
            # `break` in an `async for`: Python drops the iterator wherever it wants
            self.loop.call_soon_threadsafe(self._end_later)

    def _end_later(self) -> None:
        task = self.loop.create_task(spawn(self.end))
        _background.add(task)
        task.add_done_callback(_background.discard)

    def end(self) -> None:
        if self not in self.open_streams:
            return
        self.open_streams.remove(self)
        self.wrapper.is_streaming = False
        try:
            super().close()
        finally:
            if not self.wrapper.in_atomic_block:
                self.wrapper.close()


class Connection(Proxy, AsyncAdapt_psycopg_connection):
    _cursor_cls = Cursor

    def cursor(self, name: Any = None, /) -> Any:
        return Cursor(self)


def connect(dbapi: Any, params: dict[str, Any]) -> Connection:
    connected: Any = AsyncConnection.connect(**params)
    return wait(Connection.create(dbapi, connected))
