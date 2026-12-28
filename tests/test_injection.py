import asyncio
import gc
import threading
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from contextvars import ContextVar
from typing import Annotated, Any, cast

import ninja
import pytest
from django.contrib.auth.models import Group
from django.core.handlers.asgi import ASGIRequest
from django.core.handlers.wsgi import WSGIRequest
from django.http import HttpRequest, HttpResponse
from django.test import AsyncRequestFactory, RequestFactory
from ninja.errors import ConfigError
from ninja.streaming import JSONL

from tests.shelf.models import Author
from unchained import (
    API,
    BaseState,
    Depends,
    Field,
    Header,
    Query,
    QueryParams,
    Request,
    Router,
    Schema,
    Status,
    injection,
    paginate,
)
from unchained.dependencies import BaseCustom
from unchained.injection import automatic, injectable
from unchained.testing import TestAsyncClient, TestClient, override


def get(view: Callable[..., Any], url: str = "/", path: str = "/", **options: Any) -> Any:
    """What `view` answers, called through ninja's sync or async machinery."""
    api = API()
    headers = options.pop("headers", {})
    api.get(path, **options)(view)
    router = api.default_router
    if router.path_operations[path].is_async:
        return asyncio.run(TestAsyncClient(api).get(url, headers=headers))
    return TestClient(api).get(url, headers=headers)


def token(request: Request) -> str:
    return request.headers.get("X-Token", "anonymous")


async def atoken(request: Request) -> str:
    return token(request)


def user(token: Annotated[str, Depends(token)]) -> str:
    return f"user:{token}"


# the request


def test_the_request_is_optional() -> None:
    def view() -> str:
        return "here"

    assert get(view).json() == "here"

    # stock ninja always passes it
    api = ninja.NinjaAPI()
    api.get("/")(view)
    with pytest.raises(TypeError):
        TestClient(api).get("/")


def test_the_request_by_name_or_by_type() -> None:
    def by_name(request):  # type: ignore[no-untyped-def]
        return request.path

    def by_type(incoming: HttpRequest) -> str:
        return incoming.path

    assert get(by_name).json() == get(by_type).json() == "/"


def test_the_response_object() -> None:
    def view(response: HttpResponse) -> str:
        response["X-Answer"] = "42"
        return "here"

    assert get(view)["X-Answer"] == "42"


# dependencies


def test_nested_dependencies() -> None:
    def annotated(user: Annotated[str, Depends(user)], q: int = 1) -> list[Any]:
        return [user, q]

    def default(user: str = Depends(user)) -> str:
        return user

    assert get(annotated, "/?q=5", headers={"X-Token": "abc"}).json() == ["user:abc", 5]
    assert get(default).json() == "user:anonymous"


def test_a_dependency_reads_the_request_like_a_view() -> None:
    class Page(Schema):
        size: int = 10

    def item(item_id: int, x_unit: Annotated[str, Header()], page: Annotated[Page, Query()]) -> str:
        return f"{item_id}{x_unit}/{page.size}"

    def view(item: Annotated[str, Depends(item)]) -> str:
        return item

    assert get(view, "/3?size=5", "/{item_id}", headers={"X-Unit": "kg"}).json() == "3kg/5"
    refused = get(view, "/x", "/{item_id}")
    assert refused.status_code == 422
    assert [error["loc"] for error in refused.json()["detail"]] == [["path", "item_id"], ["header", "x_unit"]]


def test_what_dependencies_read_is_documented_and_nothing_else() -> None:
    def page(page: int = 1) -> int:
        return page

    api = API()

    @api.get("/")
    def view(request: Request, current: Annotated[int, Depends(page)], q: str = "") -> None: ...

    parameters = api.get_openapi_schema(path_prefix="")["paths"]["/"]["get"]["parameters"]
    assert {parameter["name"] for parameter in parameters} == {"page", "q"}


def test_a_result_can_have_the_name_of_what_it_is_made_from() -> None:
    def page(page: int = 1) -> int:
        return page * 10

    def view(page: Annotated[int, Depends(page)]) -> int:
        return page

    assert get(view, "/?page=2").json() == 20


@pytest.mark.parametrize("name", ["stack", "nested", "cache_dependencies", "call", "view", "parsed", "values"])
def test_any_parameter_name_is_allowed(name: str) -> None:
    "fast-depends, behind penta, fails on the first three"
    scope: dict[str, Any] = {"Annotated": Annotated, "Depends": Depends, "token": token}
    exec(f"def view({name}: int, token: Annotated[str, Depends(token)]) -> int: return {name}", scope)
    assert get(scope["view"], f"/?{name}=7").json() == 7


