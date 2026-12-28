"""ninja before the app: it reads the settings when imported, a single file has them later."""

import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from types import ModuleType
from typing import Any

import django
from django.conf import settings
from django.core.signals import setting_changed
from django.utils.functional import empty


@contextmanager
def lent() -> Generator[None]:
    """Django's default settings, for the time of an import, when there are none yet."""
    single_file = os.environ.get("DJANGO_SETTINGS_MODULE", "nanodjango.settings") == "nanodjango.settings"
    if settings.configured or not single_file:
        yield
        return
    settings.configure()
    try:
        yield
    finally:
        settings._wrapped = empty


@contextmanager
def without_tests() -> Generator[None]:
    """
    `django.test` as ninja needs it, for the time of its import: a signal, which comes from `django.core`.

    The real one brings all that tests use, which would stay in the memory of each server.
    """
    names = "django.test", "django.test.signals"
    if names[0] in sys.modules:
        yield
        return
    package, signals = (ModuleType(name) for name in names)
    vars(package).update(signals=signals, __path__=[])
    vars(signals).update(setting_changed=setting_changed)
    sys.modules.update({names[0]: package, names[1]: signals})
    try:
        yield
    finally:
        for name in names:
            del sys.modules[name]
        holder: Any = django
        if getattr(holder, "test", None) is package:
            del holder.test


def read_again() -> None:
    """Give ninja the settings of the app."""
    from ninja.conf import reload_ninja_settings
    from ninja.security import SessionAuth

    reload_ninja_settings(setting="NINJA_")
    SessionAuth.param_name = settings.SESSION_COOKIE_NAME
