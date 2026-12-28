"""ninja's API and Router, with injection and FastAPI's conventions."""

import inspect
import re
from collections.abc import Callable, Iterable, Sequence
from copy import copy, deepcopy
from dataclasses import fields, is_dataclass
from functools import cache
from http.cookies import SimpleCookie
from typing import Any, TypedDict, Unpack

import ninja
from django.db.models import Model, QuerySet
from django.http import HttpRequest, HttpResponse
from django.http.response import HttpResponseBase, ResponseHeaders
from django.utils.text import slugify
from django.utils.translation import get_language
from ninja.constants import NOT_SET, NOT_SET_TYPE
from ninja.openapi.schema import OpenAPISchema
from ninja.renderers import JSONRenderer
from ninja.responses import NinjaJSONEncoder
from ninja.throttling import BaseThrottle
from pydantic_core import to_json, to_jsonable_python

from . import _patches
from . import _structs as structs
from ._answers import views as answers
from .docs import UnchainedSwagger
from .injection import Call, View, injectable


class Options(TypedDict, total=False):
    """What a route accepts: ninja's options, and `status_code`."""

    response: Any
    status_code: int
    auth: Any
    throttle: BaseThrottle | list[BaseThrottle] | NOT_SET_TYPE
    tags: list[str] | None
    summary: str | None
    description: str | None
    operation_id: str | None
    deprecated: bool | None
    by_alias: bool | None
    exclude_unset: bool | None
    exclude_defaults: bool | None
    exclude_none: bool | None
    url_name: str | None
    include_in_schema: bool
    openapi_extra: dict[str, Any] | None


def _returned(view: Call) -> Any:
    """The return annotation, when it describes a response."""
    returned = inspect.signature(view, eval_str=True).return_annotation
    is_response = isinstance(returned, type) and issubclass(returned, HttpResponseBase)
    return NOT_SET if is_response or returned in (inspect.Signature.empty, Any) else returned


class Routes:
    """`@app.get(...)` and friends, the same on an app, an API and a router."""

    @property
    def _target(self) -> "API | Router":
        raise NotImplementedError

    def _route(self, method: str, path: str, options: Options) -> Callable[[View], View]:
        def register(view: View) -> View:
            kept: dict[str, Any] = {**options}
            if status_code := kept.pop("status_code", None):
                response = kept.get("response", _returned(view))
                kept["response"] = {status_code: Any if response is NOT_SET else response}
            self._target.api_operation([method], path, **kept)(view)
            return view

        return register

    def get(self, path: str, **options: Unpack[Options]) -> Callable[[View], View]:
        return self._route("GET", path, options)

    def post(self, path: str, **options: Unpack[Options]) -> Callable[[View], View]:
        return self._route("POST", path, options)

    def put(self, path: str, **options: Unpack[Options]) -> Callable[[View], View]:
        return self._route("PUT", path, options)

    def patch(self, path: str, **options: Unpack[Options]) -> Callable[[View], View]:
        return self._route("PATCH", path, options)

    def delete(self, path: str, **options: Unpack[Options]) -> Callable[[View], View]:
        return self._route("DELETE", path, options)

    def include_router(self, router: ninja.Router | str, prefix: str = "", **options: Any) -> None:
        """Add a router, given as an object or as a path such as `"shop.api.router"`."""
        self._target.add_router(prefix, router, **options)

    def crud(
        self,
        model: type[Model],
        path: str | None = None,
        *,
        operations: str = "CRUD",
        exclude: Iterable[str] = (),
        queryset: QuerySet[Any] | Callable[..., QuerySet[Any]] | None = None,
        create_schema: type[ninja.Schema] | None = None,
        read_schema: type[ninja.Schema] | None = None,
        update_schema: type[ninja.Schema] | None = None,
        filter_schema: type[ninja.FilterSchema] | None = None,
        auth: Any = NOT_SET,
        tags: Sequence[str] | None = None,
    ) -> None:
        """
        Add the endpoints to create, read, update and delete a model.

        `exclude` hides fields everywhere. `queryset` limits what can be reached; given as a
        dependency, it can do so per request (`def mine(user: Me): return user.posts.all()`).
        """
        from .crud import crud_router

        path = path or f"/{slugify(str(model._meta.verbose_name_plural))}"
        router = crud_router(
            model,
            name="_".join(re.findall(r"\w+", path)) or str(model._meta.model_name),
            operations=operations,
            exclude=exclude,
            queryset=queryset,
            create_schema=create_schema,
            read_schema=read_schema,
            update_schema=update_schema,
            filter_schema=filter_schema,
        )
        labels = [str(model._meta.verbose_name)] if tags is None else [*tags]
        self._target.add_router(path, router, auth=auth, tags=labels)


class Router(Routes, ninja.Router):
    """ninja's router. Every route goes through `add_api_operation`, however it is declared."""

    @property
    def _target(self) -> "Router":
        return self

    def add_api_operation(self, path: str, methods: list[str], view_func: Call, **options: Any) -> None:
        if options.get("response", NOT_SET) is NOT_SET:
            options["response"] = _returned(view_func)
        options["response"] = structs.response(options["response"], options)
        declared = answers.declared(options["response"])
        super().add_api_operation(path, methods, injectable(view_func, declared=declared), **options)


