"""MySQL and MariaDB, with aiomysql."""

from importlib.util import find_spec
from typing import Any

if find_spec("MySQLdb") is None and find_spec("pymysql"):
    # comes with aiomysql, and does for Django what mysqlclient does
    import pymysql

    pymysql.install_as_MySQLdb()

from django.db.backends.mysql import base

from ..wrapper import Bridged


class DatabaseWrapper(Bridged, base.DatabaseWrapper):
    has_driver = find_spec("aiomysql") is not None and find_spec("sqlalchemy") is not None

    def get_connection_params(self) -> dict[str, Any]:
        params: Any = super().get_connection_params()
        params.pop("pool", None)
        return dict(params)

    def _dialect(self) -> Any:
        from .driver import Dialect

        return Dialect(dbapi=Dialect.import_dbapi())

    def _connect(self, dialect: Any) -> Any:
        from .driver import connect

        return connect(dialect.dbapi, self.get_connection_params())

    def _is_idle(self) -> bool:
        return not self.connection.closed and not self.connection.get_transaction_status()

    def is_usable(self) -> bool:
        return self.connection is not None and bool(super().is_usable())

    def init_connection_state(self) -> None:
        # with queries, whose effects last as long as the connection
        if not self.is_async:
            super().init_connection_state()
            return
        info: Any = self._entry.record_info
        if not info.get("is_ready"):
            super().init_connection_state()
            info["is_ready"] = True
