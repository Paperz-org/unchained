"""Routes are chosen before Django tries them: it finds the same one, and says the same when there is none."""

import random
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.test import override_settings
from django.urls import include, path, re_path
from django.urls.exceptions import Resolver404
from django.urls.resolvers import RegexPattern, URLResolver
from django.utils.translation import gettext_lazy, override

from unchained._patches.django import urls as urls_patch


def view(name: str) -> Any:
    def answer(request: Any, **given: Any) -> None: ...

    answer.__name__ = name
    return answer


BOOKS = [
    path("", view("books"), name="books"),
    path("<int:id>", view("book"), name="book"),
    path("<int:id>/pages/<int:page>", view("page")),
    path("new", view("new")),
    path("<slug:slug>", view("slug"), {"extra": 1}),
    path("new", view("never")),
    path("a/b", view("ab")),
    path("a/b/", view("ab_slash")),
    path("a/<str:rest>", view("a_rest")),
    path("a/<path:rest>", view("a_path")),
]
PATTERNS = [
    path("", view("home")),
    path("books/", include((BOOKS, "shop"), namespace="shop"), {"shop": "first"}),
    path("books/late", view("late")),
    path("books", view("books_exact")),
    path("boo", include([path("ks/1", view("glued")), path("k", view("book_glued"))])),
    path("v1/things/", view("things")),
    path("v1/things/<int:id>", view("thing")),
    path("v1/<str:other>/", view("other")),
    path("v1/things/<str:name>", view("named")),
    re_path(r"^v1/r(?P<number>[0-9]+)$", view("regex")),
    re_path(r"^v2/([0-9]+)/", include([path("x", view("positional"))])),
    path("v2/", include([re_path("^$", view("v2"))])),
    path(gettext_lazy("Yes"), view("translated")),
    path("deep/er/", include([path(f"{n}/", include(BOOKS)) for n in range(12)])),
    path("<str:any>/last", view("any_last")),
    re_path("^any", view("any")),
    path("v1/things/", view("shadowed")),
    path("é/<int:id>/", view("accent")),
    *i18n_patterns(path("hello/", view("hello"))),
]
PATHS = [
    *["", "books", "books/", "books/1", "books/new", "books/new/", "books/1/pages/2", "books/1/pages/", "books/late"],
    *["books/a/b", "books/a/b/", "books/a/c", "books/a/c/d", "books//", "books/x y", "boo", "book", "books/1\n"],
    *["v1/things/", "v1/things/1", "v1/things/x", "v1/things", "v1/x/", "v1/r12", "v1/r", "v1", "v1/", "v1//"],
    *["v2/", "v2/3/x", "v2/3/", "v2", "yes", "Yes", "oui", "Oui", "deep/er/3/1", "deep/er/11/new", "deep/er/12/new"],
    *["deep/", "deep/er", "x/last", "books/last", "any", "anything/at/all", "é/1/", "e/1/", "fr/hello/", "en/hello/"],
    *["en/", "/", "//", "nothing", "a/" * 50, "books/" * 3],
]


@pytest.fixture(autouse=True)
def languages() -> Iterator[None]:
    with override_settings(USE_I18N=True, LANGUAGE_CODE="en", LANGUAGES=[("en", "English"), ("fr", "French")]):
        yield


def resolver(patterns: Any) -> Any:
    return URLResolver(RegexPattern(r"^/"), SimpleNamespace(urlpatterns=patterns))  # type: ignore[arg-type]


def answer(how: Any, asked: Any, address: str) -> Any:
    try:
        found = how(asked, address)
    except Resolver404 as error:
        return repr(error.args)
    return {name: value for name, value in vars(found).items() if name != "tried"}


def same(patterns: Any, address: str) -> Any:
    asked = resolver(patterns)
    ours, again = (answer(urls_patch._resolve, asked, address) for _ in range(2))
    django = answer(urls_patch._django, resolver(patterns), address)
    assert ours == again == django
    return ours


@pytest.mark.parametrize("language", ["en", "fr"])
@pytest.mark.parametrize("address", PATHS)
def test_the_same_route(address: str, language: str) -> None:
    with override(language):
        same(PATTERNS, f"/{address}")
        same(PATTERNS, address)  # it does not begin as it should


def test_the_same_route_whatever_their_order() -> None:
    chosen = random.Random(0)
    for _ in range(60):
        patterns = chosen.sample(PATTERNS, len(PATTERNS))
        for address in chosen.sample(PATHS, 12):
            same(patterns, f"/{address}")


def test_only_those_that_can_match_are_tried() -> None:
    patterns = [path(f"things{n}/<int:id>", view(f"thing{n}")) for n in range(400)]
    asked = resolver(patterns)
    found = asked.resolve("/things399/1")
    assert found.func.__name__ == "thing399"
    assert found.tried == [[patterns[399]]]


def test_routes_added_later_are_found() -> None:
    patterns = [path(f"things{n}", view("thing")) for n in range(10)]
    asked = resolver(patterns)
    with pytest.raises(Resolver404):
        asked.resolve("/new")
    patterns.append(path("new", view("new")))
    assert asked.resolve("/new").func.__name__ == "new"
    patterns[-1] = path("new", view("newer"))
    assert asked.resolve("/new").func.__name__ == "newer"


def test_a_route_that_is_replaced() -> None:
    patterns = [path(f"things{n}", view("thing")) for n in range(10)]
    asked = resolver(patterns)
    assert asked.resolve("/things3").func.__name__ == "thing"
    patterns[3] = path("things3", view("newer"))
    assert asked.resolve("/things3").func.__name__ == "newer"


