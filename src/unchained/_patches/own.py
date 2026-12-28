"""
Whether some code is a library's own, as it was published.

A patch that takes a shorter way knows what the library's code does: that it never waits, for instance. It knows
nothing of a subclass of the project, nor of a tool that wraps the function to measure it. So a patch asks here
first, and leaves to the library whatever is not the library's: a list of what is known stays true, a list of what
is not has no end.
"""

from collections.abc import Callable
from functools import cached_property, lru_cache
from inspect import getattr_static
from operator import attrgetter, is_
from types import FunctionType, GetSetDescriptorType, MemberDescriptorType, MethodType
from typing import Any

from django.utils import functional

#: unchained is there for the functions that it replaces itself
_KNOWN = "django", "unchained"

#: What holds a function, and how to get it. The type is compared, as wrappers may say that they are what they wrap
_HOLDERS: dict[type, Callable[[Any], Any]] = {
    MethodType: attrgetter("__func__"),
    classmethod: attrgetter("__func__"),
    staticmethod: attrgetter("__func__"),
    property: attrgetter("fget"),
    cached_property: attrgetter("func"),
    functional.cached_property: attrgetter("real_func"),
}


def is_own(thing: Any, *libraries: str) -> bool:
    """
    Whether using `thing`, a function, a method, a property or a plain value, only runs code of Django, or of `libraries`.

    A function keeps the module it was written in, whoever it is given to. One that wraps another has it in
    `__wrapped__`: both must be known. Only `type(thing)` is asked first: a wrapper can answer anything else as what it
    wraps does, even `isinstance`.
    """
    while holder := _HOLDERS.get(type(thing)):
        thing = holder(thing)
    while type(thing) is FunctionType:
        if not _is_known(thing.__globals__.get("__name__", ""), libraries):
            return False
        if (thing := vars(thing).get("__wrapped__")) is None:
            return True
    kind = thing if type(thing) is type else type(thing)
    if kind in (GetSetDescriptorType, MemberDescriptorType):  # a value, in a slot
        return True
    return _is_known(kind.__module__, libraries) or not (callable(thing) or hasattr(type(thing), "__get__"))


def _is_known(module: str, libraries: tuple[str, ...]) -> bool:
    return module.partition(".")[0] in (*_KNOWN, *libraries)


def is_own_class(kind: Any, *libraries: str) -> bool:
    """Whether all that a class has, from its parents too, is code of Django, or of `libraries`."""
    return _is_own_class(kind, libraries)


@lru_cache(maxsize=256)
def _is_own_class(kind: Any, libraries: tuple[str, ...]) -> bool:
    return all(
        _is_known(parent.__module__, libraries) and all(is_own(one, *libraries) for one in [*vars(parent).values()])
        for parent in kind.__mro__
        if parent is not object
    )


def keeps(kind: Any, base: Any, *others: str) -> bool:
    """
    Whether a class still runs the code of `base`, a class of a library, but for the methods that are named.

    It may have more methods, as a queryset of a project does: what only uses those of `base` runs none of them.
    """
    return all(
        getattr_static(kind, name, None) is value and is_own(value)
        for name, value in [*vars(base).items()]  # another thread may keep something in the class
        if hasattr(value, "__get__") and name not in {"__dict__", "__weakref__", *others}
    )


def replace(owner: Any, name: str, ours: Any, *libraries: str) -> None:
    """
    Put our version of a function in place of the one that a module or a class has, when it is the library's own.

    One that another package put there stays, and calls the library's as before.
    """
    found = getattr(owner, name)
    if found is getattr(object, name, None) or is_own(found, *libraries):  # or no one gave it any
        setattr(owner, name, ours)


class Unchanged:
    """
    Whether an object does some things with the code of its library.

    `Unchanged(URLPattern, "resolve").of(route)` is False once `resolve` is replaced in the class, in a subclass, or on
    that route alone, whether it was before or after this was made. For the methods of an object only, and
    not for those of its class.
    """

    def __init__(self, kind: type, *names: str, libraries: tuple[str, ...] = ()) -> None:
        self.names = frozenset(names)
        self.look = attrgetter(names[0], *names)  # twice the first one, as it gives a tuple for several names only
        functions = self.look(kind)
        is_usual = all(is_own(one, *libraries) for one in functions)
        self.functions = functions if is_usual else (None,) * len(functions)  # nothing has these

    def of(self, one: Any) -> bool:
        return all(map(is_, self.look(type(one)), self.functions)) and self.names.isdisjoint(vars(one))
