"""
Headers, charsets and hosts: the few texts that come with each request, read with less work.

Django (5.2 to 6.1) goes through several functions for each header of a request and of an answer, and searches the same
content types and hosts with regular expressions again. Each function below says which one it replaces.

Why change it: each takes under a microsecond, but there are ten to thirty of them in a request.

How: what is usual, such as a header in plain ASCII, is seen at once and needs nothing else. What needs a search or a
conversion, for texts that come again, is kept with `of_texts`: it limits both their number and their size, as clients
choose them. Django's own functions do all the rest.

What it changes: the last hosts, content types and names of headers stay in memory after their request.
"""

from collections import Counter
from typing import Any

from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from django.http import request as django_request
from django.http import response as django_response
from django.http.response import HttpResponseBase, ResponseHeaders

from ..._keeping import of_texts
from ..own import Unchanged, replace

_convert: Any = ResponseHeaders._convert_to_charset
_send: Any = ASGIHandler.send_response
_request: Any = ASGIRequest.__init__

_answers = Unchanged(HttpResponseBase, "items")
_headers = Unchanged(ResponseHeaders, "items", "__iter__", "__getitem__", libraries=("collections",))


def _converted(self: Any, value: Any, charset: Any, mime_encode: Any = False) -> Any:
    """
    `ResponseHeaders._convert_to_charset`, which encodes a name or a value to check it, then looks for new lines.

    An answer has about ten headers, nearly all in plain ASCII. Here a text that is printable ASCII is known to be
    right without that: it has no new line, and is the same in all the charsets of headers.
    """
    if type(value) is str and value.isascii() and value.isprintable():
        return value
    return _convert(self, value, charset, mime_encode)


async def _send_response(self: Any, response: Any, send: Any) -> None:
    """
    `ASGIHandler.send_response`, which finds each header by its name again, and looks at the type of each.

    Here the headers are read where they are kept, already checked. Django sends the streams, the answers with cookies,
    and those whose class or headers do it their own way.
    """
    headers: Any = response.headers
    if response.streaming or response.cookies or not (_answers.of(response) and _headers.of(headers)):
        await _send(self, response, send)
        return
    found = [(name.encode("ascii"), value.encode("latin1")) for name, value in headers._store.values()]
    await send({"type": "http.response.start", "status": response.status_code, "headers": found})
    for piece, is_last in self.chunk_bytes(response.content):
        await send({"type": "http.response.body", "body": piece, "more_body": not is_last})


#: Django reads them itself, or has its own way to join them
_RULED = {"content-length", "content-type", "cookie"}


@of_texts(256, 1000)
def _places(*names: bytes) -> list[str | None]:
    """Where `META` has each header, or None where Django does more than to copy it."""
    texts = [name.decode("latin1") for name in names]
    places = [f"HTTP_{text.upper().replace('-', '_')}" for text in texts]
    times = Counter(places)
    return [
        None if "_" in text or text.lower() in _RULED or times[place] > 1 else place
        for text, place in zip(texts, places, strict=True)
    ]


def _made(self: Any, scope: Any, body_file: Any) -> None:
    """
    `ASGIRequest.__init__`, which decodes and rewrites the name of each header, then joins those sent twice.

    Clients send the same names each time. Here the names of a request are rewritten together, once, and the values
    are copied. Django makes the rest of the request, with the headers it has a rule for and those sent twice.

    These come first in `request.META` and `request.headers`, before those that are copied.
    """
    headers = [*scope.get("headers", ())]  # ASGI allows any iterable, even one that is read once
    copied, others = {}, []
    for place, header in zip(_places(*[name for name, _ in headers]), headers, strict=True):
        if place:
            copied[place] = header[1].decode("latin1")
        else:
            others.append(header)
    _request(self, {**scope, "headers": others}, body_file)
    self.scope = scope
    self.META.update(copied)


class _Charsets:
    """
    The regular expression that finds the charset in a content type, `_charset_from_content_type_re`.

    `HttpResponse.charset` searches it each time it is asked. Here each content type is searched once. The rest of the
    regular expression is Django's.
    """

    def __init__(self, django: Any) -> None:
        self.django = django
        self.search = of_texts()(lambda content_type: django.search(content_type))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.django, name)


def apply() -> None:
    replace(ResponseHeaders, "_convert_to_charset", _converted)
    replace(ASGIHandler, "send_response", _send_response)
    replace(ASGIRequest, "__init__", _made)
    # it reads a host with a regular expression, for each request that checks it
    hosts: Any = django_request
    replace(hosts, "split_domain_port", of_texts()(hosts.split_domain_port))
    responses: Any = django_response
    responses._charset_from_content_type_re = _Charsets(responses._charset_from_content_type_re)
