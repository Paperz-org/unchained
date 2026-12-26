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

from unchained import _resolving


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
    ours, django = (answer(how, resolver(patterns), address) for how in (_resolving._resolve, _resolving._django))
    assert ours == django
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
