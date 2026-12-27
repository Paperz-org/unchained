"""
Headers, charsets and hosts: the few texts that come with each request, worked out once.

A header of a response is checked once with its name, and keeps its bytes. The names that clients send become those of
`META` once. Django does all of it again for each header of each request.
"""

from functools import cache, lru_cache
from types import SimpleNamespace
from typing import Any

from django.core.handlers import asgi
from django.core.handlers.asgi import ASGIHandler, ASGIRequest
from django.http import HttpResponse, QueryDict
from django.http import request as django_request
from django.http import response as django_response
from django.http.response import HttpResponseBase, ResponseHeaders
from django.utils.datastructures import MultiValueDict

_set: Any = ResponseHeaders.__setitem__


@lru_cache(1024)
def _checked(name: str, value: str) -> tuple[str, tuple[str, str]]:
    """What a header is kept as: its name in lower case, then both as they are sent."""
    headers: Any = ResponseHeaders({})
    _set(headers, name, value)
    [kept] = headers._store.items()
    return kept  # type: ignore[no-any-return]


def _set_header(self: Any, name: Any, value: Any) -> None:
    if type(name) is str and type(value) is str and len(name) + len(value) < 200:
        key, self._store[key] = _checked(name, value)
    else:
        _set(self, name, value)


def _has_header(self: Any, name: Any) -> bool:
    """`Mapping` tries to read it, and makes an error of each that is missing."""
    return name.lower() in self._store


def _get_header(self: Any, name: Any, default: Any = None) -> Any:
    found = self._store.get(name.lower())
    return default if found is None else found[1]


@lru_cache(1024)
def _encoded(name: str, value: str) -> tuple[bytes, bytes]:
    return name.encode("ascii"), value.encode("latin1")


@cache
def _is_usual(handler: Any, response: Any) -> bool:
    """Whether a response is sent as Django does it."""
    return (
        issubclass(response, HttpResponse)
        and response.items is HttpResponseBase.items
        and handler.chunk_bytes.__func__ is vars(ASGIHandler)["chunk_bytes"].__func__
    )


_send: Any = ASGIHandler.send_response


async def _send_response(self: Any, response: Any, send: Any) -> None:
    """An answer that is not cut in pieces takes two messages, made from the headers as they are kept."""
    usual: Any = _is_usual  # its arguments are classes, which mypy finds not hashable
    headers: Any = response.headers
    if (
        not usual(type(self), type(response))
        or type(headers) is not ResponseHeaders
        or response.streaming
        or len(content := response.content) > self.chunk_size
    ):
        await _send(self, response, send)
        return
    found = [_encoded(*pair) if len(pair[1]) < 200 else _encoded.__wrapped__(*pair) for pair in headers._store.values()]
    for cookie in response.cookies.values():
        found.append((b"Set-Cookie", cookie.output(header="").encode("ascii").strip()))
    await send({"type": "http.response.start", "status": response.status_code, "headers": found})
    await send({"type": "http.response.body", "body": content, "more_body": False})


@lru_cache(1024)
def _place(name: bytes) -> str | None:
    """Where `META` has a header, or None where Django does more than to copy it."""
    text = name.decode("latin1")
    if "_" in text or text.lower() == "cookie":
        return None
    place = text.upper().replace("-", "_")
    return place if text in ("content-length", "content-type") else f"HTTP_{place}"


_request: Any = ASGIRequest.__init__


def _made(self: Any, scope: Any, body_file: Any) -> None:
    """Django's, given only the headers that it does not just copy: cookies, and what is sent twice."""
    found: dict[str, str] = {}
    left = []
    for header in scope.get("headers", ()):
        name, value = header
        place = _place(name) if len(name) < 100 else None
        if place is None:
            left.append(header)
        elif place in found:
            return _request(self, scope, body_file)  # type: ignore[no-any-return]
        else:
            found[place] = value.decode("latin1")
    _request(self, {**scope, "headers": left}, body_file)
    self.scope = scope
    self.META.update(found)
    if "CONTENT_TYPE" in found:
        self._set_content_type_params(self.META)
    return None


_appendlist: Any = QueryDict.appendlist


def _append(self: Any, key: Any, value: Any) -> None:
    """Django's, without what it does for bytes and for classes that change its other methods."""
    if type(key) is str and type(value) is str and type(self) is QueryDict and self._mutable:
        lists: Any = MultiValueDict
        if key in self:
            lists._getlist(self, key).append(value)
        else:
            lists.setlist(self, key, [value])
    else:
        _appendlist(self, key, value)


def apply() -> None:
    headers: Any = ResponseHeaders
    headers.__setitem__, headers.__contains__, headers.get = _set_header, _has_header, _get_header
    handler: Any = asgi.ASGIHandler
    handler.send_response = _send_response
    request: Any = asgi.ASGIRequest
    request.__init__ = _made
    # Django searches the charset of a response in its content type each time it is asked
    responses: Any = django_response
    responses._charset_from_content_type_re = SimpleNamespace(
        search=lru_cache(256)(responses._charset_from_content_type_re.search)
    )
    hosts: Any = django_request
    hosts.split_domain_port = lru_cache(256)(hosts.split_domain_port)
    query: Any = QueryDict
    query.appendlist = _append
