"""
Dependency injection for ninja views.

ninja learns everything about a view from its signature. `injectable` shows it one flat
signature, made of what the view *and* its dependencies read from the request: ninja
parses, validates and documents all of it, then the dependencies are called with it.
"""

import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from functools import cache, wraps
from inspect import Parameter
from typing import Annotated, Any, NamedTuple, TypeVar, get_args, get_origin

from asgiref.sync import sync_to_async
from django.db.models import QuerySet, prefetch_related_objects
from django.db.models.query import RawQuerySet
from django.http import HttpRequest
from ninja import Status
from ninja.errors import ConfigError

from . import _structs as structs
from ._answers import views as answers
from .asyncdb import run_sync
from .custom import BaseCustom
from .request import as_request

Call = Callable[..., Any]
View = TypeVar("View", bound=Call)

#: Types whose parameters are filled without `Depends`: the app, its state, its settings.
automatic: dict[type, Call] = {}

#: What `unchained.testing.override` replaces.
overrides: dict[Call, Call] = {}


@dataclass(frozen=True)
class Dependency:
    call: Call
    use_cache: bool = True


def _missing() -> None:
    """Stands for `Depends()`: the dependency is the annotated type itself."""


def Depends(call: Call = _missing, *, use_cache: bool = True) -> Any:
    """
    Fill a parameter with the result of `call`, once per request unless `use_cache` is off.

    `call` declares what it needs like a view does: the request, parameters, a body, other
    dependencies. If it yields, what follows the `yield` runs after the view.
    """
    return Dependency(call, use_cache)


class Needs(NamedTuple):
    """What a view or a dependency asks for, by parameter name."""

    injected: dict[str, Dependency]
    requests: list[str]
    parsed: dict[str, Parameter]


@cache
def _needs(call: Call) -> Needs:
    needs = Needs({}, [], {})
    for name, param in inspect.signature(call, eval_str=True).parameters.items():
        kind = get_args(param.annotation)[0] if get_origin(param.annotation) is Annotated else param.annotation
        marks = (*getattr(param.annotation, "__metadata__", ()), param.default)
        dependency = next((mark for mark in marks if isinstance(mark, Dependency)), None)
        custom = next((mark for mark in marks if isinstance(mark, BaseCustom)), None)
        plain = get_origin(kind) or kind  # `Unchained[State, Settings]` is an Unchained
        known = [call for base, call in automatic.items() if isinstance(plain, type) and issubclass(plain, base)]
        if dependency:
            needs.injected[name] = replace(dependency, call=kind) if dependency.call is _missing else dependency
        elif custom:
            needs.injected[name] = Dependency(custom.configured_for(param, kind), custom.use_cache)
        elif known:
            needs.injected[name] = Dependency(known[0])
        elif name == "request" or (isinstance(kind, type) and issubclass(kind, HttpRequest)):
            needs.requests.append(name)
        elif param.kind not in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD):
            needs.parsed[name] = param.replace(kind=Parameter.KEYWORD_ONLY)
    return needs


def _tree(call: Call) -> Generator[Call]:
    yield call
    for dependency in _needs(call).injected.values():
        yield from _tree(dependency.call)


@cache
def _is(check: Callable[[Any], bool], call: Any) -> bool:
    """`check`, for functions and for objects with a `__call__`."""
    return check(call) or (not inspect.isclass(call) and check(call.__call__))


def _is_async(call: Call) -> bool:
    return _is(inspect.iscoroutinefunction, call) or _is(inspect.isasyncgenfunction, call)


@asynccontextmanager
async def _in_thread(call: Call, arguments: dict[str, Any]) -> AsyncGenerator[Any]:
    """A sync generator as an async context, run where Django allows its ORM."""
    context = contextmanager(call)(**arguments)
    value = await sync_to_async(context.__enter__)()
    try:
        yield value
    except BaseException as error:
        if not await sync_to_async(context.__exit__)(type(error), error, error.__traceback__):
            raise
    else:
        await sync_to_async(context.__exit__)(None, None, None)


def as_async_context(call: Call, arguments: dict[str, Any]) -> Any:
    return asynccontextmanager(call)(**arguments) if _is_async(call) else _in_thread(call, arguments)


@dataclass
class _Asked:
    """
    A request being answered.

    Not closures that call each other: those are a cycle, which keeps every request in
    memory until the garbage collector runs.
    """

    view: Call
    request: HttpRequest
    parsed: dict[str, Any]
    results: dict[Call, Any] = field(default_factory=dict)

    def given(self, needs: Needs) -> dict[str, Any]:
        given = {name: self.parsed[name] for name in needs.parsed if name in self.parsed}
        return given | dict.fromkeys(needs.requests, as_request(self.request)) if needs.requests else given

    def arguments(self, call: Call, stack: ExitStack) -> dict[str, Any]:
        needs = _needs(call)
        return self.given(needs) | {name: self.solve(need, stack) for name, need in needs.injected.items()}

    def solve(self, need: Dependency, stack: ExitStack) -> Any:
        if need.use_cache and need.call in self.results:
            return self.results[need.call]
        call = overrides.get(need.call, need.call)
        if _is_async(call):
            raise ConfigError(
                f"{call} is async, but {self.view} and its dependencies are not: override with a sync function"
            )
        given = self.arguments(call, stack)
        if _is(inspect.isgeneratorfunction, call):
            result = stack.enter_context(contextmanager(call)(**given))
        else:
            result = call(**given)
        return self.results.setdefault(need.call, result) if need.use_cache else result

    async def aarguments(self, call: Call, stack: AsyncExitStack) -> dict[str, Any]:
        needs = _needs(call)
        return self.given(needs) | {name: await self.asolve(need, stack) for name, need in needs.injected.items()}

    async def asolve(self, need: Dependency, stack: AsyncExitStack) -> Any:
        if need.use_cache and need.call in self.results:
            return self.results[need.call]
        call = overrides.get(need.call, need.call)
        given = await self.aarguments(call, stack)
        if _is(inspect.isgeneratorfunction, call) or _is(inspect.isasyncgenfunction, call):
            result = await stack.enter_async_context(as_async_context(call, given))
        elif call in automatic.values():
            result = call(**given)  # only reads an attribute: no need for a thread
        else:
            result = await _acall(call, given)
        return self.results.setdefault(need.call, result) if need.use_cache else result


