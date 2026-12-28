"""
Dependency injection for ninja views.

ninja learns everything about a view from its signature. `injectable` shows it one flat
signature, made of what the view *and* its dependencies read from the request: ninja
parses, validates and documents all of it, then the dependencies are called with it.
"""

import inspect
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import AsyncExitStack, ExitStack, aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache, partial, wraps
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


@lru_cache(maxsize=1024)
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


@lru_cache(maxsize=1024)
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


class Step(NamedTuple):
    """A dependency, or the view: what is called, and where each of its arguments comes from."""

    call: Call
    parsed: tuple[str, ...]
    requests: tuple[str, ...]
    #: the place of the step that makes each
    injected: tuple[tuple[str, int], ...]
    is_async: bool = False
    #: `call` gives a context, to close after the view
    opens: bool = False
    #: only reads an attribute: no need for a thread
    is_automatic: bool = False


class Group(NamedTuple):
    """Steps that run without going back to the event loop: sync ones, in Django's sync thread, or a single other."""

    steps: tuple[Step, ...]
    in_thread: bool
    opens: bool


class Plan(NamedTuple):
    """All that a view asks for, in the order it is called."""

    view: Step
    steps: tuple[Step, ...]
    groups: tuple[Group, ...]
    opens: bool
    reads_request: bool


def _step(call: Call, needs: Needs, injected: list[tuple[str, int]], **kind: bool) -> Step:
    return Step(call, tuple(needs.parsed), tuple(needs.requests), tuple(injected), **kind)


def _grouped(steps: list[Step]) -> Generator[Group]:
    together: list[Step] = []
    for step in steps:
        # an automatic one follows the others in the thread, but needs none by itself
        if not step.is_async and (together or not step.is_automatic):
            together.append(step)
            continue
        if together:
            yield Group(tuple(together), True, any(one.opens for one in together))
            together = []
        yield Group((step,), False, step.opens)
    if together:
        yield Group(tuple(together), True, any(one.opens for one in together))


def _planned(view: Call) -> Plan:
    """The steps of a view, with what `overrides` has now."""
    steps: list[Step] = []
    places: dict[Call, int] = {}

    def places_of(needs: Needs) -> list[tuple[str, int]]:
        return [(name, place(need)) for name, need in needs.injected.items()]

    def place(need: Dependency) -> int:
        if need.use_cache and need.call in places:
            return places[need.call]
        call = overrides.get(need.call, need.call)
        needs, is_async = _needs(call), _is_async(call)
        opens = _is(inspect.isgeneratorfunction, call) or _is(inspect.isasyncgenfunction, call)
        injected = places_of(needs)
        called: Call = (asynccontextmanager if is_async else contextmanager)(call) if opens else call
        is_automatic = not opens and call in automatic.values()
        steps.append(_step(called, needs, injected, is_async=is_async, opens=opens, is_automatic=is_automatic))
        if need.use_cache:
            places[need.call] = len(steps) - 1
        return len(steps) - 1

    needs = _needs(view)
    last = _step(view, needs, places_of(needs))
    return Plan(
        last,
        tuple(steps),
        tuple(_grouped(steps)),
        any(step.opens for step in steps),
        any(step.requests for step in (*steps, last)),
    )


def _arguments(step: Step, request: Any, parsed: dict[str, Any], results: list[Any]) -> dict[str, Any]:
    given = {name: parsed[name] for name in step.parsed if name in parsed}
    for name in step.requests:
        given[name] = request
    for name, place in step.injected:
        given[name] = results[place]
    return given


def _run(steps: tuple[Step, ...], request: Any, parsed: dict[str, Any], results: list[Any], stack: Any) -> None:
    """Add the results of sync steps. `stack` is for those that open something."""
    for step in steps:
        result = step.call(**_arguments(step, request, parsed, results))
        results.append(stack.enter_context(result) if step.opens else result)


_run_in_thread = sync_to_async(_run)


async def _close_in_thread(stack: ExitStack, *error: Any) -> bool:
    return bool(await sync_to_async(stack.__exit__)(*error))


def _solved(plan: Plan, request: HttpRequest, parsed: dict[str, Any], stack: ExitStack | None = None) -> dict[str, Any]:
    """The arguments of the view."""
    asked = as_request(request) if plan.reads_request else request
    results: list[Any] = []
    _run(plan.steps, asked, parsed, results, stack)
    return _arguments(plan.view, asked, parsed, results)


