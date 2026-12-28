"""
The line of the access log for each request, written by uvicorn from records that are cheap to copy.

uvicorn: `AccessFormatter.formatMessage` copies the record, then `ColourizedFormatter.formatMessage` copies the copy.

Why change it: `copy.copy` takes an object apart to make another one, which is most of the time of a line.

How: the record is copied once here, then uvicorn's own code is run on that copy, which gives itself when it is copied
again. Its colors, its levels, and the formatters that inherit from it do what they do without this.

What it changes: nothing in the lines. A record of another class than `logging.LogRecord` is left as it is.
"""

import logging
from typing import Any, Self

from uvicorn.logging import AccessFormatter

from .own import replace

_uvicorn: Any = AccessFormatter.formatMessage


class _Record(logging.LogRecord):
    """A copy of a record that no one else has: it can be changed without another copy."""

    def __init__(self, record: logging.LogRecord) -> None:
        vars(self).update(vars(record))

    def __copy__(self) -> Self:
        return self


def _format(self: Any, record: logging.LogRecord) -> Any:
    """
    `AccessFormatter.formatMessage`, on a record that was already copied: see the module.
    """
    return _uvicorn(self, _Record(record) if type(record) is logging.LogRecord else record)


def apply() -> None:
    replace(AccessFormatter, "formatMessage", _format, "uvicorn")