def test_two_declarations_of_a_parameter_have_to_agree() -> None:
    def number(q: int) -> int:
        return q

    def same(q: int, number: Annotated[int, Depends(number)]) -> list[int]:
        return [q, number]

    def different(q: str, number: Annotated[int, Depends(number)]) -> None: ...

    assert get(same, "/?q=2").json() == [2, 2]
    with pytest.raises(ConfigError, match="'q' is declared in two different ways"):
        Router().get("/")(different)


def test_a_class_is_a_dependency() -> None:
    class Page:
        def __init__(self, size: int = 10) -> None:
            self.size = size

    def view(page: Annotated[Page, Depends()], same: Annotated[Page, Depends(Page)]) -> list[Any]:
        return [page.size, page is same]

    assert get(view, "/?size=5").json() == [5, True]


def test_an_object_is_a_dependency() -> None:
    class Greeter:
        async def __call__(self, name: str) -> str:
            return f"hello {name}"

    def view(greeting: Annotated[str, Depends(Greeter())]) -> str:
        return greeting

    assert get(view, "/?name=ann").json() == "hello ann"


def test_resolved_once_per_request_unless_told_otherwise() -> None:
    calls: list[int] = []

    def count() -> int:
        calls.append(1)
        return len(calls)

    def view(
        a: Annotated[int, Depends(count)],
        b: Annotated[int, Depends(count)],
        c: Annotated[int, Depends(count, use_cache=False)],
    ) -> list[int]:
        return [a, b, c]

    assert get(view).json() == [1, 1, 2]
    assert get(view).json() == [3, 3, 4]


def test_a_view_can_serve_several_routes() -> None:
    api = API()

    def view(q: int) -> int:
        return q

    api.get("/a")(view)
    api.get("/b")(view)
    assert [TestClient(api).get(f"/{path}?q=1").json() for path in "ab"] == [1, 1]
    assert view(q=3) == 3


# sync and async together


@pytest.mark.parametrize("dependency", [token, atoken])
def test_sync_and_async_mix(dependency: Callable[..., Any]) -> None:
    def view(token: Annotated[str, Depends(dependency)]) -> str:
        return token

    async def aview(token: Annotated[str, Depends(dependency)]) -> str:
        return token

    assert get(view, headers={"X-Token": "a"}).json() == get(aview, headers={"X-Token": "a"}).json() == "a"


@pytest.mark.django_db
def test_a_sync_dependency_shares_the_database_connection_of_an_async_view() -> None:
    Group.objects.create(name="in the transaction of this test")

    def groups() -> int:
        return Group.objects.count()

    async def view(groups: Annotated[int, Depends(groups)]) -> int:
        return groups

    from asgiref.sync import async_to_sync

    api = API()
    api.get("/")(view)
    assert async_to_sync(TestAsyncClient(api).get)("/").json() == 1


