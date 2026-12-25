"""Where a parameter comes from: `token: Annotated[str, Header("X-Token")]`."""

from typing import TYPE_CHECKING, Any

from ninja.params import functions

if TYPE_CHECKING:  # ninja only declares `Query[int]` to type checkers
    from ninja.params.functions import Body, Cookie, File, Form, Path, Query
else:
    from ninja import Body, Cookie, File, Form, Path, Query


def _default(required: bool, default: Any) -> Any:
    return default if required or default is not ... else None


def Header(name: str | None = None, *, required: bool = True, default: Any = ..., **options: Any) -> Any:
    """A header, called like the parameter unless `name` is given.

    When it is missing: the `default`, or None if it is not `required`."""
    return functions.Header(_default(required, default), alias=name, **options)


def QueryParams(name: str | None = None, *, required: bool = True, default: Any = ..., **options: Any) -> Any:
    """A query parameter, or all of them when the type is a schema."""
    return functions.Query(_default(required, default), alias=name, **options)


__all__ = ["Body", "Cookie", "File", "Form", "Header", "Path", "Query", "QueryParams"]
