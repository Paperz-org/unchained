"""The few texts that come with each request, worked out once: headers, charsets and hosts."""

from functools import lru_cache, partial
from types import SimpleNamespace
from typing import Any

from django.http import QueryDict
from django.http import request as django_request
from django.http import response as django_response
from django.http.response import ResponseHeaders
from django.utils.datastructures import MultiValueDict

_convert: Any = ResponseHeaders._convert_to_charset
_converted = lru_cache(1024)(partial(_convert, None))


def _convert_to_charset(self: Any, value: Any, charset: str, mime_encode: bool = False) -> Any:
    if type(value) is str and len(value) < 100:
        return _converted(value, charset, mime_encode)
    return _convert(self, value, charset, mime_encode)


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
    headers._convert_to_charset = _convert_to_charset
    # Django searches the charset of a response in its content type each time it is asked
    responses: Any = django_response
    responses._charset_from_content_type_re = SimpleNamespace(
        search=lru_cache(256)(responses._charset_from_content_type_re.search)
    )
    hosts: Any = django_request
    hosts.split_domain_port = lru_cache(256)(hosts.split_domain_port)
    query: Any = QueryDict
    query.appendlist = _append
