"""
Only the routes that can match an address are tried.

Django (5.2 to 6.1): `URLResolver.resolve` tries its routes one by one, with a regular expression for each, until one
matches. An `include` is another `URLResolver`, which does the same with its own routes.

Why change it: the time grows with the number of routes. The last of 400 takes about 75 microseconds, more than
many views.

How: when it has at least 8, the routes of a `URLResolver` are kept by the segments they begin with, those before their first parameter.
Django's own `resolve` then runs once, with only the routes that begin as the address does, in the same order. A route
that is not a plain `path()`, such as `re_path()` or one that depends on the language, is always tried, and so is one
whose class or matching was changed by someone else.

What it changes: `ResolverMatch.tried` has the routes that were tried, so not those that could not match. A 404 still
tells all of them, and with `DEBUG` everything is Django's. Each `URLResolver` holds one index of its routes, and a list
for each beginning that was asked: their number depends on the routes, not on the addresses.
"""

from typing import Any

from django.conf import settings
from django.urls import resolvers
from django.urls.exceptions import Resolver404

from ..own import Unchanged, replace

_resolver: Any = resolvers.URLResolver
_django: Any = _resolver.resolve
#: fewer than that are tried faster than they are chosen
_FEW = 8


def _begins(route: Any) -> tuple[str, ...]:
    """The whole segments that an address must begin with for this route, or none when only Django can tell."""
    kind: Any = _resolver if isinstance(route, _resolver) else resolvers.URLPattern
    pattern = route.pattern
    if not (Unchanged(kind, "resolve").of(route) and Unchanged(resolvers.RoutePattern, "match").of(pattern)):
        return ()
    text = pattern._route
    if type(text) is not str:
        return ()  # translated
    fixed, has_parameters, _ = text.partition("<")
    segments = fixed.split("/")
    return tuple(segments if pattern._is_endpoint and not has_parameters else segments[:-1])


class _Index:
    """The routes of one `URLResolver`, by how they begin."""

    def __init__(self, routes: list[Any]) -> None:
        self.routes = routes
        self.places: dict[tuple[str, ...], list[int]] = {(): []}
        for place, route in enumerate(routes):
            self.places.setdefault(_begins(route), []).append(place)
        self.depths = sorted({*map(len, self.places)})
        self.found: dict[tuple[tuple[str, ...], ...], list[Any]] = {}

    def that_can_match(self, path: str) -> list[Any]:
        segments = tuple(path.split("/", self.depths[-1]))
        key = tuple(begins for depth in self.depths if (begins := segments[:depth]) in self.places)
        found = self.found.get(key)
        if found is None:
            places = sorted({place for begins in key for place in self.places[begins]})
            found = self.found[key] = [self.routes[place] for place in places]
        return found

    def all_tried(self, tried: list[list[Any]]) -> list[list[Any]]:
        """What Django says it tried, with the other routes where it would have tried them."""
        told, left = [], [*reversed(tried)]
        for route in self.routes:
            if not (left and left[-1][0] is route):
                told.append([route])
            while left and left[-1][0] is route:
                told.append(left.pop())
        return told


class _Matched:
    """In place of the pattern of a `URLResolver`: Django asks it again, and its converters may be slow."""

    def __init__(self, found: Any) -> None:
        self.found = found

    def match(self, path: str) -> Any:
        return self.found


def _resolve(self: Any, path: Any) -> Any:
    """
    `URLResolver.resolve`, by Django, on a copy of the resolver that has only the routes that can match.

    See the module for why and for what it changes. An `include` comes here too when Django tries it, so the
    routes of one that the address does not lead to are never looked at.
    """
    routes = vars(self).get("url_patterns")  # there once Django has asked for them
    if routes is None or len(routes := [*routes]) < _FEW or type(self) is not _resolver or settings.DEBUG:
        return _django(self, path)
    path = str(path)
    match = self.pattern.match(path)
    narrowed: Any = object.__new__(_resolver)
    vars(narrowed).update(vars(self), pattern=_Matched(match))
    if not match:
        return _django(narrowed, path)  # which says so
    index = vars(self).get("_unchained_index")
    if index is None or index.routes != routes:  # some were added
        index = vars(self)["_unchained_index"] = _Index(routes)
    vars(narrowed)["url_patterns"] = index.that_can_match(match[0])
    try:
        return _django(narrowed, path)
    except Resolver404 as error:
        error.args[0]["tried"] = index.all_tried(error.args[0]["tried"])
        raise


def apply() -> None:
    replace(_resolver, "resolve", _resolve)