class Encoder(NinjaJSONEncoder):
    """ninja's, and what pydantic writes too: dataclasses, sets and bytes."""

    def default(self, o: Any) -> Any:
        if isinstance(o, set | frozenset):
            return [*o]
        if isinstance(o, bytes | bytearray):
            return o.decode()
        if is_dataclass(o) and not isinstance(o, type):
            return {field.name: getattr(o, field.name) for field in fields(o)}
        return super().default(o)


_encoder = Encoder()


class Renderer(JSONRenderer):
    """
    JSON written by pydantic, unless a class of one's own has an encoder or options for `json`. Takes the place of
    `JSONRenderer` of ninja (1.8), which calls `json.dumps`: Python code runs for each value that `json` does not know.

    The text has no spaces after `:` and `,`, characters are not escaped, and NaN is `null`.

    Its text is UTF-8, which has no place for half of a pair of surrogates (`"\\ud800"`). JSON can hold one in its
    escaped form, so a client can send it: writing it back is an error, as in FastAPI.
    """

    encoder_class = Encoder

    def render(self, request: HttpRequest, data: Any, *, response_status: int) -> Any:
        if self.json_dumps_params or self.encoder_class is not Encoder:
            return super().render(request, data, response_status=response_status)
        return to_json(data, by_alias=False, inf_nan_mode="null", fallback=_encoder.default)


def plain(value: Any) -> Any:
    """
    The same value with only what JSON has, for what another writer does not know: as `Renderer` writes it.

    That writer asks again with what it gets. So a value that is plain already is an error, and not a loop: msgspec
    knows `None` and `True`, but not as the keys of a dictionary.
    """
    made = to_jsonable_python(value, by_alias=False, inf_nan_mode="null", fallback=_encoder.default)
    if made is value:
        raise TypeError(f"{value!r} cannot be the key of a dictionary")
    return made


#: The functions that write JSON as unchained does; `unchained.renderers` adds its own
OURS: set[Any] = {Renderer.render}


@cache
def _empty(content_type: str) -> dict[str, Any] | None:
    """What an empty response holds, unless this version of Django keeps something unknown in it."""
    state = {**vars(HttpResponse("", content_type=content_type))}
    others = [value for name, value in state.items() if name not in _OF_ONE]
    return state if _OF_ONE <= state.keys() and all(isinstance(one, str | bool | None) for one in others) else None


_OF_ONE = {"headers", "cookies", "_resource_closers", "_container"}


class API(Routes, ninja.NinjaAPI):
    """ninja's API: `API(title=..., version=..., auth=...)`."""

    def __init__(self, **options: Any) -> None:
        options.setdefault("default_router", Router())
        options.setdefault("docs", UnchainedSwagger())
        options.setdefault("renderer", Renderer())
        #: how the routes were described, for each prefix and language
        self._described: dict[Any, OpenAPISchema] = {}
        super().__init__(**options)

    @property
    def _target(self) -> "API":
        return self

    def get_openapi_schema(self, *, path_prefix: Any = None, path_params: Any = None) -> OpenAPISchema:
        """ninja's, which takes as long as hundreds of requests, made once: routes no longer change after it."""
        prefix = self.get_root_path(path_params or {}) if path_prefix is None else path_prefix
        known = self._described
        if len(known) > 16:  # the prefix may come from the address
            known.clear()
        key = prefix, get_language()
        if (described := known.get(key)) is None:
            described = known[key] = super().get_openapi_schema(path_prefix=prefix)
        schema = copy(described)
        schema.update(deepcopy({**schema}))  # it is for the one who asks, who may change it
        return schema

    def create_temporal_response(self, request: HttpRequest) -> HttpResponse:
        """ninja's: an empty response for each request, copied instead of made again."""
        content_type = self.get_content_type()
        state = _empty(content_type)
        if state is None:
            return HttpResponse("", content_type=content_type)
        response = object.__new__(HttpResponse)
        headers: Any = object.__new__(ResponseHeaders)
        headers._store = {**state["headers"]._store}
        vars(response).update(state, headers=headers, cookies=SimpleCookie(), _resource_closers=[], _container=[b""])
        return response


def paginate(view_or_class: Any = None, **options: Any) -> Any:
    """ninja's `@paginate`, for a view with dependencies. Goes under `@app.get(...)`."""
    # imported late: ninja fixes the page sizes when this module is imported
    from ninja import pagination

    _patches.apply(_patches.PAGINATION)
    ninja_paginate = pagination.paginate

    if inspect.isfunction(view_or_class):
        return ninja_paginate(injectable(view_or_class, is_paginated=True))

    def decorate(view: Call) -> Any:
        given = () if view_or_class is None else (view_or_class,)
        return ninja_paginate(*given, **options)(injectable(view, is_paginated=True))

    return decorate
