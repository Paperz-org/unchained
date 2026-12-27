"""Django's engine, FastAPI's interface: one file is enough."""

from typing import TYPE_CHECKING, Any

from ._settings import lent, without_tests

with lent(), without_tests():
    from ninja import Field, FilterSchema, ModelSchema, Schema, Status, UploadedFile
    from ninja.errors import HttpError, ValidationError

    from . import _patches
    from .asyncdb import atomic, run_sync
    from .context import BaseState
    from .injection import Depends
    from .params import Body, Cookie, File, Form, Header, Path, Query, QueryParams
    from .request import Request
    from .routing import API, Router, paginate
    from .settings import UnchainedSettings

    _patches.apply(*_patches.OPTIONAL)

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
    "BaseState",
    "Body",
    "Cookie",
    "Depends",
    "Field",
    "File",
    "FilterSchema",
    "Form",
    "Header",
    "HttpError",
    "ModelSchema",
    "Path",
    "Query",
    "QueryParams",
    "Request",
    "Router",
    "Schema",
    "Status",
    "Unchained",
    "UnchainedSettings",
    "UploadedFile",
    "ValidationError",
    "atomic",
    "paginate",
    "run_sync",
]
