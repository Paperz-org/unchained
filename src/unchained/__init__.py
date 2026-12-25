"""Django's engine, FastAPI's interface: one file is enough."""

from typing import TYPE_CHECKING, Any

from ._settings import lent

with lent():
    from django.http import HttpRequest as Request
    from ninja import (
        Body,
        Cookie,
        Field,
        File,
        FilterSchema,
        Form,
        Header,
        ModelSchema,
        Path,
        Query,
        Schema,
        Status,
        UploadedFile,
    )
    from ninja.errors import HttpError

    from .context import AppDependency, BaseState, SettingsDependency, StateDependency
    from .injection import Depends
    from .routing import API, Router, paginate
    from .settings import UnchainedSettings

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
    "AppDependency",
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
    "Request",
    "Router",
    "Schema",
    "SettingsDependency",
    "StateDependency",
    "Status",
    "Unchained",
    "UnchainedSettings",
    "UploadedFile",
    "paginate",
]
