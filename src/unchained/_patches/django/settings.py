"""
Settings that are read without a call to Python code.

Django (5.2 to 6.1): `LazyObject.__getattribute__` looks at each attribute that is read, to hide the methods that the
object only has for the one it stands for. Settings go through it each time, even once their value is known.

Why change it: a request reads dozens of settings, at about 0.1 microsecond more for each.

How: `LazySettings` reads its attributes as any object does. A value that is known is in its `__dict__`; one that is
not still goes to `LazySettings.__getattr__`, which is Django's, so `override_settings` works as before.

What it changes: the methods of the lazy object are not hidden, so `hasattr(settings, "__iter__")` is True. Before
Django 6.1, `settings._show_deprecation_warning`, which Django does not call itself, looks one caller too far.
"""

from django.conf import LazySettings

from ..own import replace


def apply() -> None:
    replace(LazySettings, "__getattribute__", object.__getattribute__)
