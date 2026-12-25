"""SQLAlchemy's adapter for aiomysql, with what Django expects of its connections."""

from typing import Any

import aiomysql
import pymysql.connections
from django.db.backends.mysql import base
from django.db.backends.utils import typecast_time
from pymysql.constants import FIELD_TYPE
from pymysql.converters import conversions
from sqlalchemy.dialects.mysql.aiomysql import (
    AsyncAdapt_aiomysql_connection,
    AsyncAdapt_aiomysql_cursor,
    MySQLDialect_aiomysql,
)

from ..bridge import wait
from ..wrapper import Proxy

Dialect = MySQLDialect_aiomysql
MySQLdb: Any = vars(base)["Database"]
PyMySQL: Any = pymysql.connections.Connection


class Cursor(Proxy, AsyncAdapt_aiomysql_cursor):
    # tuples, as the drivers of MySQL do: Django reads until it gets an empty one
    def fetchmany(self, size: int | None = None) -> tuple[Any, ...]:
        return tuple(super().fetchmany(size))

    def fetchall(self) -> tuple[Any, ...]:
        return tuple(super().fetchall())


class _Real(aiomysql.Connection):  # type: ignore[misc]
    # aiomysql's own fails for bytes since PyMySQL 1.2
    escape = PyMySQL.escape
    _escape_string = aiomysql.Connection.escape_string


async def _connected(params: dict[str, Any]) -> _Real:
    connection = _Real(**params)
    try:
        await connection._connect()
        # the collation of the server, as with the drivers Django is made for: aiomysql picks an older one
        await connection.query(f"SET NAMES {connection.charset}")
    except BaseException:  # a request can be cancelled here
        connection.close()
        raise
    return connection


class Connection(Proxy, AsyncAdapt_aiomysql_connection):
    _cursor_cls = Cursor

    @classmethod
    def _handle_exception_no_connection(cls, dbapi: Any, error: Exception) -> Any:
        # Django knows the errors of the driver it was made for
        raise getattr(MySQLdb, type(error).__name__, type(error))(*error.args) from error


def connect(dbapi: Any, params: dict[str, Any]) -> Connection:
    params["conv"] = {**conversions, FIELD_TYPE.TIME: typecast_time}
    params["db"] = params.pop("database", None)
    connected: Any = _connected(params)
    return wait(Connection.create(dbapi, connected))
