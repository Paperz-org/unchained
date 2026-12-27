"""
PostgreSQL through asyncpg, which costs less than half of psycopg, with what Django expects of psycopg.

Values: those that asyncpg writes and reads as psycopg does go through it. For all others, in both
directions, psycopg makes the text that PostgreSQL reads or writes: JSON, arrays, ranges, hstore, what a
project registers... So are the errors, which are the classes of psycopg.

Parameters: PostgreSQL is told their types, as psycopg does with `server_side_binding`. What Django compiles
is made for it. SQL written by hand is not, as in `interval %s`: psycopg writes the values in it, as usual.
"""

import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from functools import lru_cache
from importlib import import_module
from types import SimpleNamespace
from typing import Any, NamedTuple, Self
from urllib.parse import urlencode
from uuid import UUID, uuid4

import psycopg
from django.db.backends.postgresql import base
from psycopg import errors, sql
from psycopg._copy_base import TextFormatter, _parse_row_text
from psycopg._queries import PostgresClientQuery, _split_query
from psycopg.adapt import AdaptersMap, Loader, PyFormat, Transformer
from psycopg.pq import DiagnosticField, Format, TransactionStatus
from psycopg.types.array import ListDumper, _get_needs_quotes_regexp
from psycopg.types.numeric import Int2, Int4, Int8
from psycopg.types.string import BytesDumper
from sqlalchemy.dialects.postgresql.psycopg import PGDialectAsync_psycopg

from ..bridge import bridged, wait
from ..wrapper import Streaming
from .base import Several

asyncpg: Any = import_module("asyncpg")  # without types, and optional

#: What both drivers read alike, and what this one writes from an object of Python.
_OBJECTS = {
    16: "bool",
    17: "bytea",
    18: '"char"',
    20: "int8",
    21: "int2",
    23: "int4",
    26: "oid",
    701: "float8",
    1082: "date",
    1083: "time",
    1114: "timestamp",
    1184: "timestamptz",
    1186: "interval",
    2950: "uuid",
}
_TEXTS = {19, 25, 1042, 1043, 3802}  # name, text, char, varchar, jsonb
_STRINGS = _TEXTS - {3802}
_NATIVE = {*_OBJECTS, *_TEXTS} - {18}
_WRITTEN = {*_OBJECTS} - {18, 26, 1083}
_TIMESTAMPTZ = 1184

#: The options that both drivers have, the others need psycopg.
_SSL = {"sslmode", "sslcert", "sslkey", "sslrootcert", "sslcrl"}
_SETTINGS = {"application_name", "options"}
OPTIONS = {"dbname", "user", "password", "host", "port", "passfile", "connect_timeout", *_SSL, *_SETTINGS}

# errors

_FIELDS = {
    "severity": DiagnosticField.SEVERITY,
    "severity_en": DiagnosticField.SEVERITY_NONLOCALIZED,
    "sqlstate": DiagnosticField.SQLSTATE,
    "message": DiagnosticField.MESSAGE_PRIMARY,
    "detail": DiagnosticField.MESSAGE_DETAIL,
    "hint": DiagnosticField.MESSAGE_HINT,
    "position": DiagnosticField.STATEMENT_POSITION,
    "internal_position": DiagnosticField.INTERNAL_POSITION,
    "internal_query": DiagnosticField.INTERNAL_QUERY,
    "context": DiagnosticField.CONTEXT,
    "schema_name": DiagnosticField.SCHEMA_NAME,
    "table_name": DiagnosticField.TABLE_NAME,
    "column_name": DiagnosticField.COLUMN_NAME,
    "data_type_name": DiagnosticField.DATATYPE_NAME,
    "constraint_name": DiagnosticField.CONSTRAINT_NAME,
    "server_source_filename": DiagnosticField.SOURCE_FILE,
    "server_source_line": DiagnosticField.SOURCE_LINE,
    "server_source_function": DiagnosticField.SOURCE_FUNCTION,
}


