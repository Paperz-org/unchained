"""
How unchained keeps what it has worked out. Everything it keeps uses one of these two, by what decides the end of it.

A plain `functools.cache` holds its arguments until the process ends, and `lru_cache` counts entries whatever their
size: a class made for one request would never leave, and a client could fill the memory with long texts.
"""

from collections.abc import Callable, Hashable
from functools import lru_cache, wraps
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

#: The attribute of a class that holds what was worked out about it
_KEPT = "__unchained_kept__"
#: For the classes that take no attribute: those of Python itself, which never end
_forever: dict[Any, dict[Hashable, Any]] = {}


def of_texts(count: int = 256, longest: int = 200) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """
    For a function of texts that clients choose, as those of a header.

    The last `count` answers are kept, for texts that have at most `longest` characters together. The others are
    worked out each time: the usual ones are short. So it never holds more than `count * longest` characters.
    """

    def keeping(function: Callable[P, T]) -> Callable[P, T]:
        known: Any = lru_cache(count)(function)

        @wraps(function)
        def asked(*texts: P.args, **named: P.kwargs) -> T:
            given: Any = texts
            found: T = known(*texts, **named) if sum(map(len, given)) <= longest else function(*texts, **named)
            return found

        return asked

    return keeping


def with_its_class(function: Callable[P, T]) -> Callable[P, T]:
    """
    For a function whose first argument is a class, such as a schema or a model.

    The answers are held by that class, and leave the memory with it. They are not those of its subclasses.
    """

    @wraps(function)
    def asked(*given: P.args, **named: P.kwargs) -> T:
        owner: Any = given[0]
        others = function, given[1:]
        kept = vars(owner).get(_KEPT)
        if kept is None:
            kept = _forever.get(owner)
        if kept is not None and others in kept:
            known: T = kept[others]
            return known
        found = function(*given, **named)
        if kept is None:
            kept = {}
            try:
                type.__setattr__(owner, _KEPT, kept)
            except TypeError:
                _forever[owner] = kept
        kept[others] = found
        return found

    return asked
