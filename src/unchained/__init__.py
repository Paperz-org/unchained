"""Django's engine, FastAPI's interface: django-ninja and nanodjango, joined."""

from typing import TYPE_CHECKING, Any

from ._settings import lent

with lent():
    from django.http import HttpRequest as Request
    from ninja import Body, Cookie, Field, File, Form, Header, ModelSchema, Path, Query, Schema, Status, UploadedFile
    from ninja.errors import HttpError

    from .injection import Depends
    from .lifespan import State
    from .routing import API, Router, paginate

if TYPE_CHECKING:
    from .app import Unchained


def __getattr__(name: str) -> Any:
    # nanodjango is only for single files: a regular project never imports it
    if name == "Unchained":
        from .app import Unchained

        return Unchained
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "API",
    "Body",
    "Cookie",
    "Depends",
    "Field",
    "File",
    "Form",
    "Header",
    "HttpError",
    "ModelSchema",
    "Path",
    "Query",
    "Request",
    "Router",
    "Schema",
    "State",
    "Status",
    "Unchained",
    "UploadedFile",
    "paginate",
]