@contextmanager
def _resolved(view: Call, request: HttpRequest, parsed: dict[str, Any]) -> Generator[dict[str, Any]]:
    """The arguments of `view`; its dependencies are closed on the way out."""
    with ExitStack() as stack:
        yield _Asked(view, request, parsed).arguments(view, stack)


@asynccontextmanager
async def _aresolved(view: Call, request: HttpRequest, parsed: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
    """`_resolved` when something is async; what is not runs in Django's sync thread."""
    async with AsyncExitStack() as stack:
        yield await _Asked(view, request, parsed).aarguments(view, stack)


def _acall(call: Call, arguments: dict[str, Any]) -> Awaitable[Any]:
    result: Awaitable[Any] = (call if _is_async(call) else sync_to_async(call))(**arguments)
    return result


def _read(result: Any, declared: answers.Declared, is_paginated: bool) -> Any:
    result = answers.completed(result, declared)
    if is_paginated:  # only a page is read
        return result
    # one object alone asks as often either way
    if (wanted := answers.lacking(result, declared)) and len(wanted[0]) > 1:
        prefetch_related_objects(*wanted)
    return answers.rows(result, plan) if (plan := answers.plan(result, declared)) else result


def _unread(result: Any) -> list[Any]:
    """The lists that a view returns, to be read: ninja would do it where Django forbids it."""
    if isinstance(result, Status):
        result = result.value
    every = result.values() if type(result) is dict else (result,)
    return [found for found in every if isinstance(found, (QuerySet, RawQuerySet))]


def injectable(view: Call, is_paginated: bool = False, declared: answers.Declared | None = None) -> Call:
    """
    The view as ninja calls it: `view(request, **everything parsed from the request)`.

    `declared` is what it answers. That of a page is known later: `paginate` comes first.
    """
    if hasattr(view, "_injected"):
        known: dict[Any, Any] = vars(view)["_declared"]
        known.update(declared or {})
        return view
    declared = {} if declared is None else declared

    parsed: dict[str, Parameter] = {}
    for call in _tree(view):
        for name, param in _needs(call).parsed.items():
            if parsed.setdefault(name, param) != param:
                raise ConfigError(
                    f"{view}: the parameter {name!r} is declared in two different ways, `{parsed[name]}` and `{param}`"
                )

    injected = bool(_needs(view).injected)
    # ninja looks at the kind of function it gets
    wrapper: Call
    if inspect.isasyncgenfunction(view):

        async def astream(request: HttpRequest, **values: Any) -> AsyncGenerator[Any]:
            async with _aresolved(view, request, values) as arguments, aclosing(view(**arguments)) as items:
                async for item in items:
                    yield item

        wrapper = astream
    elif inspect.isgeneratorfunction(view):
        if any(map(_is_async, _tree(view))):
            raise ConfigError(f"{view}: a view that yields has to be async to use async dependencies")

        def stream(request: HttpRequest, **values: Any) -> Generator[Any]:
            with _resolved(view, request, values) as arguments:
                yield from view(**arguments)

        wrapper = stream
    elif any(map(_is_async, _tree(view))):

        async def answered(arguments: dict[str, Any]) -> Any:
            result = await _acall(view, arguments)
            result = answers.completed(result, declared)
            if is_paginated:  # only a page is read
                return result
            if wanted := answers.lacking(result, declared):
                await run_sync(prefetch_related_objects, *wanted)
            if plan := answers.plan(result, declared):
                return await run_sync(answers.rows, result, plan)
            for found in _unread(result):
                await run_sync(bool, found)
            return result

        async def aanswer(request: HttpRequest, **values: Any) -> Any:
            asked = _Asked(view, request, values)
            if not injected:
                return await answered(asked.given(_needs(view)))
            async with AsyncExitStack() as stack:
                return await answered(await asked.aarguments(view, stack))
            raise RuntimeError(f"A dependency of {view} hid an error: it has to raise after its `yield`")

        wrapper = aanswer
    else:

        def answer(request: HttpRequest, **values: Any) -> Any:
            if not injected:
                return _read(view(**_Asked(view, request, values).given(_needs(view))), declared, is_paginated)
            with _resolved(view, request, values) as arguments:
                return _read(view(**arguments), declared, is_paginated)
            raise RuntimeError(f"A dependency of {view} hid an error: it has to raise after its `yield`")

        wrapper = answer
    wraps(view)(wrapper)

    request = Parameter("request", Parameter.POSITIONAL_OR_KEYWORD)
    returned = inspect.signature(view, eval_str=True).return_annotation
    vars(wrapper).update(
        _injected=True,
        _declared=declared,
        __signature__=inspect.Signature(
            [request, *map(structs.parameter, parsed.values())], return_annotation=returned
        ),
    )
    return wrapper