def _error(error: BaseException) -> psycopg.Error:
    """That of psycopg, with its `sqlstate` and `diag`."""
    state = getattr(error, "sqlstate", None)
    if isinstance(error, asyncpg.PostgresError) and state:
        found = {field: getattr(error, name, None) for name, field in _FIELDS.items()}
        info = {field: None if value is None else str(value).encode() for field, value in found.items()}
        lines = [str(error.args[0])]
        for title, name in (("DETAIL", "detail"), ("HINT", "hint"), ("CONTEXT", "context")):
            if value := getattr(error, name, None):
                lines.append(f"{title}:  {value}")
        if isinstance(error, asyncpg.InvalidSQLStatementNameError):
            lines.append("HINT:  With a pooler like PgBouncer, set DISABLE_SERVER_SIDE_CURSORS=True.")
        kind: Any = errors._class_for_state(state)
        return kind("\n".join(lines), info=info)  # type: ignore[no-any-return]
    if isinstance(error, TimeoutError):
        return errors.ConnectionTimeout("connection timeout expired")
    if isinstance(error, (asyncpg.DataError, ValueError)):
        return psycopg.DataError(str(error))
    if isinstance(error, asyncpg.InterfaceError):
        is_closed = "closed" in str(error)
        return psycopg.OperationalError(str(error)) if is_closed else psycopg.InterfaceError(str(error))
    if isinstance(error, asyncpg.InternalClientError):
        return psycopg.InternalError(str(error))
    return psycopg.OperationalError(str(error))


class _Errors:
    """What asyncpg raises, as psycopg does."""

    kinds = (asyncpg.PostgresError, asyncpg.InterfaceError, asyncpg.InternalClientError, OSError, ValueError)

    def __enter__(self) -> None: ...

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        if error is not None and isinstance(error, self.kinds):
            raise _error(error) from error


_errors = _Errors()


# parameters


def _of_int(value: int) -> str | None:
    if -(2**15) <= value < 2**15:
        return "::int2"
    if -(2**31) <= value < 2**31:
        return "::int4"
    return "::int8" if -(2**63) <= value < 2**63 else None


def _of_datetime(value: datetime) -> str:
    return "::timestamptz" if value.tzinfo else "::timestamp"


#: The types psycopg says to the server for the objects that asyncpg writes. None is left to the server.
_CASTS: dict[type, str | Callable[[Any], str | None]] = {
    type(None): "NULL",
    str: "",
    bool: "::bool",
    int: _of_int,
    Int2: "::int2",
    Int4: "::int4",
    Int8: "::int8",
    float: "::float8",
    UUID: "::uuid",
    bytes: "::bytea",
    date: "::date",
    datetime: _of_datetime,
    timedelta: "::interval",
}

_INTS = {int, Int2, Int4, Int8}
#: The types whose values are all of one type for the server.
_ALIKE = {*_CASTS, Decimal, time} - {type(None)}
#: The arrays of integers, from the smallest.
_INTEGERS = {1005: "ANY::int2[]", 1007: "ANY::int4[]", 1016: "ANY::int8[]"}

#: The longest lists for which a plan made for any values is good enough: with an index to find them, and without.
LONG, SHORT = 1000, 8
#: What a connection remembers: as many as asyncpg keeps statements.
MOST = 100


def _remember(known: dict[Any, Any], key: Any, value: Any) -> None:
    """The oldest one leaves."""
    if key not in known and len(known) >= MOST:
        del known[next(iter(known))]
    known[key] = value


_places = re.compile("%[%s]")


def _spread(query: str, params: Sequence[Any]) -> tuple[str, list[Any]]:
    """`IN` as Django writes it, with a parameter for each value."""
    values, found = iter(params), list[Any]()

    def place(match: re.Match[str]) -> str:
        if match[0] == "%%":
            return "%%"
        value = next(values)
        if type(value) is not Several:
            found.append(value)
            return "%s"
        found.extend(value)
        return f"({', '.join(['%s'] * len(value))})"

    return _places.sub(place, query), found


@lru_cache(1024)
def _numbered(query: str, casts: tuple[str, ...]) -> str:
    """`%s::date` as `$1::date`, with the types of the parameters, and `IN %s` as `= ANY($1)`."""
    parts = _split_query(query.encode())
    if len(parts) - 1 != len(casts):
        raise psycopg.ProgrammingError(
            f"the query has {len(parts) - 1} placeholders but {len(casts)} parameters were passed"
        )
    found = []
    for number, (part, cast) in enumerate(zip(parts, casts, strict=False), 1):
        before = part.pre.decode()
        if cast.startswith("ANY"):
            found.append(f"{before.removesuffix('IN ')}= ANY(${number}{cast[3:]})")
        else:
            found.append(f"{before}${number}{cast}")
    return "".join(found) + parts[-1].pre.decode()


def _compares(query: str, params: Sequence[Any]) -> bool:
    """
    Whether PostgreSQL may have to see that two parameters are the same, as in `select a + %s group by a + %s`.

    It does for values written in the query, never for `$1` and `$2`.
    """
    if len(params) < 2 or not ("GROUP BY" in query or "DISTINCT" in query):
        return False
    return any(one is other or one == other for index, one in enumerate(params) for other in params[:index])


