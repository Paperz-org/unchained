"""Forms cut in memory give what Django gives, whatever they look like."""

import io
import random
from collections.abc import Callable
from tempfile import SpooledTemporaryFile
from typing import Any

import pytest
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.core.files.uploadhandler import (
    FileUploadHandler,
    MemoryFileUploadHandler,
    StopUpload,
    TemporaryFileUploadHandler,
)
from django.http.multipartparser import MultiPartParser, Parser

from unchained._patches.django import uploads as uploads_patch

EDGE = 64 * 1024


def part(headers: str, content: bytes) -> bytes:
    return b"--B\r\n" + headers.encode() + b"\r\n\r\n" + content + b"\r\n"


def field(name: str, content: bytes, more: str = "") -> bytes:
    return part(f'Content-Disposition: form-data; name="{name}"{more}', content)


def file(name: str, content: bytes, filename: str = "a.bin", more: str = "") -> bytes:
    return part(
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\nContent-Type: a/b{more}', content
    )


END = b"--B--\r\n"


class Seen(FileUploadHandler):
    """Tells all that Django tells to a handler, but for the size of the pieces."""

    def __init__(self, stops: bool = False) -> None:
        super().__init__()
        self.told: list[Any] = []
        self.stops = stops

    def new_file(self, *args: Any, **kwargs: Any) -> None:
        self.told += [args, b""]

    def receive_data_chunk(self, raw_data: bytes, start: int) -> bytes:
        assert len(raw_data) <= EDGE
        assert start == len(self.told[-1])
        self.told[-1] += raw_data
        if self.stops:
            raise StopUpload(connection_reset=False)
        return raw_data

    def file_complete(self, file_size: int) -> None:
        self.told.append(file_size)

    def upload_complete(self) -> None:
        self.told.append("complete")

    def upload_interrupted(self) -> None:
        self.told.append("interrupted")


def parsed(body: bytes, stops: bool = False, source: Callable[[bytes], Any] = io.BytesIO) -> Any:
    seen = Seen(stops)
    meta = {"CONTENT_TYPE": "multipart/form-data; boundary=B", "CONTENT_LENGTH": str(len(body))}
    stream = source(body)
    handlers = [seen, MemoryFileUploadHandler(), TemporaryFileUploadHandler()]
    try:
        post, files = MultiPartParser(meta, stream, handlers, "utf-8").parse()
    except Exception as error:  # noqa: BLE001 - the same one is expected
        return type(error), str(error), seen.told
    assert stream.read() == b""
    read = [
        (name, one.name, one.size, one.content_type, one.charset, one.read())
        for name, all in files.lists()
        for one in all
    ]
    return dict(post.lists()), read, seen.told


def same(body: bytes, stops: bool = False) -> Any:
    ours = parsed(body, stops)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Parser, "__iter__", uploads_patch._cut)
        django = parsed(body, stops)
    assert ours == django
    return ours


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"nothing of a form",
        END,
        b"before\r\n" + field("a", b"1") + END + b"after",
        field("a", b"1") + field("a", b"2") + field("b", "é".encode()) + END,
        field("a", b"") + file("f", b"") + END,
        field("a", b"\r\n\r\n") + file("f", b"\r\n") + file("g", b"\n") + file("h", b"\r") + END,
        file("f", b"--A\r\n--") + file("f", b"-" * 100) + END,
        file("f", b"not finished")[:-2],
        field("a", b"not finished")[:-2],
        b"--B\nContent-Disposition: form-data; name=a\n\n1\n--B--\n",
        b"--B\r\nContent-Disposition: form-data; name=a",
        b"--B\r\n\r\nno header\r\n" + field("a", b"1") + END,
        part("X-Other: 1", b"no name") + field("a", b"1") + END,
        part("Content-Disposition: form-data", b"no name") + field("a", b"1") + END,
        part("not a header\r\nContent-Disposition: form-data; name=a", b"1") + END,
        part("X-Long: " + "x" * 2000, b"1") + END,
        file("f", b"small", filename="..") + field("a", b"1") + END,
        file("f", b"small", filename="") + field("a", b"1") + END,
        file("f", b"x", filename="../../é.txt", more="; charset=latin-1") + END,
        file("f", b"aGVs bG8=", more="\r\nContent-Transfer-Encoding: base64") + END,
        file("f", b"aGVsbG8", more="\r\nContent-Transfer-Encoding: base64") + END,
        field("a", b"aGVsbG8=", more="\r\nContent-Transfer-Encoding: base64") + END,
        file("f", b"x", more="\r\nContent-Length: 1") + END,
    ],
)
def test_the_same_form(body: bytes) -> None:
    same(body)


@pytest.mark.parametrize("size", [EDGE - 100, EDGE - 7, EDGE - 1, EDGE, EDGE + 1, 2 * EDGE, 5 * EDGE + 3])
def test_the_same_large_file(size: int) -> None:
    content = random.Random(size).randbytes(size)
    fields, files, _ = same(field("a", b"1") + file("f", content) + field("b", b"2") + END)
    assert fields == {"a": ["1"], "b": ["2"]}
    assert files[0][-1] == content


