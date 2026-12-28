"""
The line of the access log for each request, made in one go.

uvicorn copies the record twice, and works out again the same few levels and statuses.
"""

import logging
from functools import cache
from types import SimpleNamespace
from typing import Any

from uvicorn._ansi import style
from uvicorn.logging import AccessFormatter

_uvicorn: Any = AccessFormatter.formatMessage
_USUAL = {
    name: getattr(AccessFormatter, name)
    for name in ("get_status_code", "color_level_name", "status_code_colours", "level_name_colors")
}


@cache
def _is_usual(kind: Any) -> bool:
    return all(getattr(kind, name) is usual for name, usual in _USUAL.items())


@cache
def _plain() -> dict[bool, Any]:
    """A formatter with colors and one without, for what does not depend on the format."""
    return {uses: AccessFormatter(use_colors=uses) for uses in (False, True)}


@cache
def _status(code: int, uses_colors: bool) -> str:
    return str(_plain()[uses_colors].get_status_code(code))


@cache
def _level(name: str, number: int, uses_colors: bool) -> str:
    shown = _plain()[uses_colors].color_level_name(name, number) if uses_colors else name
    return f"{shown}:{' ' * (8 - len(name))}"


def _format(self: Any, record: logging.LogRecord) -> str:
    given: Any = record.args
    usual: Any = _is_usual  # its argument is a class, which mypy finds not hashable
    if not usual(type(self)) or "color_message" in vars(record):
        return str(_uvicorn(self, record))
    client, method, path, version, code = given
    line, colors = f"{method} {path} HTTP/{version}", bool(self.use_colors)
    values = {
        **vars(record),
        "client_addr": client,
        "request_line": style(line, bold=True) if colors else line,
        "status_code": _status(int(code), colors),
        "levelprefix": _level(record.levelname, record.levelno, colors),
    }
    made: Any = SimpleNamespace(**values)
    return logging.Formatter.formatMessage(self, made)


def apply() -> None:
    formatter: Any = AccessFormatter
    formatter.formatMessage = _format
