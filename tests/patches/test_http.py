"""Headers as Django has them, while each is worked out once."""

import asyncio
from io import BytesIO
from typing import Any

import pytest
from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.http.response import BadHeaderError, ResponseHeaders

from unchained._patches.django import http as http_patch

pytestmark = pytest.mark.patches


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
    ("", ""),
]


def as_django(header: tuple[Any, Any]) -> Any:
    """What it is kept as, or its error, by each of the two; asked twice, for what is remembered."""
    found = []
    for setter in (http_patch._set, http_patch._set_header, http_patch._set_header):
        headers: Any = ResponseHeaders({})
        try:
            setter(headers, *header)
        except (UnicodeError, BadHeaderError) as error:
            found.append((type(error), str(error)))
        else:
            found.append(headers._store)
    assert found[0] == found[1] == found[2]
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


class Cut(ASGIHandler):
    chunk_size = 4

    def __init__(self) -> None:
        pass


class Reversed(Cut):
    @classmethod
    def chunk_bytes(cls, data: Any) -> Any:
        yield data[::-1], True


@pytest.mark.parametrize("handler", [Cut, Reversed])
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
    ],
)
@pytest.mark.filterwarnings("ignore:StreamingHttpResponse must consume")
def test_an_answer_is_sent_as_django_does(make: Any, handler: Any) -> None:
    def sent(send_response: Any) -> list[Any]:
        messages: list[Any] = []

        async def send(message: Any) -> None:
            messages.append(message)

        asyncio.run(send_response(handler(), make(), send))
        return messages

    assert sent(http_patch._send_response) == sent(http_patch._send)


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
def test_a_request_is_the_one_django_makes(headers: Any) -> None:
    scope = {"type": "http", "path": "/a", "method": "get", "query_string": b"a=1", "headers": headers}
    found = []
    for make in (http_patch._request, http_patch._made):
        request = object.__new__(ASGIRequest)
        make(request, scope, BytesIO())
        assert request.scope is scope
        kept = {name: value for name, value in vars(request).items() if name not in ("scope", "_stream")}
        found.append((kept, dict(request.headers), request.COOKIES, request.encoding))
    assert found[0] == found[1]