#: What returns rows, or counts them. For the others, one trip to the server is enough.
_ROWS = {
    "select",
    "insert",
    "update",
    "delete",
    "merge",
    "with",
    "values",
    "table",
    "show",
    "explain",
    "fetch",
    "execute",
    "call",
}
#: After these, what was prepared may be wrong, or gone.
_CHANGES = {"alter", "drop", "discard", "deallocate"}
_CONTROL = {"begin", "start", "commit", "end", "rollback", "abort", "savepoint", "release"}
_first_word = re.compile(r"(?:\s|\(|--[^\n]*(?:\n|$)|/\*.*?\*/)*(\w*)", re.DOTALL)
_pieces = re.compile(
    r"""\b[eE]'(?:[^'\\]|\\.|'')*'|'[^']*'|"[^"]*"|(\$\w*\$).*?\1|--[^\n]*|/\*.*?\*/|;""",
    re.DOTALL,
)


_nothing = re.compile(r"(?:\s|;|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.DOTALL)


def _word(query: str) -> str:
    found = _first_word.match(query)
    return found[1].lower() if found else ""


def _statements(query: str) -> list[str]:
    if ";" not in query:
        return [query]
    found, start = [], 0
    for piece in _pieces.finditer(query):
        if piece[0] == ";":
            found.append(query[start : piece.start()])
            start = piece.end()
    found.append(query[start:])
    return [one for one in found if _word(one)] or [query]


# results


class _Column(NamedTuple):
    name: str
    type_code: int
    display_size: None = None
    internal_size: None = None
    precision: None = None
    scale: None = None
    null_ok: None = None


class Column(_Column):
    """As that of psycopg, which has seven values and an attribute more."""

    #: the name of the type, that Django reads since 6.1; asyncpg does not tell its size
    type_display: str


class _Result(NamedTuple):
    rows: Sequence[Any]
    status: str
    #: None when it has no rows, and not an empty list of them
    columns: list[Column] | None
    #: what to call on some of the columns
    loads: list[tuple[int, Callable[[Any], Any]]]

    def affected(self) -> int:
        if self.columns is not None:
            return len(self.rows)
        last = self.status.rsplit(" ", 1)[-1]
        return int(last) if last.isdigit() else -1

    def read(self, start: int, end: int | None) -> list[tuple[Any, ...]]:
        rows = self.rows[start:end]
        if not self.loads:
            return [*map(tuple, rows)]
        found = []
        for row in rows:
            values = [*row]
            for index, load in self.loads:
                if values[index] is not None:
                    values[index] = load(values[index])
            found.append(tuple(values))
        return found


_EMPTY = _Result((), "", None, [])


class _Real(asyncpg.Connection):  # type: ignore[misc]
    """asks nothing to the server about the types it does not know: they are read as text."""

    async def _introspect_types(self, typeoids: Any, timeout: Any) -> Any:
        read_as_text(self, typeoids)
        return [], self  # as if a statement with a name had asked, for the one in progress to stay

    name = "none"

    def _get_unique_id(self, prefix: str) -> str:
        # asyncpg counts from 1 in each process: behind a pooler, two would have other queries of the same name
        return f"__asyncpg_{prefix}_{uuid4().hex}"


def read_as_text(real: Any, oids: Any) -> None:
    settings = real._protocol.get_settings()
    for oid in oids:
        settings.set_builtin_type_codec(oid, str(oid), "", "scalar", 25, "text")


#: Those that asyncpg knows but reads as other objects than psycopg, like inet or point.
_OTHERS = sorted({*asyncpg.protocol.BUILTIN_TYPE_NAME_MAP.values()} - _NATIVE | {18})


class _DateLoader(Loader):
    """That of psycopg asks the timezone to its connection. PostgreSQL has already moved the date to it."""

    timezone: tzinfo | None = UTC

    def load(self, data: Any) -> datetime:
        text = bytes(data).decode()
        try:
            return datetime.fromisoformat(text).replace(tzinfo=self.timezone)
        except ValueError as error:
            raise psycopg.DataError(f"can't parse timestamptz {text!r}: {error}") from None


class _Bytes(BytesDumper):
    """What psycopg writes without a connection is for a literal, not for a parameter."""

    def dump(self, obj: Any) -> bytes:
        return b"\\x" + bytes(obj.obj if isinstance(obj, psycopg.Binary) else obj).hex().encode()

    def quote(self, obj: Any) -> bytes:
        return b" E'\\" + self.dump(obj) + b"'"


class _List(ListDumper):
    """The rows of an `INSERT` are a list for each column: psycopg looks in each value for what needs quotes."""

    def dump(self, obj: list[Any]) -> Any:
        if self.sub_dumper is None or not obj or any(issubclass(kind, list) for kind in {*map(type, obj)}):
            return super().dump(obj)
        write = self.sub_dumper.dump
        texts: list[Any] = [None if item is None else write(item) for item in obj]
        delimiter = self.delimiter
        if self.oid and None not in texts:
            # quotes around all of them are read alike. Without a type, the text itself can be what is wanted
            text = (b'"%b"' % delimiter).join(texts)
            if b"\\" not in text and text.count(b'"') == 2 * (len(texts) - 1):
                return b'{"%b"}' % text
        needs_quotes = _get_needs_quotes_regexp(delimiter).search
        return b"{%b}" % delimiter.join(
            [b"NULL" if text is None else _quoted(text) if needs_quotes(text) else text for text in texts]
        )


def _quoted(text: Any) -> bytes:
    return b'"%b"' % bytes(text).replace(b"\\", b"\\\\").replace(b'"', b'\\"')


class Info:
    """`connection.info`"""

    encoding = "utf-8"

    def __init__(self, real: Any) -> None:
        self._real = real

    def parameter_status(self, name: str) -> str | None:
        return getattr(self._real.get_settings(), name, None)

    @property
    def server_version(self) -> int:
        version = self._real.get_server_version()
        return int(version.major * 10000 + version.micro)  # 17.4 is 17.0.4 for asyncpg

    @property
    def backend_pid(self) -> int:
        return int(self._real.get_server_pid())

    @property
    def transaction_status(self) -> TransactionStatus:
        if self._real.is_closed():
            return TransactionStatus.UNKNOWN
        return TransactionStatus.INTRANS if self._real.is_in_transaction() else TransactionStatus.IDLE


#: What a statement prepared before a table changed can give, or one that the server does not have any more.
_STALE = (
    asyncpg.InvalidCachedStatementError,
    asyncpg.InvalidSQLStatementNameError,
    asyncpg.UndefinedFunctionError,  # no operator between the new type and that of a parameter
    asyncpg.DatatypeMismatchError,
)


class Connection:
    #: how many times the statements of all the connections were found to be old
    version = 0
    #: for psycopg, which adapts values without a connection too
    connection = None

    def __init__(self, real: Any, adapters: AdaptersMap, is_pooled: bool) -> None:
        self.real = real
        self.adapters = AdaptersMap(adapters)
        self.info = Info(real)
        self.is_pooled = is_pooled
        self._version = Connection.version
        self._known: dict[str, None] = {}
        self._runs: dict[str, int] = {}
        self.autocommit = True
        self.isolation_level: psycopg.IsolationLevel | None = None
        self.timezone: Any = UTC
        self.adapters.register_loader("timestamptz", _DateLoader)
        self._typed: dict[tuple[str, tuple[str, ...]], str] = {}
        self._texts: dict[str, tuple[tuple[str, ...], str]] = {}
        self._described: dict[Any, tuple[list[Column] | None, list[Any]]] = {}
        read_as_text(real, _OTHERS)
        for kind in (bytes, bytearray, memoryview, psycopg.Binary):
            self.adapters.register_dumper(kind, _Bytes)
        if self.adapters.get_dumper(list, PyFormat.TEXT) is ListDumper:
            self.adapters.register_dumper(list, _List)

    def use(self, timezone: Any) -> None:
        """Django has dates in its own timezone, or without any. asyncpg only has them in UTC."""
        if timezone is self.timezone:
            return
        self.timezone = timezone
        self.adapters.register_loader("timestamptz", type("Loader", (_DateLoader,), {"timezone": timezone}))
        if timezone is UTC:
            self.real._protocol.get_settings().remove_python_codec(_TIMESTAMPTZ, "", "")
        else:
            read_as_text(self.real, [_TIMESTAMPTZ])
        self.forget()

    @property
    def closed(self) -> bool:
        return bool(self.real.is_closed())

    broken = closed

    def cursor(self) -> "Cursor":
        return Cursor(self)

    @bridged
    def _end(self, how: str) -> None:
        if self.real.is_in_transaction():
            with _errors:
                wait(self.real.execute(how))

    def commit(self) -> None:
        self._end("COMMIT")

    def rollback(self) -> None:
        self._end("ROLLBACK")

    def close(self) -> None:
        wait(self.real.close(timeout=2))

    def terminate(self) -> None:
        self.real.terminate()

    # parameters

    def _cast(self, value: Any) -> tuple[Any, str]:
        """A parameter, and the type to tell: none for what the server knows better."""
        found = _CASTS.get(type(value))
        if found is _of_datetime and value.tzinfo and self.timezone is not UTC:
            found = None  # both ways are in text, see `use`
        cast = found if found is None or isinstance(found, str) else found(value)
        if cast is not None:
            if type(value) is str and "\x00" in value:
                raise psycopg.DataError("PostgreSQL text fields cannot contain NUL (0x00) bytes")
            return value, cast
        if type(value) is Several:
            return self._cast_all(value)
        dumper = Transformer(self).get_dumper(value, PyFormat.TEXT)
        data = dumper.dump(value)
        text = None if data is None else bytes(data).decode()
        return text, self._named(dumper.oid)

    def _named(self, oid: int) -> str:
        """The type to tell for a value that is in text."""
        if not (known := self.adapters.types.get(oid) if oid else None):
            return ""
        name = known.regtype if known.oid == oid else f"{known.regtype}[]"
        return f"::text::{name}" if known.oid == oid and oid in _OBJECTS else f"::{name}"

    def _cast_all(self, values: Several) -> tuple[Any, str]:
        """
        An array, which PostgreSQL reads from its text. No type, as for texts, is that of the column.

        `IN` when it cannot be one: the values are of several types, or arrays themselves.
        """
        kinds = {*map(type, values)}
        if all(issubclass(kind, str) for kind in kinds):
            texts, casts = zip(*map(self._cast, values), strict=True)
            quoted = '","'.join([text.replace("\\", "\\\\").replace('"', '\\"') for text in texts])
            return (values, "IN") if any(casts) else (f'{{"{quoted}"}}', "ANY")
        if kinds <= _INTS:  # of the size of the values, as those that Django writes in a query
            sizes = [_of_int(value) or "::numeric" for value in (min(values), max(values))]
            return f"{{{','.join(map(int.__repr__, values))}}}", f"ANY{max(sizes)}[]"
        kind = kinds.pop()
        if kinds or kind not in _ALIKE:
            return values, "IN"
        if kind is UUID:
            return f"{{{','.join(map(str, values))}}}", "ANY::uuid[]"
        if kind is datetime and len({value.tzinfo is None for value in values}) > 1:
            return values, "IN"
        text, cast = self._cast([*values])
        return text, f"ANY{cast}"

    async def _bind(self, query: str, params: Any) -> tuple[str, list[Any]]:
        """The query with numbered parameters."""
        bound = [self._cast(value.obj if type(value) is psycopg.Binary else value) for value in params]
        key = query, tuple([cast for _, cast in bound])
        found = self._typed.get(key)
        if found is None:
            if "IN" in key[1]:
                return await self._bind(*_spread(query, params))
            found = await self._text(*key)
            _remember(self._typed, key, found)
        return found, [value for value, _ in bound]

    async def _text(self, query: str, casts: tuple[str, ...]) -> str:
        """The query with the types of its parameters. A NULL is of any type: the text can be that of other values."""
        before, text = self._texts.get(query, (("",) * len(casts), None))
        if text and all(cast in ("NULL", other) for cast, other in zip(casts, before, strict=True)):
            return text
        asked = tuple(["ANY" if cast in _INTEGERS.values() else cast.removeprefix("NULL") for cast in casts])
        found = _numbered(query, asked)
        if "" in asked or "ANY" in asked:
            # a text can be for another type, say a date: PostgreSQL reads it, as it does for a literal
            statement = await self.real._get_statement(found, None)
            kinds = [kind.oid for kind in statement._get_parameters()]
            found = _numbered(query, tuple(map(self._known_as, casts, kinds)))
        if found == text:
            casts = tuple([other if cast == "NULL" else cast for cast, other in zip(casts, before, strict=True)])
        _remember(self._texts, query, (casts, found))
        return found

    def _known_as(self, cast: str, oid: int) -> str:
        """The type of a parameter once the server has said which one it expects."""
        if cast in _INTEGERS.values():  # that of the column when it is large enough, as `IN` does
            return "ANY" if _INTEGERS.get(oid, "") >= cast else cast
        if cast == "NULL":  # as the values that asyncpg writes
            is_text = oid not in _WRITTEN or (oid == _TIMESTAMPTZ and self.timezone is not UTC)
            return self._named(0 if oid in _STRINGS else oid) if is_text else f"::{_OBJECTS[oid]}"
        return f"::text::{_OBJECTS[oid]}" if not cast and oid in _OBJECTS else cast

    def literal(self, query: Any, params: Any) -> str:
        """The query with its parameters written in it, by psycopg."""
        if isinstance(query, sql.Composable):
            query = query.as_string(self)
        if params is None:
            return query.decode() if isinstance(query, bytes) else str(query)
        if Several in map(type, params):
            query, params = _spread(query, params)
        written: Any = PostgresClientQuery(Transformer(self))
        written.convert(query, params)
        return str(written.query.decode())

    # queries

    async def begin(self) -> None:
        if not self.autocommit and not self.real.is_in_transaction():
            level = self.isolation_level
            await self.real.execute(f"BEGIN ISOLATION LEVEL {level.name.replace('_', ' ')}" if level else "BEGIN")

    def forget(self) -> None:
        """The statements prepared so far, which may be for tables as they were before."""
        self.real._drop_local_statement_cache()
        self._typed.clear()
        self._texts.clear()
        self._described.clear()
        self._known.clear()
        self._runs.clear()
        self._version = Connection.version

    async def _prepared(self, query: str, ask: Callable[[], Awaitable[_Result]]) -> _Result:
        """Once more if the statement was prepared before a table changed, unless that would lose a transaction."""
        if self._version != Connection.version:
            self.forget()
        is_inside, is_known = self.real.is_in_transaction(), query in self._known
        await self.begin()
        try:
            found = await ask()
        except _STALE:
            if not is_known:
                raise
            Connection.version += 1  # the other connections have the same ones
            self.forget()
            if is_inside:
                raise
            if self.real.is_in_transaction():
                await self.real.execute("ROLLBACK")
                await self.begin()
            return await ask()
        if query not in self._known:
            _remember(self._known, query, None)
        return found

    async def bound(self, query: str, params: Any) -> _Result:
        if _compares(query, params):
            [found] = await self.written(self.literal(query, params), is_constant=False)
            return found

        async def ask() -> _Result:
            text, values = await self._bind(query, params)
            if "= ANY($" in text:
                self._plan(text, [one for one in params if type(one) is Several])
            return await self.ask(text, values)

        return await self._prepared(query, ask)

    def _plan(self, query: str, lists: list[Several]) -> None:
        """
        Prepare a query again after five runs, which are those that PostgreSQL plans for their values.

        The next ones can have a plan for any values. It counts ten in a list, whatever there are, and compares them one
        by one with each row, instead of making a table of them. That is as good when an index finds the rows, unless
        there is a `LIMIT`: PostgreSQL then bets on how soon it finds enough of them.
        """
        runs = self._runs.get(query, 0)
        if runs >= 5 and (
            " LIMIT " in query or any(len(values) > (LONG if values.is_indexed else SHORT) for values in lists)
        ):
            runs, cache = 0, self.real._stmt_cache
            if entry := cache._entries.get((query, self.real._protocol.get_record_class(), False)):
                cache._clear_entry_callback(entry)
                cache._on_entry_expired(entry)
                self._described.pop(entry._statement, None)
        _remember(self._runs, query, runs + 1)

    async def written(self, query: str, is_constant: bool) -> list[_Result]:
        """What a query that may be several gives."""
        statements = _statements(query)
        if len(statements) == 1 and _word(query) in _ROWS and is_constant:
            return [await self._prepared(query, lambda: self.ask(query, ()))]
        await self.begin()
        words = {*map(_word, statements)}
        try:
            if len(statements) == 1 and words <= _ROWS:
                return [await self.ask(query, (), is_cached=False)]
            if _nothing.fullmatch(query):  # asyncpg fails on the answer, and the pool asks this
                await self.real.execute("select")
                return [_EMPTY]
            if not words & _ROWS or re.search(r"\bbegin\s+atomic\b", query, re.IGNORECASE):
                return [_Result((), await self.real.execute(query), None, [])]
            if self.real.is_in_transaction() or words & _CONTROL:
                return [found for one in statements for found in await self.written(one, is_constant=False)]
            async with self.real.transaction():
                return [found for one in statements for found in await self.written(one, is_constant=False)]
        finally:
            if words & _CHANGES:
                self.forget()

    async def ask(self, query: str, params: Sequence[Any], is_cached: bool = True) -> _Result:
        real = self.real
        if not real.is_in_transaction():
            if self.is_pooled:
                async with real.transaction():
                    return await self.ask(query, params, is_cached)
            if not is_cached:
                # with a name: behind a pooler, the one without could be replaced by that of another client
                statement = await real._get_statement(query, None, use_cache=False, named=True)
                real._stmts_to_close.add(statement)  # with the next one
                return await self._answer(statement, params, is_cached)
        return await self._answer(await real._get_statement(query, None, use_cache=is_cached), params, is_cached)

    async def _answer(self, statement: Any, params: Sequence[Any], is_cached: bool) -> _Result:
        rows, status, _ = await self.real._protocol.bind_execute(statement, params, "", 0, True, None)
        described = self._described.get(statement)
        if described is None:
            described = self._describe(statement)
            if is_cached:
                _remember(self._described, statement, described)
        columns, loads = described
        if columns is None and rows:
            columns = []  # `select` alone gives a row, of nothing
        return _Result(rows, status.decode() if status else "", columns, loads)

    def _describe(self, statement: Any) -> tuple[list[Column] | None, list[Any]]:
        columns = [Column(one.name, one.type.oid) for one in statement._get_attributes()]
        for column in columns:
            known = self.adapters.types.get(column.type_code)
            column.type_display = known.get_type_display(column.type_code, -1) if known else str(column.type_code)
        loads: list[Any] = []
        tx = Transformer(self)
        for index, column in enumerate(columns):
            is_local = column.type_code == _TIMESTAMPTZ and self.timezone is not UTC
            if column.type_code not in _NATIVE or is_local:
                loads.append((index, _from_text(tx.get_loader(column.type_code, Format.TEXT).load)))
        return columns or None, loads


def _from_text(load: Callable[[Any], Any]) -> Callable[[str], Any]:
    return lambda text: load(text.encode())


class Cursor:
    lastrowid = None
    arraysize = 1
    name: str | None = None

    def __init__(self, connection: Connection, is_typed: bool = False) -> None:
        self.connection = connection
        self.is_typed = is_typed
        self.closed = False
        self._asked: tuple[Any, Any] | None = None
        self._show([_EMPTY])

    def _show(self, results: list[_Result]) -> None:
        self._results = results
        self._result = results[0]
        self._at = 0

    @property
    def adapters(self) -> AdaptersMap:
        return self.connection.adapters

    @property
    def _query(self) -> Any:
        """For `connection.queries`."""
        return SimpleNamespace(query=self.connection.literal(*self._asked).encode()) if self._asked else None

    @property
    def description(self) -> list[Column] | None:
        return self._result.columns

    @property
    def rowcount(self) -> int:
        return self._result.affected()

    @property
    def rownumber(self) -> int:
        return self._at

    @property
    def statusmessage(self) -> str:
        return self._result.status

    def _run(self, query: Any, params: Any, is_typed: bool) -> list[_Result]:
        if self.closed:
            raise psycopg.InterfaceError("the cursor is closed")
        connection = self.connection
        with _errors:
            if is_typed and params is not None and type(query) is str and type(params) in (tuple, list):
                return [wait(connection.bound(query, params))]
            return wait(connection.written(connection.literal(query, params), is_constant=not params))

    @bridged
    def execute(self, query: Any, params: Any = None) -> "Cursor":
        self._show([_EMPTY])
        self._asked = query, params
        self._show(self._run(query, params, self.is_typed))
        return self

    @bridged
    def executemany(self, query: Any, params_seq: Any) -> None:
        total = 0
        for params in params_seq:
            # prepared once: the types are only in the way in SQL which is not for data
            [result, *_] = self._run(query, params, type(query) is str and _word(query) in _ROWS)
            total += max(result.affected(), 0)
        self._show([_Result((), f"MANY {total}", None, [])])

    def nextset(self) -> bool | None:
        if len(self._results) < 2:
            return None
        self._show(self._results[1:])
        return True

    def _read(self, size: int | None) -> list[tuple[Any, ...]]:
        if self._result.columns is None and not self._result.rows:
            raise psycopg.ProgrammingError("the last operation didn't produce records")
        found = self._result.read(self._at, None if size is None else self._at + size)
        self._at += len(found)
        return found

    def fetchone(self) -> tuple[Any, ...] | None:
        found = self._read(1)
        return found[0] if found else None

    def fetchmany(self, size: int = 0) -> list[tuple[Any, ...]]:
        return self._read(size or self.arraysize)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self._read(None)

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        while (row := self.fetchone()) is not None:
            yield row

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True
        self._show([_EMPTY])

    def callproc(self, name: Any, args: Any = None) -> Any:
        mixin: Any = base.CursorMixin
        return mixin.callproc(self, name, args)

    def copy(self, statement: Any, params: Any = None) -> "_Copy":
        return _Copy(self.connection, self.connection.literal(statement, params))


class Stream(Streaming, Cursor):
    """The same as psycopg with a name: the server keeps the rows, even without a transaction."""

    itersize = 100

    def __init__(self, wrapper: Any, name: str) -> None:
        super().__init__(wrapper.connection)
        self.name = name
        self.quoted = sql.Identifier(name).as_string(None)
        self.is_open = False
        self.start(wrapper)

    @bridged
    def execute(self, query: Any, params: Any = None) -> "Stream":
        hold = "WITH" if self.connection.autocommit else "WITHOUT"
        written = self.connection.literal(query, params)
        self._run(f"DECLARE {self.quoted} NO SCROLL CURSOR {hold} HOLD FOR {written}", None, False)
        self.is_open = True
        return self

    @bridged
    def _read(self, size: int | None) -> list[tuple[Any, ...]]:
        with _errors:
            count = "ALL" if size is None else size
            found = wait(self.connection.ask(f"FETCH FORWARD {count} FROM {self.quoted}", (), is_cached=False))
        self._show([found])
        return [*found.read(0, None)]

    def __iter__(self) -> Iterator[tuple[Any, ...]]:
        while rows := self._read(self.itersize):
            yield from rows

    def close_for_good(self) -> None:
        real = self.connection.real
        if self.is_open and not self.wrapper.is_broken and not real.is_closed():
            self.is_open = False
            with _errors:
                # one in a transaction that failed is gone
                if self.connection.info.transaction_status == TransactionStatus.IDLE or self.wrapper.is_usable():
                    wait(real.execute(f"CLOSE {self.quoted}"))
        Cursor.close(self)


class _Copy:
    """`with cursor.copy(...)`, whose data is in memory: psycopg writes and reads the rows."""

    def __init__(self, connection: Connection, statement: str) -> None:
        self.connection = connection
        self.statement = statement
        self.formatter = TextFormatter(Transformer(connection))
        self.is_in = re.search(r"\bfrom\s+stdin\b", statement, re.IGNORECASE) is not None
        self.data: list[Any] = []
        self.has_types = False

    @bridged
    def __enter__(self) -> Self:
        with _errors:
            wait(self.connection.begin())
            if not self.is_in:
                wait(self.connection.real._protocol.copy_out(self.statement, self._keep, None))
        # a part has several rows
        self.lines = iter(b"".join(self.data).splitlines(keepends=True)) if not self.is_in else iter(())
        return self

    async def _keep(self, data: Any) -> None:
        self.data.append(bytes(data))

    @bridged
    def __exit__(self, kind: object, error: object, _: object) -> None:
        if not self.is_in:
            return
        self.data.append(self.formatter.end())
        with _errors:
            if kind is None:
                wait(self.connection.real._protocol.copy_in(self.statement, self._given(), None, None, None, None))

    async def _given(self) -> AsyncIterator[bytes]:
        for data in self.data:
            yield bytes(data)

    def write(self, data: Any) -> None:
        self.data.append(self.formatter.write(data))

    def write_row(self, row: Any) -> None:
        self.data.append(self.formatter.write_row(row))

    def set_types(self, types: Any) -> None:
        registry = self.connection.adapters.types
        oids = [kind if isinstance(kind, int) else registry.get_oid(kind) for kind in types]
        if self.is_in:
            self.formatter.transformer.set_dumper_types(oids, Format.TEXT)
        else:
            self.formatter.transformer.set_loader_types(oids, Format.TEXT)
            self.has_types = True

    def read(self) -> bytes:
        return next(self.lines, b"")

    def read_row(self) -> Any:
        line = self.read()
        if not line:
            return None
        if not self.has_types:
            self.set_types(["text"] * (line.count(b"\t") + 1))
        return _parse_row_text(line, self.formatter.transformer)

    def rows(self) -> Iterator[Any]:
        while (row := self.read_row()) is not None:
            yield row

    def __iter__(self) -> Iterator[bytes]:
        return self.lines


class Dialect(PGDialectAsync_psycopg):
    """For the pool, which closes connections and checks them."""

    def do_terminate(self, dbapi_connection: Any) -> None:
        dbapi_connection.terminate()


def connect(params: dict[str, Any], session: str, is_pooled: bool) -> Connection:
    query = {name: params[name] for name in _SSL if name in params}
    settings = {name: str(params[name]) for name in _SETTINGS if name in params}
    given = {
        "host": params.get("host"),
        "port": params.get("port"),
        "user": params.get("user"),
        "password": params.get("password"),
        "database": params["dbname"],
        "passfile": params.get("passfile"),
        "timeout": float(params["connect_timeout"]) if params.get("connect_timeout") else None,
    }
    try:
        with _errors:
            real = wait(
                asyncpg.connect(
                    f"postgresql://?{urlencode(query)}",
                    **{name: value for name, value in given.items() if value is not None or name == "timeout"},
                    server_settings={"TimeZone": session, **settings},
                    connection_class=_Real,
                    statement_cache_size=0 if is_pooled else 100,
                )
            )
    except psycopg.OperationalError:
        raise
    except psycopg.Error as error:  # as psycopg: whatever the server refuses, a database that is not there...
        raise psycopg.OperationalError(f"connection failed: {error}") from error
    return Connection(real, params["context"].adapters, is_pooled)
