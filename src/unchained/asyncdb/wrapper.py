"""What the engines share: an async driver, seen as a sync one by SQLAlchemy's adapters."""

import asyncio
from typing import Any

from django.db.backends.base.base import BaseDatabaseWrapper

from .bridge import bridged, is_bridged, spawn
from .pools import Pool, pool_of, pools_in_use
from .scopes import open_scope


class Proxy:
    """Added to an adapter: gives what Django reads of the driver, and works from a thread of the task."""

    def __init_subclass__(cls) -> None:
        for name in ("execute", "executemany", "nextset", "commit", "rollback", "autocommit", "cursor"):
            does = getattr(cls, name, None)
            if callable(does):
                setattr(cls, name, bridged(does))

    def __getattr__(self, name: str) -> Any:
        if name in ("_cursor", "_connection"):  # not there yet
            raise AttributeError(name)
        return getattr(self._cursor if hasattr(type(self), "_cursor") else self._connection, name)


class Bridged(BaseDatabaseWrapper):
    """Added to the `DatabaseWrapper` of Django: its connections are async when made for a task."""

    #: Whether the async driver of this engine is installed.
    has_driver = False
    is_streaming = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        scope = open_scope()
        self.is_async = scope is not None and not scope.on_threads
        self.is_broken = False

    def _dialect(self) -> Any:
        """SQLAlchemy's, which knows the driver."""
        raise NotImplementedError

    def _connect(self, dialect: Any) -> Any:
        raise NotImplementedError

    def _is_idle(self) -> bool:
        """Whether nothing is left of a transaction, without asking the database."""
        raise NotImplementedError

    @property
    def is_reusable(self) -> bool:
        return self.connection is None and not self.in_atomic_block and not self.closed_in_transaction

    def _make_pool(self) -> Pool:
        given = self.settings_dict["OPTIONS"].get("pool")
        options = given if isinstance(given, dict) else {}
        dialect = self._dialect()
        return Pool(
            lambda: self._connect(dialect),
            dialect=dialect,
            pool_size=options.get("max_size", 20),
            max_overflow=0,
            timeout=options.get("timeout", 30),
            recycle=options.get("max_lifetime", 3600),
            pre_ping=self.settings_dict["CONN_HEALTH_CHECKS"],
            use_lifo=True,
            reset_on_return=None,  # see _close
        )

    @bridged
    def _acquire(self) -> Any:
        self._pool = pool_of(self.settings_dict, self._make_pool)
        self._entry = self._pool.connect()
        return self._entry.dbapi_connection

    def close_if_health_check_failed(self) -> None:
        if not self.is_async:  # the pool does it
            super().close_if_health_check_failed()

    def get_new_connection(self, conn_params: Any) -> Any:
        return self._acquire() if self.is_async else super().get_new_connection(conn_params)

    def _set_autocommit(self, autocommit: bool) -> None:
        django: Any = super()
        change = django._set_autocommit
        if not self.is_async or is_bridged():
            # one from the pool is often as it should be; some drivers have a method there
            if not self.is_async or getattr(self.connection, "autocommit", None) is not autocommit:
                change(autocommit)
        else:
            bridged(change)(autocommit)

    def _close(self) -> None:
        if self.is_async:
            self._release()
        else:
            django: Any = super()
            django._close()

    @bridged
    def _release(self) -> None:
        if self.connection is None:
            return
        is_clean = not self.is_broken and not self._pool.is_closed and self._is_idle()
        self.connection = None
        self.is_broken = False
        if is_clean:
            self._entry.close()
        else:
            # cut in the middle of something: another request must not get it, or nobody is there to close it
            self._entry.invalidate()


class Streaming:
    """A cursor on the server: its connection is given back once it is read, not after each part."""

    wrapper: Any

    def start(self, wrapper: Any) -> None:
        self.wrapper = wrapper
        self.loop = asyncio.get_running_loop()
        wrapper.is_streaming = True
        self.pools = pools_in_use()
        self.pools.streams.add(self)

    def close_for_good(self) -> None:
        """On the server."""
        raise NotImplementedError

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
        self.pools.ending.add(task)
        task.add_done_callback(self.pools.ending.discard)

    def end(self) -> None:
        if self not in self.pools.streams:
            return
        self.pools.streams.remove(self)
        self.wrapper.is_streaming = False
        try:
            self.close_for_good()
        finally:
            if not self.wrapper.in_atomic_block:
                self.wrapper.close()
