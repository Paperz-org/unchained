"""Headers as Django has them, while each is worked out once."""

import asyncio
import gc
from io import BytesIO
from typing import Any

import pytest
from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.http import request as django_request
from django.http.response import BadHeaderError, HttpResponseBase, ResponseHeaders

from unchained._patches.django import http as http_patch

pytestmark = pytest.mark.patches


SCOPE = {"type": "http", "path": "/a", "method": "get", "query_string": b"a=1"}


def request_with(headers: Any) -> ASGIRequest:
    return ASGIRequest({**SCOPE, "headers": headers}, BytesIO())


HEADERS: list[tuple[Any, Any]] = [
    ("Content-Type", "text/plain"),
    ("X-Names", "Café"),
    ("X-Other", "日本"),
    ("X-Long", "a" * 300),
    ("X-Number", 12),
    (b"X-Bytes", b"caf\xe9"),
    ("é", "a"),
    ("X-Lines", "a\nb"),
    ("X-Lines", "é日\r"),
    ("X\n", "a"),
    ("X-Tab", "a\tb"),
    ("X-Zero", "a\0b"),
    ("X-Delete", "\x7f"),
    ("", ""),
]


def as_django(header: tuple[Any, Any]) -> Any:
    """What it is kept as, or its error, by each of the two."""
    found = []
    for convert in (http_patch._convert, http_patch._converted):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ResponseHeaders, "_convert_to_charset", convert)
            headers: Any = ResponseHeaders({})
            try:
                headers[header[0]] = header[1]
            except (UnicodeError, BadHeaderError) as error:
                found.append((type(error), str(error)))
            else:
                found.append(headers._store)
    assert found[0] == found[1]
    return found[0]


@pytest.mark.parametrize("header", HEADERS)
def test_a_header_is_kept_as_django_does(header: tuple[Any, Any]) -> None:
    as_django(header)


def test_headers_are_read_in_any_case() -> None:
    headers = HttpResponse(headers={"X-One": "1"}).headers
    assert "x-ONE" in headers
    assert "X-Two" not in headers
    assert (headers.get("x-one"), headers.get("x-two"), headers.get("x-two", "2")) == ("1", None, "2")
    headers["x-one"] = "3"
    assert dict(headers) == {"x-one": "3", "Content-Type": "text/html; charset=utf-8"}
    del headers["X-ONE"]
    assert "x-one" not in headers


def test_headers_with_a_conversion_of_their_own() -> None:
    class Loud(ResponseHeaders):
        def _convert_to_charset(self, value: Any, charset: Any, mime_encode: Any = False) -> Any:
            return f"{value}!"

    headers: Any = Loud({"X-One": "1"})
    assert dict(headers) == {"X-One!": "1!"}


gone: list[int] = []


class Text(str):
    """That tells when it leaves the memory."""

    def __del__(self) -> None:
        gone.append(len(self))


class Name(bytes):
    def __del__(self) -> None:
        gone.append(len(self))


@pytest.mark.parametrize(
    "ask",
    [
        lambda: django_request.split_domain_port(Text("a" * 10_000)),
        lambda: HttpResponse(content_type=Text("a" * 10_000)).charset,
        lambda: request_with([(Name(b"a" * 10_000), b"1")]),
    ],
)
def test_large_texts_of_clients_are_not_kept(ask: Any) -> None:
    gone.clear()
    ask()
    gc.collect()
    assert gone == [10_000]


class Own(HttpResponse):
    def items(self) -> Any:
        return [("X-Own", b"1")]


def with_cookies() -> HttpResponse:
    response = HttpResponse("a", headers={"X-Long": "b" * 500, "x-names": "é"})
    response.set_cookie("one", "a b", max_age=3, httponly=True)
    response.set_cookie("two", "é")
    return response


def with_a_dictionary() -> HttpResponse:
    response = HttpResponse("a")
    vars(response)["headers"] = {"X-One": "1"}
    return response


def with_items_of_its_own() -> HttpResponse:
    response = HttpResponse("a")
    vars(response)["items"] = lambda: [("X-Own", "1")]
    return response


