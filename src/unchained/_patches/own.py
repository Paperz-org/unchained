"""
Whether some code is a library's own, as it was published.

A patch that takes a shorter way knows what the library's code does: that it never waits, for instance. It knows
nothing of a subclass of the project, nor of a tool that wraps the function to measure it. So a patch asks here
first, and leaves to the library whatever is not the library's: a list of what is known stays true, a list of what
is not has no end.
"""

import functools
from functools import lru_cache
from types import FunctionType, GetSetDescriptorType, MemberDescriptorType, MethodType
from typing import Any

from django.utils.functional import cached_property

#: unchained is there for the functions that it replaces itself
_KNOWN = "django", "unchained"
#: What holds a function, and the name it has there
_HOLDERS: dict[type, str] = {
    property: "fget",
    MethodType: "__func__",
    classmethod: "__func__",
    staticmethod: "__func__",
    cached_property: "real_func",
    functools.cached_property: "func",
}


def is_own(thing: Any, *libraries: str) -> bool:
    """
    Whether using `thing`, a function, a method, a property or a plain value, only runs code of Django, or of
    `libraries`.

    A function keeps the module it was written in, whoever it is given to. One that wraps another has it in
    `__wrapped__`: both must be known. Only `type(thing)` is asked first: a wrapper can answer anything else as what it
    wraps does, even `isinstance`.
    """
    while name := _HOLDERS.get(type(thing)):
        thing = getattr(thing, name)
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
        _is_known(parent.__module__, libraries) and all(is_own(one, *libraries) for one in vars(parent).values())
        for parent in kind.__mro__
        if parent is not object
    )
