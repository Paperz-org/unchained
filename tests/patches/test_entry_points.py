"""What other code finds of Django in the handler: its methods, its signals, and `response.close`."""

from pathlib import Path

import pytest

from .both import both, site

MAIN = """
    import threading
    from django.http import HttpResponse
    from django.http.response import HttpResponseBase
    from unchained import Unchained

    app = Unchained(ALLOWED_HOSTS=["localhost"])

    from django.contrib.auth.models import Group

    seen = []

    def note(name):
        "It may wait, for the database for instance."
        Group.objects.count()
        seen.append([name, threading.current_thread() is threading.main_thread()])

    class After(HttpResponse):
        def close(self):
            super().close()
            note("class")

    class Mixed:
        def close(self):
            super().close()
            note("mixin")

    class AfterToo(Mixed, HttpResponse):
        pass

    def on_object(response):
        close = response.close

        def closed():
            close()
            note("object")

        response.close = closed
        return response

    def closer(response):
        response._resource_closers.append(lambda: note("closer"))
        return response

    MAKE = {
        "class": lambda: After("a"),
        "mixin": lambda: AfterToo("a"),
        "object": lambda: on_object(HttpResponse("a")),
        "closer": lambda: closer(HttpResponse("a")),
        "plain": lambda: HttpResponse("a"),
    }

    @app.route("/<kind>/", name="page")
    async def page(request, kind):
        return MAKE[kind]()
"""


@pytest.fixture(scope="module")
def folder(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return site(tmp_path_factory.mktemp("entries"), MAIN)


@pytest.mark.parametrize("kind", ["class", "mixin", "object", "closer"])
def test_what_closes_a_response_is_called(folder: Path, kind: str) -> None:
    script = f"""
        async def everything(handler):
            main.seen.clear()
            return [await alone(handler, "/{kind}/"), [*main.seen]]
        """
    django, ours = both(folder, script)
    assert ours == django == [[200, "a"], [[kind, False]]]


def test_close_is_wrapped_for_all_responses(folder: Path) -> None:
    script = """
        close = main.HttpResponseBase.close

        def closed(self):
            close(self)
            main.note("tool")

        main.HttpResponseBase.close = closed

        async def everything(handler):
            main.seen.clear()
            return [await alone(handler, "/plain/"), [*main.seen]]
        """
    django, ours = both(folder, script)
    assert ours == django == [[200, "a"], [["tool", False]]]


METHODS = [
    *("__call__", "handle", "read_body", "create_request", "run_get_response", "send_response"),
    *("listen_for_disconnect", "get_response_async", "load_middleware", "make_view_atomic", "resolve_request"),
]


@pytest.mark.parametrize("before", [True, False], ids=["before the handler", "after it"])
def test_a_tool_sees_what_it_wraps(folder: Path, before: bool) -> None:
    """As those that measure the requests do: in the class, with or without `functools.wraps`."""
    script = f"""
        from functools import wraps
        from django.core.handlers.base import BaseHandler
        called = []

        def wrap(name, keeps_name):
            owner = ASGIHandler if name in vars(ASGIHandler) else BaseHandler
            method = getattr(owner, name)

            def measured(self, *args, **kwargs):
                called.append(name)
                return method(self, *args, **kwargs)

            setattr(owner, name, wraps(method)(measured) if keeps_name else measured)
            return lambda: setattr(owner, name, method)

        kinds = [ASGIHandler, Handler]
        made = {{kind: kind() for kind in kinds}}

        async def everything(handler):
            found = {{}}
            kind = kinds[type(handler) is Handler]
            for name in {METHODS}:
                for keeps_name in (True, False):
                    undo = wrap(name, keeps_name)
                    called.clear()
                    answer = await alone(kind() if {before} else made[kind], "/plain/")
                    undo()
                    found[f"{{name}} {{keeps_name}}"] = [answer, len(called)]
            return found
        """
    django, ours = both(folder, script)
    for name in django:  # nothing is said to be left when the client had no time to
        if name.startswith("listen"):
            assert ours[name][0] == django[name][0]
        else:
            assert ours[name] == django[name], name
            assert ours[name][1] or (name.startswith("load") and not before), name


def test_who_sends_the_signals(folder: Path) -> None:
    script = """
        from django.core.handlers.wsgi import WSGIHandler
        from django.core.signals import request_finished, request_started

        async def everything(handler):
            heard = []
            receivers = []
            for signal in (request_started, request_finished):
                for name, sender in {"any": None, "asgi": ASGIHandler, "wsgi": WSGIHandler}.items():
                    def hear(sender, name=name, signal=signal, **_):
                        heard.append([name, signal is request_started, sender is ASGIHandler])
                    receivers.append(hear)
                    signal.connect(hear, sender=sender, dispatch_uid=name)
            await alone(handler, "/plain/")
            for signal in (request_started, request_finished):
                for name, sender in {"any": None, "asgi": ASGIHandler, "wsgi": WSGIHandler}.items():
                    signal.disconnect(sender=sender, dispatch_uid=name)
            return sorted(heard)
        """
    django, ours = both(folder, script)
    assert ours == django
    assert [name for name, *_ in ours] == ["any", "any", "asgi", "asgi"]


def test_the_cache_may_wait(folder: Path) -> None:
    """That of Django has nothing to do when it is closed; another may have a connection."""
    script = """
        from django.core.cache import caches
        from django.core.cache.backends.dummy import DummyCache

        class Own(DummyCache):
            def close(self, **_):
                main.note("cache")

        main.MAKE["cached"] = lambda: (caches.__setitem__("default", Own("", {})), main.HttpResponse("a"))[1]

        async def everything(handler):
            main.seen.clear()
            return [await alone(handler, "/cached/"), [*main.seen]]
        """
    assert both(folder, script)[1] == [[200, "a"], [["cache", False]]]