def with_headers_of_its_own() -> HttpResponse:
    class Hidden(ResponseHeaders):
        def __iter__(self) -> Any:
            return iter(["X-One"])

    response = HttpResponse("a")
    vars(response)["headers"] = Hidden({"X-One": "1", "X-Two": "2"})
    return response


class Cut(ASGIHandler):
    chunk_size = 4

    def __init__(self) -> None:
        pass


def sent(send_response: Any, handler: Any, response: Any) -> list[Any]:
    messages: list[Any] = []

    async def send(message: Any) -> None:
        messages.append(message)

    asyncio.run(send_response(handler, response, send))
    return messages


class Reversed(Cut):
    @classmethod
    def chunk_bytes(cls, data: Any) -> Any:
        yield data[::-1], True


class Static(Cut):
    @staticmethod
    def chunk_bytes(data: Any) -> Any:
        yield data.upper(), True


class Instance(Cut):
    def __init__(self) -> None:
        vars(self)["chunk_bytes"] = lambda data: [(b"1", False), (b"2", True)]


@pytest.mark.parametrize("handler", [Cut, Reversed, Static, Instance])
@pytest.mark.parametrize(
    "make",
    [
        lambda: HttpResponse("abcd"),
        lambda: HttpResponse("abcde"),
        lambda: HttpResponse(status=204),
        lambda: JsonResponse({}),
        lambda: StreamingHttpResponse(iter([b"ab", b"cdefg"])),
        lambda: Own("a"),
        with_cookies,
        with_a_dictionary,
        with_items_of_its_own,
        with_headers_of_its_own,
    ],
)
@pytest.mark.filterwarnings("ignore:StreamingHttpResponse must consume")
def test_an_answer_is_sent_as_django_does(make: Any, handler: Any) -> None:
    assert sent(http_patch._send_response, handler(), make()) == sent(http_patch._send, handler(), make())


@pytest.mark.parametrize(
    ("kind", "name"), [(HttpResponseBase, "items"), (ResponseHeaders, "__iter__"), (ASGIHandler, "chunk_bytes")]
)
def test_what_is_replaced_later_is_used(monkeypatch: pytest.MonkeyPatch, kind: type, name: str) -> None:
    assert len(sent(http_patch._send_response, Cut(), HttpResponse("a"))) == 2  # what is known of the classes is kept
    used = []
    before = getattr(kind, name)

    def counted(*args: Any) -> Any:
        used.append(name)
        return before(*args)

    monkeypatch.setattr(kind, name, staticmethod(counted) if name == "chunk_bytes" else counted)
    assert len(sent(http_patch._send_response, Cut(), HttpResponse("a"))) == 2
    assert used


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"host", b"a"), (b"x-one", b"caf\xe9"), (b"content-length", b"2")],
        [(b"content-type", b"text/plain; charset=latin-1"), (b"accept", b"*/*")],
        [(b"content-type", b"text/plain; charset=nothing")],
        [(b"x-one", b"1"), (b"x-two", b"2"), (b"x-one", b"3")],
        [(b"x_one", b"1"), (b"x-one", b"2")],
        [(b"cookie", b"a=1; "), (b"x-one", b"2"), (b"cookie", b"b=2;")],
        [(b"Cookie", b"a=1; "), (b"X-One", b"1"), (b"Content-Type", b"a/b")],
        [(b"x-" + b"a" * 200, b"1")],
    ],
)
@pytest.mark.parametrize("given", [list, tuple, iter])
def test_a_request_is_the_one_django_makes(headers: Any, given: Any) -> None:
    found = []
    for make in (http_patch._request, http_patch._made):
        scope = {**SCOPE, "headers": given(headers)}
        request = object.__new__(ASGIRequest)
        make(request, scope, BytesIO())
        assert request.scope is scope
        kept = {name: value for name, value in vars(request).items() if name not in ("scope", "_stream")}
        found.append((kept, dict(request.headers), request.COOKIES, request.encoding))
    assert found[0] == found[1]


def test_many_headers_with_the_same_name_or_not() -> None:
    headers = [(f"x-{n % 700}".encode(), str(n).encode()) for n in range(1000)]
    assert request_with(headers).META["HTTP_X_1"] == "1,701"
