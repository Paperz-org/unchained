"""
Which routes can match an address, before Django tries them.

Django tries them one by one: the last of 400 costs more than a query. Here only those that begin with the
same segments are tried, in the same order and by the same code.

Django also makes a match for each `include` around a view. For simple routes only the last one is made, as a
copy of what Django gave the first time, with the parameters of this address.
"""

from collections.abc import Iterator
from copy import copy
from threading import local
from typing import Any, NamedTuple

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


class _Way(NamedTuple):
    """From an address to a view: the pattern of each `include`, then that of the route."""

    patterns: tuple[Any, ...]
    begins: tuple[str, ...]
    #: False when only Django can tell what it gives
    is_simple: bool
    route: str
    #: what Django gave the first time
    known: dict[str, Any]

    def follow(self, path: str) -> list[dict[str, Any]] | None:
        """The parameters of each pattern, if they all match."""
        found = []
        for pattern in self.patterns:
            if not (match := pattern.pattern.match(path)):
                return None
            path, _, given = match
            found.append(given)
        return found


def _ways(resolver: Any, before: tuple[Any, ...] = (), route: str = "", inside: tuple[Any, ...] = ()) -> Iterator[_Way]:
    including: Any = _resolver
    for pattern in resolver.url_patterns:
        found, patterns = pattern.pattern, (*before, pattern)
        text = getattr(found, "_route", None)
        if type(found) is not resolvers.RoutePattern or type(text) is not str:
            yield _Way(patterns, tuple(route.partition("<")[0].split("/")[:-1]), False, "", {})
        elif type(pattern) is including:
            if any(pattern.url_patterns is one.url_patterns for one in (resolver, *inside)):
                # routes that include themselves have no end
                yield _Way(patterns, tuple(route.partition("<")[0].split("/")[:-1]), False, "", {})
            else:
                yield from _ways(pattern, patterns, route + text, (resolver, *inside))
        else:
            fixed, is_open, _ = (route + text).partition("<")
            segments = fixed.split("/")
            is_simple = type(pattern) is resolvers.URLPattern
            yield _Way(
                patterns, tuple(segments[:-1] if is_open or not is_simple else segments), is_simple, route + text, {}
            )


class _Ways:
    """Those of a whole project, by how they begin."""

    def __init__(self, resolver: Any) -> None:
        self.ways = [*_ways(resolver)]
        self.begins = {way.begins for way in self.ways}
        self.depths = sorted({*map(len, self.begins)})
        self.found: dict[tuple[tuple[str, ...], ...], tuple[list[_Way], list[tuple[Any, list[Any]]]]] = {}
        #: for the addresses that are those of a route without parameters
        self.whole: dict[str, tuple[list[_Way], list[tuple[Any, list[Any]]]]] = {}
        #: with their patterns now: some may be added later
        self.including: list[tuple[Any, tuple[str, ...], list[Any]]] = [(resolver, (), [*resolver.url_patterns])]
        seen = {id(resolver)}
        for way in self.ways:
            for place, one in enumerate(way.patterns[:-1]):
                if id(one) not in seen:
                    seen.add(id(one))
                    route = "".join(each.pattern._route for each in way.patterns[: place + 1])
                    begins = tuple(route.partition("<")[0].split("/")[:-1])
                    self.including.append((one, begins, [*one.url_patterns]))

    def narrow(self, path: str) -> tuple[list[_Way], list[tuple[Any, list[Any]]]]:
        """The ways that can match, and where a new one could."""
        if found := self.whole.get(path):
            return found
        segments = tuple(path.split("/", self.depths[-1])) if self.depths else ()
        key = tuple(begins for depth in self.depths if (begins := segments[:depth]) in self.begins)
        found = self.found.get(key)
        if found is None:
            ways = [way for way in self.ways if way.begins in key]
            found = self.found[key] = (
                ways,
                [(one, now) for one, begins, now in self.including if segments[: len(begins)] == begins],
            )
        if any(way.is_simple and way.route == path for way in found[0]):
            self.whole[path] = found
        return found


def _known(resolver: Any) -> _Ways:
    """The ways of a project, made again when a route was added or replaced."""
    ways = vars(resolver)["_unchained_ways"] = _Ways(resolver)
    return ways


def _follow(resolver: Any, path: str) -> Any:
    """The match of a simple route, or None when Django has to look for it."""
    start = resolver.pattern.match(path)
    if not start or start[1] or start[2] or resolver.default_kwargs:
        return None
    path = start[0]
    ways, including = (vars(resolver).get("_unchained_ways") or _known(resolver)).narrow(path)
    for one, then in including:
        if one.url_patterns != then:
            ways, _ = _known(resolver).narrow(path)
            break
    for place, way in enumerate(ways):
        if (given := way.follow(path)) is None:
            continue
        if not way.is_simple:
            return None
        *around, last = way.patterns
        known = way.known
        if known.get("func") is not last.callback:
            return None
        captured = given.pop()
        kwargs, extra = {**captured, **last.default_args}, {**last.default_args}
        while around:
            defaults, more = around.pop().default_kwargs, given.pop()
            if more or defaults:
                kwargs, extra = {**more, **defaults, **kwargs}, {**defaults, **extra}
        match: Any = object.__new__(resolvers.ResolverMatch)
        vars(match).update(
            known,
            kwargs=kwargs,
            captured_kwargs=captured,
            extra_kwargs=extra,
            app_names=[*known["app_names"]],
            namespaces=[*known["namespaces"]],
            tried=[[*tried.patterns] for tried in ways[: place + 1]],
        )
        return match
    return None


def _learn(resolver: Any, path: str, match: Any) -> None:
    """Keep what Django gave, for the next address of the same route."""
    known: _Ways | None = vars(resolver).get("_unchained_ways")
    start = resolver.pattern.match(path)
    if known and start and type(match) is resolvers.ResolverMatch and match.tried:
        chain = tuple(match.tried[-1])
        for way in known.narrow(start[0])[0]:
            if way.is_simple and way.patterns == chain:
                way.known.update(vars(match), app_names=[*match.app_names], namespaces=[*match.namespaces])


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
    exact: Any = _resolver
    if type(self) is not exact or _state.tells_all or settings.DEBUG:
        return _django(self, path)
    if _state.is_inside:
        return _choose(self, path)
    path = str(path)
    if match := _follow(self, path):
        return match
    _state.is_inside = True
    try:
        match = _choose(self, path)
        _learn(self, path, match)
        return match
    except Resolver404:
        _state.tells_all = True
        return _django(self, path)
    finally:
        _state.is_inside = _state.tells_all = False


def _choose(self: Any, path: Any) -> Any:
    patterns = self.url_patterns
    match = self.pattern.match(path)
    if len(patterns) < FEW or not match:
        return _django(self, path)
    index = vars(self).get("_unchained_index")
    if index is None or index.patterns != patterns:
        index = vars(self)["_unchained_index"] = _Index(patterns)
    return _django(index.narrow(self, match[0]), path)


def resolve_directly() -> None:
    _resolver.resolve = _resolve
