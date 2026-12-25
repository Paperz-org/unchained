"""Make your own `Header(...)`: a marker that reads something from the request."""

from copy import copy
from inspect import Parameter
from types import UnionType
from typing import Any, Self, Union, get_args, get_origin

import pydantic
from ninja.errors import ValidationError


class BaseCustom:
    """
    Subclass it with a `__call__`, which asks for what it needs like any dependency:

        class Session(BaseCustom):
            source = "session"

            def __call__(self, request: Request) -> Any:
                if self.param_name in request.session:
                    return self.build(request.session[self.param_name])
                return self.missing()

        def view(cart: Annotated[list[int], Session()]): ...
    """

    #: where the value comes from, in the errors
    source = "dependency"

    #: the name of the parameter, unless `__init__` chose another
    param_name: str | None = None
    #: its type, without the `| None`
    annotation_type: Any = str
    #: its default, if it has one
    default: Any = None
    required = True

    def __init__(self, *, use_cache: bool = True) -> None:
        self.use_cache = use_cache

    # any arguments: each subclass asks for its own
    __call__: Any

    def configured_for(self, param: Parameter, kind: Any) -> Self:
        """A copy for this parameter: `Token = Annotated[str, Session()]` can be used by several."""
        bound = copy(self)
        bound.param_name = self.param_name or param.name
        some = [arg for arg in get_args(kind) if arg is not type(None)]
        bound.annotation_type = some[0] if get_origin(kind) in (Union, UnionType) and len(some) == 1 else kind
        if param.default is not Parameter.empty and param.default is not self:
            bound.default = param.default
        return bound

    def build(self, value: object) -> Any:
        """The value as the type of the parameter, or a 422."""
        try:
            return pydantic.TypeAdapter(self.annotation_type).validate_python(value)
        except pydantic.ValidationError as error:
            raise ValidationError(
                [
                    {"type": e["type"], "loc": [self.source, self.param_name, *e["loc"]], "msg": e["msg"]}
                    for e in error.errors()
                ]
            ) from error

    def missing(self) -> Any:
        """What to give when the request has nothing: the default, or None if not `required`, or a 422."""
        if self.default is None and self.required:
            raise ValidationError([{"type": "missing", "loc": [self.source, self.param_name], "msg": "Field required"}])
        return self.default