@pytest.mark.parametrize("first", range(20))
def test_the_first_that_matches_wins(first: int) -> None:
    patterns = [path(f"things{n}", view("thing")) for n in range(40)]
    patterns[first], patterns[first + 7] = path("new", view("fixed")), path("<str:any>", view("any"))
    assert resolver(patterns).resolve("/new").func.__name__ == "fixed"
    patterns[first], patterns[first + 7] = patterns[first + 7], patterns[first]
    assert resolver(patterns).resolve("/new").func.__name__ == "any"


def test_all_that_was_tried_is_told_when_debugging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", True)
    patterns = [path(f"things{n}", view("thing")) for n in range(10)]
    assert len(resolver(patterns).resolve("/things9").tried) == 10


def test_a_resolver_of_ones_own_is_left_alone() -> None:
    class Own(URLResolver):
        pass

    patterns = [path(f"things{n}", view("thing")) for n in range(10)]
    asked: Any = Own(RegexPattern(r"^/"), SimpleNamespace(urlpatterns=patterns))  # type: ignore[arg-type]
    assert len(asked.resolve("/things9").tried) == 10


@pytest.mark.parametrize("language", ["en", "fr"])
def test_the_same_route_after_all_the_others(language: str) -> None:
    """What was kept for an address is not given for another."""
    chosen = random.Random(0)
    with override(language):
        for _ in range(20):
            patterns = chosen.sample(PATTERNS, len(PATTERNS))
            ours, django = resolver(patterns), resolver(patterns)
            for address in chosen.choices(PATHS, k=80):
                found, expected = (
                    answer(how, asked, f"/{address}")
                    for how, asked in ((urls_patch._resolve, ours), (urls_patch._django, django))
                )
                assert found == expected


class Even:
    regex = "[0-9]+"

    def to_python(self, value: str) -> int:
        if int(value) % 2:
            raise ValueError
        return int(value)

    def to_url(self, value: int) -> str:
        return str(value)


@pytest.fixture
def even(monkeypatch: pytest.MonkeyPatch) -> Any:
    from django.urls import converters

    known = {**converters.get_converters(), "even": Even()}
    monkeypatch.setattr("django.urls.resolvers.get_converters", lambda: known)
    return [
        path(
            "<str:shop>/",
            include(
                [
                    path("x/<int:id>", view("book"), {"extra": "route"}, name="book"),
                    path("x/<even:id>/", view("even")),
                    path("x/<str:id>/", view("odd")),
                    path("same/<str:shop>", view("inner_wins")),
                ]
            ),
            {"extra": "include", "other": 1},
        ),
        path("plain/", include([path("a", view("a")), path("<str:b>", view("b"))]), {"b": "include"}),
    ]


def test_the_same_parameters(even: Any) -> None:
    addresses = ["s/x/1", "t/x/2", "s/x/2/", "s/x/3/", "s/same/t", "plain/a", "plain/c", "s/x/", "plain/x/1"]
    for address in addresses:
        same(even, f"/{address}")
    assert same(even, "/s/x/1")["kwargs"] == {"shop": "s", "extra": "route", "other": 1, "id": 1}


def test_a_match_that_is_changed_does_not_change_the_next(even: Any) -> None:
    asked = resolver(even)
    for _ in range(3):
        found = asked.resolve("/s/x/1")
        assert found.kwargs == {"shop": "s", "extra": "route", "other": 1, "id": 1}
        assert (found.captured_kwargs, found.app_names, found.tried[-1][-1].name) == ({"id": 1}, [], "book")
        for name in ("kwargs", "captured_kwargs", "extra_kwargs"):
            getattr(found, name)["id"] = "changed"
        for name in ("app_names", "namespaces", "tried"):
            getattr(found, name).append("changed")


def test_a_route_added_below_an_include() -> None:
    inside = [path("a", view("a")), path("<str:any>", view("any"))]
    asked = resolver([path("in/", include(inside)), path("out", view("out"))])
    for _ in range(2):
        assert asked.resolve("/in/new").func.__name__ == "any"
    inside.insert(0, path("new", view("new")))
    for _ in range(2):
        assert asked.resolve("/in/new").func.__name__ == "new"


def test_a_view_that_is_replaced() -> None:
    route = path("in/<int:id>", view("before"))
    asked = resolver([route])
    for _ in range(2):
        assert asked.resolve("/in/1").func.__name__ == "before"
    route.callback = view("after")
    for _ in range(2):
        found = asked.resolve("/in/1")
        assert (found.func.__name__, found.view_name.rpartition(".")[2]) == ("after", "after")


def test_a_simple_route_is_found_without_django(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = resolver(PATTERNS)
    first = [asked.resolve(address).func.__name__ for address in ("/books/1", "/v1/x/", "/")]
    monkeypatch.setattr(urls_patch, "_django", None)
    assert [asked.resolve(address).func.__name__ for address in ("/books/2", "/v1/y/", "/")] == first


def test_routes_that_include_themselves() -> None:
    one: Any = SimpleNamespace(urlpatterns=[])
    two: Any = SimpleNamespace(urlpatterns=[])
    one.urlpatterns += [path("here/", view("one")), path("again/<int:n>/", include(one)), path("two/", include(two))]
    two.urlpatterns += [path("there/", view("two")), path("back/", include(one))]
    for address in (
        *("here/", "again/1/here/", "again/1/again/2/here/", "two/there/", "two/back/two/there/"),
        *("again/3/two/back/again/4/here/", "again/1/nowhere/", "two/back/"),
    ):
        same(one.urlpatterns, address)
