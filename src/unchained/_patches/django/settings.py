"""Django checks whether each setting that is read is a method of its lazy object: none is."""

from typing import Any

from django.conf import LazySettings


def apply() -> None:
    lazy: Any = LazySettings
    lazy.__getattribute__ = object.__getattribute__
