"""The request, as views and dependencies get it."""

from functools import cache
from typing import Any

from django.http import HttpRequest, QueryDict


class Request(HttpRequest):
    """Django's request, with a name for what is after the `?`."""

    def query_params(self) -> QueryDict:
        """The query parameters, whatever the method: Django calls them `GET`."""
        return self.GET


@cache
def _class_for(kind: Any) -> type[HttpRequest]:
    # still a WSGIRequest or an ASGIRequest for the rest of Django
    return type("Request", (Request, kind), {})


def as_request(request: HttpRequest) -> HttpRequest:
    if isinstance(request, HttpRequest) and not isinstance(request, Request):
        kind: Any = type(request)
        request.__class__ = _class_for(kind)
    return request
