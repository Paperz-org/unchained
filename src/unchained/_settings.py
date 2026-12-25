"""ninja before the app: it reads the settings when imported, a single file has them later."""

import os
from collections.abc import Generator
from contextlib import contextmanager

from django.conf import settings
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


def read_again() -> None:
    """Give ninja the settings of the app."""
    from ninja.conf import reload_ninja_settings
    from ninja.security import SessionAuth

    reload_ninja_settings(setting="NINJA_")
    SessionAuth.param_name = settings.SESSION_COOKIE_NAME