@pytest.fixture
def trips(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The names of the dependencies in each trip to the thread."""
    seen: list[list[str]] = []
    run: Any = injection._run_in_thread

    async def spy(steps: Any, *given: Any) -> None:
        seen.append([step.call.__name__ for step in steps])
        await run(steps, *given)

    monkeypatch.setattr(injection, "_run_in_thread", spy)
    return seen


def test_sync_dependencies_that_follow_each_other_share_a_trip(trips: list[list[str]]) -> None:
    current: ContextVar[str] = ContextVar("current", default="")

    def first() -> int:
        current.set("first")
        return threading.get_ident()

    def second(first: Annotated[int, Depends(first)]) -> list[Any]:
        return [first == threading.get_ident() != main, current.get()]

    async def between() -> str:
        return current.get()

    def third() -> str:
        current.set("third")
        return "third"

    async def view(
        second: Annotated[list[Any], Depends(second)],
        between: Annotated[str, Depends(between)],
        third: Annotated[str, Depends(third)],
    ) -> list[Any]:
        return [*second, between, third, current.get()]

    main = threading.get_ident()
    assert get(view).json() == [True, "first", "first", "third", "third"]
    assert trips == [["first", "second"], ["third"]]


# yield


def test_what_is_open_is_closed_when_the_next_one_fails(trips: list[list[str]]) -> None:
    log: list[str] = []

    def fails(_: Annotated[str, Depends(opened(log, "it", False))]) -> None:
        raise ValueError("no")

    def never(_: Annotated[None, Depends(fails)]) -> None:
        log.append("never")

    async def view(_: Annotated[None, Depends(never)]) -> None: ...

    with pytest.raises(ValueError, match="no") as error:
        get(view)
    assert error.traceback[-1].name == "fails"
    assert log == ["open it", "it saw the error", "close it"]
    assert trips == [["token", "sync", "fails", "never"]]


def opened(log: list[str], name: str, asynchronous: bool, *needs: Any) -> Callable[..., Any]:
    first = needs[0] if needs else token

    def sync(_: Annotated[Any, Depends(first)]) -> Generator[str]:
        log.append(f"open {name}")
        try:
            yield name
        except ValueError:
            log.append(f"{name} saw the error")
            raise
        finally:
            log.append(f"close {name}")

    async def aio(_: Annotated[Any, Depends(first)]) -> AsyncGenerator[str]:
        log.append(f"open {name}")
        try:
            yield name
        except ValueError:
            log.append(f"{name} saw the error")
            raise
        finally:
            log.append(f"close {name}")

    return aio if asynchronous else sync


@pytest.mark.parametrize("outer_async", [False, True])
@pytest.mark.parametrize("inner_async", [False, True])
def test_yield_closes_in_reverse_order(outer_async: bool, inner_async: bool) -> None:
    log: list[str] = []
    outer = opened(log, "outer", outer_async)
    inner = opened(log, "inner", inner_async, outer)

    def view(inner: Annotated[str, Depends(inner)]) -> str:
        log.append("view")
        return inner

    assert get(view).json() == "inner"
    assert log == ["open outer", "open inner", "view", "close inner", "close outer"]


@pytest.mark.parametrize("async_view", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_yield_sees_the_error_of_the_view(asynchronous: bool, async_view: bool) -> None:
    log: list[str] = []
    dependency = opened(log, "it", asynchronous)

    def view(_: Annotated[str, Depends(dependency)]) -> None:
        raise ValueError("no")

    async def aview(_: Annotated[str, Depends(dependency)]) -> None:
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        get(aview if async_view else view)
    assert log == ["open it", "it saw the error", "close it"]


@pytest.mark.parametrize("async_view", [False, True])
def test_a_dependency_that_hides_the_error_is_refused(async_view: bool) -> None:
    "there would be nothing to answer"

    def hides() -> Generator[None]:
        try:
            yield
        except ValueError:
            pass

    def view(_: Annotated[None, Depends(hides)]) -> None:
        raise ValueError("no")

    async def aview(_: Annotated[None, Depends(hides)]) -> None:
        raise ValueError("no")

    with pytest.raises(RuntimeError, match="hid an error"):
        get(aview if async_view else view)


def test_catch_all_parameters_are_left_out() -> None:
    def view(q: int, *args: Any, **kwargs: Any) -> list[Any]:
        return [q, args, kwargs]

    assert get(view, "/?q=1&other=2").json() == [1, [], {}]


def test_a_streaming_view_is_closed_when_the_client_leaves() -> None:
    log: list[str] = []

    async def view() -> AsyncGenerator[int]:
        try:
            yield 1
        finally:
            log.append("closed")

    async def leave() -> None:
        items = injectable(view)(None)
        await anext(items)
        await items.aclose()
        assert log == ["closed"]

    asyncio.run(leave())


def test_dependencies_stay_open_while_streaming() -> None:
    log: list[str] = []

    class Item(Schema):
        n: int

    def view(_: Annotated[str, Depends(opened(log, "it", False))]) -> Iterator[Any]:
        for n in range(2):
            log.append(f"item {n}")
            yield {"n": n}

    answer = get(view, response=JSONL[Item])
    assert answer.content.count(b"\n") == 2
    assert log == ["open it", "item 0", "item 1", "close it"]


def test_async_streaming() -> None:
    log: list[str] = []

    class Item(Schema):
        n: int

    async def view(_: Annotated[str, Depends(opened(log, "it", True))]) -> AsyncGenerator[Any]:
        log.append("item")
        yield {"n": 1}

    assert get(view, response=JSONL[Item]).content.count(b"\n") == 1
    assert log == ["open it", "item", "close it"]


def test_a_sync_stream_cannot_wait_for_async_dependencies() -> None:
    def view(_: Annotated[str, Depends(atoken)]) -> Iterator[int]:
        yield 1

    with pytest.raises(ConfigError, match="has to be async"):
        Router().get("/")(view)


# around


def test_override() -> None:
    def view(user: Annotated[str, Depends(user)]) -> str:
        return user

    with override(token, lambda: "test"):
        assert get(view).json() == "user:test"
        with override(user, lambda: "nobody"):
            assert get(view).json() == "nobody"
        assert get(view).json() == "user:test"
    assert get(view).json() == "user:anonymous"


@pytest.mark.parametrize("is_async", [False, True])
def test_override_with_other_needs(is_async: bool) -> None:
    """The replacement opens something and has needs of its own, which the view did not have when it was declared."""
    log: list[str] = []

    def method(request: Request) -> Any:
        return request.method

    def replacement(
        request: Request, it: Annotated[str, Depends(opened(log, "it", is_async, method))], size: int = 3
    ) -> Iterator[str]:
        yield f"{request.path}{it}{size}"
        log.append("after")

    def view(token: Annotated[str, Depends(token)]) -> str:
        return token

    async def aview(token: Annotated[str, Depends(token)]) -> str:
        return token

    api = API()
    api.get("/", response=str)(aview if is_async else view)

    def ask() -> Any:
        return asyncio.run(TestAsyncClient(api).get("/")).json() if is_async else TestClient(api).get("/").json()

    assert ask() == "anonymous"
    with override(token, replacement):
        assert ask() == "/it3"
    assert log == ["open it", "after", "close it"]
    assert ask() == "anonymous"


def test_override_with_the_right_kind() -> None:
    def view(token: Annotated[str, Depends(token)]) -> str:
        return token

    async def aview(token: Annotated[str, Depends(token)]) -> str:
        return token

    with override(token, atoken):
        assert get(aview).json() == "anonymous"
        with pytest.raises(ConfigError, match="override with a sync function"):
            get(view)


def test_the_former_import_paths() -> None:
    from unchained import dependencies
    from unchained.dependencies import header, query_params
    from unchained.dependencies.custom import BaseCustom as custom

    assert dependencies.Header is header.Header is Header
    assert dependencies.QueryParams is query_params.QueryParams is QueryParams
    assert custom is BaseCustom


def test_headers() -> None:
    def view(
        x_one: Annotated[str, Header()],
        two: Annotated[int, Header("X-Two")],
        three: Annotated[str | None, Header("X-Three", required=False)],
        four: Annotated[str, Header("X-Four")] = "4",
    ) -> list[Any]:
        return [x_one, two, three, four]

    assert get(view, headers={"X-One": "1", "X-Two": "2"}).json() == ["1", 2, None, "4"]
    assert [error["loc"] for error in get(view).json()["detail"]] == [["header", "x_one"], ["header", "X-Two"]]


def test_query_parameters() -> None:
    class Page(Schema):
        size: int = 10
        tags: list[str] = Field(default_factory=list)

    def view(
        request: Request,
        page: Annotated[Page, QueryParams()],
        ids: Annotated[list[int], QueryParams("id")],
        other: Annotated[int | None, QueryParams(required=False)],
    ) -> list[Any]:
        return [page.size, page.tags, ids, other, request.query_params().getlist("id")]

    assert get(view, "/?size=5&tags=a&tags=b&id=1&id=2").json() == [5, ["a", "b"], [1, 2], None, ["1", "2"]]


@pytest.mark.parametrize("kind", [WSGIRequest, ASGIRequest])
def test_the_request_stays_the_one_of_django(kind: type[HttpRequest]) -> None:
    factory = RequestFactory() if kind is WSGIRequest else AsyncRequestFactory()

    def view(request: Request) -> Any:
        return [request.query_params()["q"], isinstance(request, Request), isinstance(request, kind)]

    assert injectable(view)(factory.post("/?q=1", {"q": "in the body"})) == ["1", True, True]


def test_the_app_has_to_exist() -> None:
    def view(state: BaseState) -> None: ...

    with pytest.raises(ConfigError, match="There is no app"):
        get(view)


@pytest.mark.parametrize("decorator", [paginate, paginate()])
def test_paginate(decorator: Any) -> None:
    def view(user: Annotated[str, Depends(user)], q: str = "") -> list[str]:
        return [user, q, "third"]

    assert get(decorator(view), "/?limit=2&q=x").json() == {"items": ["user:anonymous", "x"], "count": 3}


class Named(Schema):
    name: str


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("decorator", [paginate, paginate()])
def test_paginate_an_async_view(decorator: Any) -> None:
    Author.objects.bulk_create([Author(name=str(n)) for n in range(5)])
    found: Any = Author.objects.order_by("pk")

    async def view(user: Annotated[str, Depends(user)]) -> list[Named]:
        return cast("list[Named]", found)

    answer = get(decorator(view), "/?limit=2&offset=1").json()
    assert answer == {"items": [{"name": "1"}, {"name": "2"}], "count": 5}
    assert found._result_cache is None  # only a page was read


class Found(Schema):
    items: list[Named]
    total: int


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    ("answer", "response", "expected"),
    [
        (lambda found: found, list[Named], [{"name": "Ann"}]),
        (lambda found: Author.objects.raw("select * from shelf_author"), list[Named], [{"name": "Ann"}]),
        (lambda found: Status(200, found), list[Named], [{"name": "Ann"}]),
        (lambda found: {"items": found, "total": 1}, Found, {"items": [{"name": "Ann"}], "total": 1}),
        (lambda found: Status(200, {"items": found, "total": 1}), Found, {"items": [{"name": "Ann"}], "total": 1}),
    ],
)
def test_a_view_returns_a_queryset(is_async: bool, answer: Any, response: Any, expected: Any) -> None:
    Author.objects.create(name="Ann")

    def view() -> Any:
        return answer(Author.objects.all())

    async def aview() -> Any:
        return answer(Author.objects.all())

    found = get(aview if is_async else view, response=response)
    assert (found.status_code, found.json()) == (200, expected)


# markers of one's own


class Session(BaseCustom):
    source = "session"

    def __init__(self, name: str | None = None, *, required: bool = True, use_cache: bool = True) -> None:
        super().__init__(use_cache=use_cache)
        self.param_name = name
        self.required = required

    def __call__(self, request: Request) -> Any:
        session = {"cart": ["1", "2"], "who": "ann"}
        return self.build(session[self.param_name]) if self.param_name in session else self.missing()


Cart = Annotated[list[int], Session()]


def test_a_marker_knows_the_parameter_it_is_on() -> None:
    def total(cart: Cart) -> int:
        return sum(cart)

    def view(
        cart: Cart,
        name: Annotated[str | None, Session("who")],
        total: Annotated[int, Depends(total)],
        size: Annotated[int, Session()] = 3,
        gone: Annotated[int | None, Session(required=False)] = None,
    ) -> list[Any]:
        return [cart, name, total, size, gone]

    assert get(view).json() == [[1, 2], "ann", 3, 3, None]


def test_an_async_marker() -> None:
    class Later(BaseCustom):
        async def __call__(self) -> Any:
            return self.build("5")

    def view(five: Annotated[int, Later()]) -> int:
        return five

    assert get(view).json() == 5


@pytest.mark.parametrize(("name", "kind"), [("who", "int_parsing"), ("nothing", "missing")])
def test_what_a_marker_refuses(name: str, kind: str) -> None:
    def view(value: Annotated[int, Session(name)]) -> int:
        return value

    answer = get(view)
    assert answer.status_code == 422
    [error] = answer.json()["detail"]
    assert (error["type"], error["loc"]) == (kind, ["session", name])


def test_the_default_of_a_header_and_of_a_query_parameter() -> None:
    def view(
        x_one: Annotated[int, Header(default=1)],
        two: Annotated[int, QueryParams(default=2)],
        three: Annotated[int | None, QueryParams(default=None)],
    ) -> list[int | None]:
        return [x_one, two, three]

    assert get(view).json() == [1, 2, None]
    assert get(view, "/?two=5&three=6", headers={"X-One": "4"}).json() == [4, 5, 6]


def test_the_body_as_json() -> None:
    api = API()

    @api.post("/")
    def view(request: Request) -> Any:
        return request.json()

    client = TestClient(api)
    assert client.post("/", json={"a": [1]}).json() == {"a": [1]}
    broken: Any = "{"
    refused = client.post("/", data=broken)
    assert (refused.status_code, refused.json()["detail"][0]["type"]) == (422, "json_invalid")


# cost


def test_nothing_is_left_to_the_garbage_collector() -> None:
    def view(user: Annotated[str, Depends(user)]) -> str:
        return user

    async def aview(user: Annotated[str, Depends(atoken)]) -> str:
        return user

    request = RequestFactory().get("/")
    answer, aanswer = injectable(view), injectable(aview)

    async def ask() -> int:
        await aanswer(request)
        gc.collect()
        answer(request)
        await aanswer(request)
        return gc.collect()

    gc.disable()
    try:
        assert asyncio.run(ask()) == 0
    finally:
        gc.enable()


def test_the_state_needs_no_thread_in_an_async_view(monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock:
        """Filled like the state, the settings and the app."""

        def __init__(self) -> None:
            self.thread = threading.get_ident()

    monkeypatch.setitem(automatic, Clock, lambda: Clock())

    async def view(clock: Clock) -> bool:
        return clock.thread == threading.get_ident()

    assert get(view).json() is True
