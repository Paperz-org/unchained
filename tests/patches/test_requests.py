"""What a request holds leaves the memory with it, and reads as with Django's."""

import asyncio
import copy
import gc
import pickle
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any
from weakref import ref

import pytest
from django.contrib import auth
from django.contrib.auth.middleware import AuthenticationMiddleware
from django.contrib.auth.models import AnonymousUser
from django.contrib.messages.middleware import MessageMiddleware
from django.core.files.uploadhandler import FileUploadHandler, MemoryFileUploadHandler
from django.core.handlers.asgi import ASGIRequest

from tests.servers import STUCK
from unchained._patches.django.listening import Listening
from unchained._patches.django.middleware import Authentication, Messages
from unchained._patches.django.requests import Request, _Once

BODY = b'--x\r\nContent-Disposition: form-data; name="f"; filename="a.txt"\r\n\r\nhello\r\n--x--\r\n'
OURS = type("Auth", (Authentication, AuthenticationMiddleware), {}), type("Msg", (Messages, MessageMiddleware), {})
DJANGO = AuthenticationMiddleware, MessageMiddleware


def request_of(kind: type[ASGIRequest], middleware: tuple[Any, ...] = ()) -> Any:
    headers = [(b"content-type", b"multipart/form-data; boundary=x"), (b"content-length", str(len(BODY)).encode())]
    scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": headers}
    request: Any = kind(scope, BytesIO(BODY))
    request.session = SimpleNamespace(get=lambda *_: None, __getitem__=None)
    for one in middleware:
        one(lambda _: None).process_request(request)
    return request


@pytest.fixture
def no_collector() -> Iterator[None]:
    gc.collect()
    gc.disable()
    yield
    gc.enable()


def nothing(request: Any) -> None:
    pass


def user(request: Any) -> None:
    request._cached_user = AnonymousUser()  # as once it was found
    assert request.user.is_anonymous


def auser(request: Any) -> None:
    assert callable(request.auser)


def files(request: Any) -> None:
    assert request.FILES["f"].read() == b"hello"
    assert request.upload_handlers[0].request.method == "POST"


@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("use", [nothing, user, auser, files])
def test_a_request_leaves_at_once(use: Callable[[Any], None]) -> None:
    for kind, middleware, leaves in ((Request, OURS, True), (ASGIRequest, DJANGO, False)):
        request = request_of(kind, middleware)
        use(request)
        request.close()  # as Django does once the answer is sent
        known = ref(request)
        del request
        assert (known() is None) is leaves


def test_it_reads_as_with_django() -> None:
    ours, django = request_of(Request, OURS), request_of(ASGIRequest, DJANGO)
    for request in (ours, django):
        request._cached_user = AnonymousUser()
        assert hasattr(request, "user") and hasattr(request, "auser") and hasattr(request, "_messages")
        assert request.user is request.user
        assert request.user == AnonymousUser()
        assert request._messages is request._messages
        assert copy.copy(request.user) == request.user
        assert pickle.loads(pickle.dumps(request.user)) == request.user
        request.user = "mine"
        assert copy.copy(request).user == "mine"
    assert type(ours._messages) is type(django._messages)


def test_nothing_is_there_without_the_middleware() -> None:
    request = request_of(Request)
    for name in ("user", "auser", "_messages"):
        assert not hasattr(request, name)
        with pytest.raises(AttributeError, match=f"'Request' object has no attribute '{name}'"):
            getattr(request, name)
    assert isinstance(vars(Request)["user"], type(Request.user))


def test_the_middleware_works_on_another_request() -> None:
    request = request_of(ASGIRequest, OURS)
    request._cached_user = AnonymousUser()
    assert request.user.is_anonymous
    assert not list(request._messages)


def test_a_handler_of_the_view_keeps_what_it_has() -> None:
    request = request_of(Request)
    mine = MemoryFileUploadHandler()
    request.upload_handlers = [mine]
    assert request.FILES["f"].name == "a.txt"
    assert request.upload_handlers[0] is mine
    assert mine.request is None


class Handler(FileUploadHandler):
    """With nothing of what Django's own `__init__` sets."""

    def __init__(self, request: Any = None) -> None:
        self.size = 0

    def receive_data_chunk(self, raw_data: bytes, start: int) -> None:
        self.size += len(raw_data)

    def file_complete(self, file_size: int) -> None:
        pass


class Fixed(MemoryFileUploadHandler):
    """That cannot be given another request."""

    @property
    def request(self) -> Any:
        return "mine"

    @request.setter
    def request(self, request: Any) -> None:
        pass


