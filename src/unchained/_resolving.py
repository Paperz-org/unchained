"""
Which routes can match an address, before Django tries them.

Django tries them one by one: the last of 400 costs more than a query. Here only those that begin with the
same segments are tried, in the same order and by the same code.
"""

from copy import copy
from threading import local
from typing import Any

from django.conf import settings
from django.urls import resolvers
from django.urls.exceptions import Resolver404

_resolver: Any = resolvers.URLResolver
_django: Any = _resolver.resolve
#: fewer than that are tried faster than they are chosen
FEW = 8


class _State(local):
    is_inside = False  # another resolver asks
    tells_all = False  # nothing was found: Django says all it has tried


_state = _State()


def _begins(pattern: Any) -> tuple[str, ...]:
    """The whole segments that are always the same at the beginning."""
    found = pattern.pattern
    route = getattr(found, "_route", None)
    exact: Any = resolvers.RoutePattern
    if type(found) is not exact or type(route) is not str:
        return ()  # a regular expression, or one that depends on the language
    fixed, is_open, _ = route.partition("<")
    segments = fixed.split("/")
    return tuple(segments if found._is_endpoint and not is_open else segments[:-1])


class _Index:
    def __init__(self, patterns: Any) -> None:
        self.patterns = copy(patterns)  # routes may be added later
        self.places: dict[tuple[str, ...], list[int]] = {}
        for place, pattern in enumerate(self.patterns):
            self.places.setdefault(_begins(pattern), []).append(place)
        self.depths = sorted({*map(len, self.places)})
        self.found: dict[tuple[tuple[str, ...], ...], Any] = {}

    def narrow(self, resolver: Any, path: str) -> Any:
        """The same resolver, with the patterns that can match."""
        segments = tuple(path.split("/", self.depths[-1]))
        key = tuple(begins for depth in self.depths if (begins := segments[:depth]) in self.places)
        found = self.found.get(key)
        if found is None:
            found = copy(resolver)
            places = sorted({place for begins in key for place in self.places[begins]})
            vars(found)["url_patterns"] = [self.patterns[place] for place in places]
            self.found[key] = found
        return found


def _resolve(self: Any, path: Any) -> Any:
    patterns = self.url_patterns
    exact: Any = _resolver
    if type(self) is not exact or len(patterns) < FEW or _state.tells_all or settings.DEBUG:
        return _django(self, path)
    path = str(path)
    match = self.pattern.match(path)
    if not match:
        return _django(self, path)
    index = vars(self).get("_unchained_index")
    if index is None or index.patterns != patterns:
        index = vars(self)["_unchained_index"] = _Index(patterns)
    is_inside, _state.is_inside = _state.is_inside, True
    try:
        return _django(index.narrow(self, match[0]), path)
    except Resolver404:
        if is_inside:
            raise
        _state.tells_all = True
        return _django(self, path)
    finally:
        _state.is_inside, _state.tells_all = is_inside, False


def resolve_directly() -> None:
    _resolver.resolve = _resolve
