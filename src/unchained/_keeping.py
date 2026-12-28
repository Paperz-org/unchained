"""
How unchained keeps what it has worked out. Everything it keeps uses one of these, by what decides the end of it.

A plain `functools.cache` holds its arguments until the process ends, and `lru_cache` counts entries whatever their
size: a class made for one request would never leave, and a client could fill the memory with long texts.
"""

from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterator
from functools import lru_cache, wraps
from threading import Lock
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")

#: The attribute of a class that holds what was worked out about it
_KEPT = "__unchained_kept__"
#: For the classes that take no attribute: those of Python itself, which never end
_forever: dict[Any, dict[Hashable, Any]] = {}


class _TooLong(Exception):
    pass


def of_texts(count: int = 256, longest: int = 200) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """
    For a function of texts that clients choose, as those of a header.

    The last `count` answers are kept, for texts that have at most `longest` characters together. The others are
    worked out each time: the usual ones are short. So it never holds more than `count * longest` characters.
    """

    def keeping(function: Callable[P, T]) -> Callable[P, T]:
        def measured(*texts: P.args, **named: P.kwargs) -> T:
            given: Any = *texts, *named.values()
            if sum(map(len, given)) > longest:
                raise _TooLong  # what raises is not kept
            return function(*texts, **named)

        known: Any = lru_cache(count)(measured)

        @wraps(function)
        def asked(*texts: P.args, **named: P.kwargs) -> T:
            try:
                found: T = known(*texts, **named)
            except _TooLong:
                pass
            else:
                return found
            return function(*texts, **named)

        return asked

    return keeping


class UpToSize:
    """
    Things of very different sizes, kept up to a number of bytes. What was not used for the longest time leaves first.

    A number of things would be no limit: the text of a query with a list of 20,000 values is 100 times that of others.
    """

    def __init__(self, most: int) -> None:
        self.most = most
        self.size = 0
        self._kept: OrderedDict[Hashable, tuple[Any, int]] = OrderedDict()
        self._changing = Lock()

    def get(self, key: Hashable, default: Any = None) -> Any:
        found = self._kept.get(key)
        if found is None:
            return default
        try:
            self._kept.move_to_end(key)
        except KeyError:  # another thread has just removed it
            pass
        return found[0]

    def keep(self, key: Hashable, value: Any, size: int) -> None:
        with self._changing:
            _, before = self._kept.pop(key, (None, 0))
            self.size += size - before
            self._kept[key] = value, size
            while self.size > self.most:
                _, (_, leaving) = self._kept.popitem(last=False)
                self.size -= leaving

    def clear(self) -> None:
        with self._changing:
            self._kept.clear()
            self.size = 0

    def __len__(self) -> int:
        return len(self._kept)

    def __iter__(self) -> Iterator[Hashable]:
        return iter([*self._kept])

    def items(self) -> list[tuple[Any, Any]]:
        return [(key, value) for key, (value, _) in [*self._kept.items()]]

    def values(self) -> list[Any]:
        return [value for _, value in self.items()]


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
