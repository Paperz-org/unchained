"""Where a parameter comes from: `token: Annotated[str, Header("X-Token")]`."""

from typing import TYPE_CHECKING, Any

from ninja.params import functions

if TYPE_CHECKING:  # ninja only declares `Query[int]` to type checkers
    from ninja.params.functions import Body, Cookie, File, Form, Path, Query
else:
    from ninja import Body, Cookie, File, Form, Path, Query


def Header(name: str | None = None, *, required: bool = True, **options: Any) -> Any:
    """A header, called like the parameter unless `name` is given. None if missing and not `required`."""
    return functions.Header(... if required else None, alias=name, **options)


def QueryParams(name: str | None = None, *, required: bool = True, **options: Any) -> Any:
    """A query parameter, or all of them when the type is a schema."""
    return functions.Query(... if required else None, alias=name, **options)


__all__ = ["Body", "Cookie", "File", "Form", "Header", "Path", "Query", "QueryParams"]
