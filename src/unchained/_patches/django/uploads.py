"""
Forms with files, cut in one go when the whole body is in memory.

Django (5.2 to 6.1): `Parser.__iter__` reads any body as a stream, for those too large for the memory. It takes and
gives back small pieces to find where each part ends. `parse_header_parameters` reads the header of a part as that of an
email, which may have comments, encodings or be in several pieces.

Why change it: 1000 fields take 16 milliseconds, against 3 here. The server answers nothing else meanwhile.

How: the separators are searched in the whole body, and a header that has only plain parameters is read with one
regular expression. The limits, the errors and the upload handlers stay Django's, and so does a body on the disk.

What it changes: a part always ends at its separator. When Django skips a large part, such as a file without a usable
name, it reads what follows its first 64 kB as other parts, so a file could add fields to the form. And the body is copied
once if it was written piece by piece: it takes twice its size, up to `FILE_UPLOAD_MAX_MEMORY_SIZE`, for that time.
"""

import re
from collections.abc import Iterator
from io import BytesIO
from tempfile import SpooledTemporaryFile
from typing import Any

from django.http import HttpRequest, multipartparser
from django.http import request as requests
from django.http.multipartparser import ChunkIter, Parser

from ..own import replace

_cut: Any = Parser.__iter__
_django: Any = multipartparser
_parameters: Any = _django.parse_header_parameters

_WORD = r"[A-Za-z0-9!#$&^_.+/-]+"
_PARAMETER = rf'; ?([A-Za-z-]+)=(?:"([^"\\\x00-\x1f\x7f-\U0010ffff]*)"|({_WORD}))'
_is_usual = re.compile(f"((?:[A-Za-z-]+: )?{_WORD})((?:{_PARAMETER})+)").fullmatch
_read = re.compile(_PARAMETER).findall
#: Django refuses the longest ones
_LONGEST = 1000


def _header(line: Any, *args: Any, **options: Any) -> Any:
    """
    `parse_header_parameters`, which makes an email message to read one header.

    Here `form-data; name="file"; filename="tea.txt"`, with the name of the header before it or not, is read with a
    regular expression. Django reads any that has something else, such as an encoding or a quote in a name.
    """
    usual = _is_usual(line) if line and len(line) < _LONGEST and not args and not options else None
    if usual is None:
        return _parameters(line, *args, **options)
    return usual[1].lower(), {name.lower(): quoted or word for name, quoted, word in _read(usual[2])}


class _Part:
    """What Django asks of a stream, for a part of a body."""

    def __init__(self, body: bytes, start: int, end: int, chunk_size: int) -> None:
        self.body, self.position, self.end, self.chunk_size = body, start, end, chunk_size

    def read(self, size: int | None = None) -> bytes:
        start = self.position
        self.position = self.end if size is None else min(start + size, self.end)
        return self.body[start : self.position]

    def unget(self, given_back: bytes) -> None:
        self.position -= len(given_back)

    def __iter__(self) -> Iterator[bytes]:
        while self.position < self.end:
            yield self.read(self.chunk_size)


def _in_memory(source: Any) -> bool:
    if isinstance(source, HttpRequest):
        source = getattr(source, "_stream", None)
    return type(source) is BytesIO or (type(source) is SpooledTemporaryFile and not vars(source)["_rolled"])


def _parts(body: bytes, separator: bytes, chunk_size: int) -> Iterator[_Part]:
    start, size = 0, len(body)
    while start < size:
        found = body.find(separator, start)
        end = size if found < 0 else found
        after = size if found < 0 else found + len(separator)
        if found >= 0:  # the end of the line before it is not in the part
            if end > start and body[end - 1] == 10:
                end -= 1
            if end > start and body[end - 1] == 13:
                end -= 1
        yield _Part(body, start, end, chunk_size)
        start = after


def _iter(self: Any) -> Iterator[Any]:
    """
    `Parser.__iter__`, which gives the parts of a form, each read from the stream until a separator.

    Here the body is read at once when it is in memory already, and each part is a place in it. See the module.
    """
    chunks = self._stream._producer
    if type(chunks) is not ChunkIter or not _in_memory(chunks.flo):
        yield from _cut(self)
        return
    for part in _parts(chunks.flo.read(), self._separator, chunks.chunk_size):
        yield _django.parse_boundary_stream(part, _django.MAX_TOTAL_HEADER_SIZE)


def apply() -> None:
    replace(Parser, "__iter__", _iter)
    replace(multipartparser, "parse_header_parameters", _header)
    replace(requests, "parse_header_parameters", _header)