async def _asolved(plan: Plan, request: HttpRequest, parsed: dict[str, Any], stack: Any = None) -> dict[str, Any]:
    asked = as_request(request) if plan.reads_request else request
    results: list[Any] = []
    for steps, in_thread, opens in plan.groups:
        if in_thread:
            inner = ExitStack() if opens else None
            if inner is not None:  # before they run: what is open is closed if a later one fails
                stack.push_async_exit(partial(_close_in_thread, inner))
            await _run_in_thread(steps, asked, parsed, results, inner)
            continue
        (step,) = steps
        result = step.call(**_arguments(step, asked, parsed, results))
        if opens:
            result = await stack.enter_async_context(result)
        elif step.is_async:
            result = await result
        results.append(result)
    return _arguments(plan.view, asked, parsed, results)


@contextmanager
def _resolved(plan: Plan, request: HttpRequest, parsed: dict[str, Any]) -> Generator[dict[str, Any]]:
    """The arguments of the view; its dependencies are closed on the way out."""
    with ExitStack() as stack:
        yield _solved(plan, request, parsed, stack)


@asynccontextmanager
async def _aresolved(plan: Plan, request: HttpRequest, parsed: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
    """`_resolved` when something is async; what is not runs in Django's sync thread."""
    async with AsyncExitStack() as stack:
        yield await _asolved(plan, request, parsed, stack)


def _acall(call: Call, arguments: dict[str, Any]) -> Awaitable[Any]:
    result: Awaitable[Any] = (call if _is_async(call) else sync_to_async(call))(**arguments)
    return result


def _read(result: Any, declared: answers.Declared, is_paginated: bool) -> Any:
    result = answers.completed(result, declared)
    if is_paginated:  # only a page is read
        return answers.paged(result, declared)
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
        if getattr(view, "__globals__", {}).get("__name__") != "ninja.pagination":
            known[answers.PAGE] = None  # a decorator of the user sees the page, on this route at least
        known.setdefault(answers.PAGE, known.get(None))
        return view
    declared = {} if declared is None else declared

    parsed: dict[str, Parameter] = {}
    for call in _tree(view):
        for name, param in _needs(call).parsed.items():
            if parsed.setdefault(name, param) != param:
                raise ConfigError(
                    f"{view}: the parameter {name!r} is declared in two different ways, `{parsed[name]}` and `{param}`"
                )

    usual = _planned(view)

    def now() -> Plan:
        """The plan of a request: a new one for a test that overrides something."""
        return _planned(view) if overrides else usual

    def only_sync() -> Plan:
        plan = now()
        if plan is not usual and (wrong := next((step.call for step in plan.steps if step.is_async), None)):
            wrong = getattr(wrong, "__wrapped__", wrong)
            raise ConfigError(
                f"{wrong} is async, but {view} and its dependencies are not: override with a sync function"
            )
        return plan

    # ninja looks at the kind of function it gets
    wrapper: Call
    if inspect.isasyncgenfunction(view):

        async def astream(request: HttpRequest, **values: Any) -> AsyncGenerator[Any]:
            async with _aresolved(now(), request, values) as arguments, aclosing(view(**arguments)) as items:
                async for item in items:
                    yield item

        wrapper = astream
    elif inspect.isgeneratorfunction(view):
        if any(map(_is_async, _tree(view))):
            raise ConfigError(f"{view}: a view that yields has to be async to use async dependencies")

        def stream(request: HttpRequest, **values: Any) -> Generator[Any]:
            with _resolved(only_sync(), request, values) as arguments:
                yield from view(**arguments)

        wrapper = stream
    elif any(map(_is_async, _tree(view))):

        async def answered(arguments: dict[str, Any]) -> Any:
            result = await _acall(view, arguments)
            result = answers.completed(result, declared)
            if is_paginated:  # only a page is read
                return answers.paged(result, declared)
            if wanted := answers.lacking(result, declared):
                await run_sync(prefetch_related_objects, *wanted)
            if plan := answers.plan(result, declared):
                return await run_sync(answers.rows, result, plan)
            for found in _unread(result):
                await run_sync(bool, found)
            return result

        async def aanswer(request: HttpRequest, **values: Any) -> Any:
            plan = now()
            if not plan.opens:
                return await answered(await _asolved(plan, request, values))
            async with AsyncExitStack() as stack:
                return await answered(await _asolved(plan, request, values, stack))
            raise RuntimeError(f"A dependency of {view} hid an error: it has to raise after its `yield`")

        wrapper = aanswer
    else:

        def answer(request: HttpRequest, **values: Any) -> Any:
            plan = only_sync()
            if not plan.opens:
                return _read(view(**_solved(plan, request, values)), declared, is_paginated)
            with _resolved(plan, request, values) as arguments:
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