def test_the_same_with_the_separator_around_the_end_of_a_piece() -> None:
    before = len(file("f", b"")) - 2
    for shift in range(-12, 12):
        same(file("f", b"x" * (EDGE - before + shift)) + field("a", b"1") + END)


def test_the_same_with_anything() -> None:
    chance = random.Random(1)
    pieces = [
        b"--B",
        b"--B--",
        b"\r\n",
        b"\r",
        b"\n",
        b"--",
        b"B",
        b"x",
        b"\r\n\r\n",
        field("a", b"1"),
        file("f", b"2"),
    ]
    for _ in range(3000):
        same(b"".join(chance.choices(pieces, k=chance.randint(1, 12))))


def test_the_same_when_a_handler_stops() -> None:
    same(file("f", b"x" * 10) + field("a", b"1") + END, stops=True)


@pytest.mark.parametrize(
    ("limit", "value", "error"),
    [
        ("DATA_UPLOAD_MAX_NUMBER_FIELDS", 3, TooManyFieldsSent),
        ("DATA_UPLOAD_MAX_NUMBER_FILES", 3, TooManyFilesSent),
        ("DATA_UPLOAD_MAX_MEMORY_SIZE", 20, RequestDataTooBig),
    ],
)
def test_the_same_limits(settings: Any, limit: str, value: int, error: type[Exception]) -> None:
    setattr(settings, limit, value)
    assert same((field("a", b"12") + file("f", b"3")) * 10 + END)[0] is error
    same(field("a", b"1") + file("f", b"3") + END)


def test_a_large_file_without_a_name_is_left_whole() -> None:
    """Django reads what follows its first piece as other parts of the form."""
    inside = b'x\r\nContent-Disposition: form-data; name="inside"\r\n\r\nyes'
    body = file("f", b"x" * EDGE + inside, filename="..") + field("a", b"1") + END
    assert parsed(body)[0] == {"a": ["1"]}


def test_what_is_on_the_disk_is_left_to_django(monkeypatch: pytest.MonkeyPatch) -> None:
    def spooled(size: int) -> Callable[[bytes], Any]:
        def source(body: bytes) -> Any:
            stream = SpooledTemporaryFile(max_size=size)  # noqa: SIM115 - closed with the test
            stream.write(body)
            stream.seek(0)
            return stream

        return source

    used: list[int] = []
    cut = uploads_patch._cut

    def counted(parser: Any) -> Any:
        used.append(1)
        return cut(parser)

    monkeypatch.setattr(uploads_patch, "_cut", counted)
    body = file("f", b"x" * 1000) + END
    assert parsed(body, source=spooled(10_000)) == parsed(body, source=io.BytesIO)
    assert used == []
    assert parsed(body, source=spooled(10)) == parsed(body)
    assert used == [1]


def outcome(read: Callable[[Any], Any], header: Any) -> Any:
    try:
        return read(header)
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        return type(error), str(error)


PIECES = [
    *(
        "form-data",
        "Multipart/Form-Data",
        "text/plain",
        "Content-Disposition: form-data",
        "Content-Type:a/b",
        "a: b: c",
    ),
    *(";", "; ", ";  ", " ", "=", "name", "Name", "filename", "filename*", "name*0", "boundary", "charset"),
    *('"', '"a b"', '"a;b"', '"a=b"', '"<x>"', "<x>", "'", '""', "\\", "%20", "utf-8''x", "\u00e9", "\t", "\n"),
    *("a", "B", "x-y", "_", "/", '"%41"', '"C:\\d\\a.txt"', '"  a "', "0", "==", '"a, b"', "(c)", ","),
]
NAMES = ["name", "Name", "filename", "boundary", "charset", "filename*", "name*0"]


def headers(chosen: random.Random) -> str:
    if chosen.random() < 0.3:
        return "".join(chosen.choices(PIECES, k=chosen.randint(0, 9)))
    parameters = [
        chosen.choice([";", "; "]) + chosen.choice(NAMES) + "=" + "".join(chosen.choices(PIECES[18:], k=1))
        for _ in range(chosen.randint(1, 3))
    ]
    return chosen.choice(PIECES[:6]) + "".join(parameters)


def test_headers_as_django_reads_them() -> None:
    chosen, read_here = random.Random(1), 0
    for _ in range(20_000):
        header = headers(chosen)
        read_here += uploads_patch._is_usual(header) is not None
        assert outcome(uploads_patch._header, header) == outcome(uploads_patch._parameters, header), header
    assert read_here > 1000


@pytest.mark.parametrize("header", ["", None, "a/b", 'form-data; name="' + "a" * 20_000 + '"', "a;" + " b=c;" * 5000])
def test_headers_left_to_django(header: Any) -> None:
    assert outcome(uploads_patch._header, header) == outcome(uploads_patch._parameters, header)


@pytest.mark.parametrize(
    "header",
    [
        "multipart/form-data; boundary=----WebKitFormBoundary7MA4YWxkTrZu0gW",
        "Content-Type: text/plain; charset=UTF-8",
        'Content-Disposition: form-data; name="file"; filename="my tea (1).txt"',
    ],
)
def test_the_headers_of_browsers_are_read_here(header: str) -> None:
    assert uploads_patch._is_usual(header)
    assert uploads_patch._header(header) == uploads_patch._parameters(header)
