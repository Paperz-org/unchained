"""The request, as views and dependencies get it."""

import json
from functools import cache
from typing import Any

from django.http import HttpRequest, QueryDict
from ninja.errors import ValidationError


class Request(HttpRequest):
    """Django's request, with FastAPI's names for what is after the `?` and for the body."""

    def query_params(self) -> QueryDict:
        """The query parameters, whatever the method: Django calls them `GET`."""
        return self.GET

    def json(self) -> Any:
        """The body, parsed as JSON. A `Body()` parameter also validates and documents it."""
        try:
            return json.loads(self.body)
        except ValueError as error:
            raise ValidationError(
                [{"type": "json_invalid", "loc": ["body"], "msg": f"Invalid JSON: {error}"}]
            ) from error


@cache
def _class_for(kind: Any) -> type[HttpRequest]:
    # still a WSGIRequest or an ASGIRequest for the rest of Django
    return type("Request", (Request, kind), {})


def as_request(request: HttpRequest) -> HttpRequest:
    if isinstance(request, HttpRequest) and not isinstance(request, Request):
        kind: Any = type(request)
        request.__class__ = _class_for(kind)
    return request