@pytest.mark.parametrize("make", [Handler, Fixed, MemoryFileUploadHandler])
@pytest.mark.parametrize("is_given", [True, False])
def test_upload_handlers_are_left_as_they_are(settings: Any, make: Any, is_given: bool) -> None:
    settings.FILE_UPLOAD_HANDLERS = [f"{__name__}.{make.__name__}"]
    said = []
    for kind in (Request, ASGIRequest):
        request = request_of(kind)
        if is_given:
            request.upload_handlers = [make(request)]
        assert request.POST == {}
        [handler] = request.upload_handlers
        request.close()
        del request
        gc.collect()
        known = getattr(handler, "request", None)
        said.append((getattr(handler, "size", None), getattr(known, "method", known)))
    assert said[0] == said[1]


def test_a_lazy_object_read_by_two_threads() -> None:
    """The second one saw that nothing was made, then goes on once the first is done."""
    both_saw, first_is_done = Barrier(2), Event()

    class Slow(_Once):
        def _setup(self) -> None:
            is_first = both_saw.wait(STUCK) == 0
            if not is_first:
                assert first_is_done.wait(STUCK)
            super()._setup()
            if is_first:
                first_is_done.set()

    lazy = Slow(lambda: "me")
    with ThreadPoolExecutor(2) as pool:
        assert [*pool.map(str, [lazy, lazy])] == ["me", "me"]
    assert [str(lazy), copy.copy(lazy)] == ["me", "me"]


@pytest.mark.parametrize("name", ["user", "_messages"])
def test_what_is_made_later_is_the_same_for_two_threads(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    both_make = Barrier(2)
    later = vars(Request)[name]
    make = later.make

    def slow(request: Any) -> Any:
        both_make.wait(STUCK)
        return make(request)

    monkeypatch.setattr(later, "make", slow)
    request = request_of(Request, OURS)
    with ThreadPoolExecutor(2) as pool:
        one, other = pool.map(lambda _: getattr(request, name), range(2))
    assert one is other is getattr(request, name)


@pytest.mark.usefixtures("no_collector")
@pytest.mark.parametrize("turns", [0, 3])
def test_what_listens_leaves_at_once(turns: int) -> None:
    async def answer() -> ref[Listening]:
        async def listen() -> None:
            await asyncio.Event().wait()

        async with Listening() as listening:
            listening.create_task(listen())
            for _ in range(turns):
                await asyncio.sleep(0)
        known = ref(listening)
        del listening
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return known

    assert asyncio.run(answer())() is None


class Session(dict[str, Any]):
    """With someone in it."""

    def __init__(self, who: str = "1") -> None:
        super().__init__({auth.SESSION_KEY: who, auth.BACKEND_SESSION_KEY: "b", auth.HASH_SESSION_KEY: f"hash {who}"})


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Who was fetched from the database."""
    found: list[Any] = []

    def get_user(request: Any) -> Any:
        found.append(SimpleNamespace(pk=request.session.get(auth.SESSION_KEY)))
        return found[-1]

    async def aget_user(request: Any) -> Any:
        return get_user(request)

    monkeypatch.setattr(auth, "get_user", get_user)
    monkeypatch.setattr(auth, "aget_user", aget_user)
    return found


def with_user(kind: type[ASGIRequest], middleware: tuple[Any, ...]) -> Any:
    request = request_of(kind, middleware)
    request.session = Session()
    return request


def read(request: Any, how: str) -> Any:
    return request.user.pk if how == "user" else asyncio.run(request.auser()).pk


@pytest.mark.parametrize("order", [("user", "auser"), ("auser", "user"), ("auser", "user", "auser", "user")])
def test_a_user_is_fetched_once(fetched: list[Any], order: tuple[str, ...]) -> None:
    for kind, middleware, times in ((Request, OURS, 1), (ASGIRequest, DJANGO, 2)):
        fetched.clear()
        request = with_user(kind, middleware)
        assert [read(request, how) for how in order] == ["1"] * len(order)
        assert len(fetched) == times


def another(request: Any) -> None:
    request.session.update(Session("2"))


def nobody(request: Any) -> None:
    request.session.clear()


def new_password(request: Any) -> None:
    request.session[auth.HASH_SESSION_KEY] = "new"


def another_session(request: Any) -> None:
    request.session = Session("3")


def forgotten(request: Any) -> None:  # as allauth does
    for name in ("_cached_user", "_acached_user"):
        vars(request).pop(name, None)


@pytest.mark.parametrize("change", [another, nobody, new_password, another_session, forgotten])
@pytest.mark.parametrize("order", [("user", "auser"), ("auser", "user")])
def test_a_user_who_changed_is_fetched_again(
    fetched: list[Any], change: Callable[[Any], None], order: tuple[str, str]
) -> None:
    said = []
    for kind, middleware in ((Request, OURS), (ASGIRequest, DJANGO)):
        fetched.clear()
        request = with_user(kind, middleware)
        first = read(request, order[0])
        change(request)
        said.append((first, read(request, order[1]), len(fetched)))
    assert said[0] == said[1]
    assert said[0][2] == 2
